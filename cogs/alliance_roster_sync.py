"""
Alliance Roster Sync — isolated roster snapshot and reconciliation feature.
Requires Python 3.11+, discord.py 2.x and aiohttp (already used by the bot).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import aiohttp
import discord
from discord.ext import commands, tasks

from .pimp_my_bot import GlobalAdminView, require_global_admin, safe_edit_message, report_failed_click
from .alliance import resolve_alliance_kid, kingdom_lock_reason

log = logging.getLogger("alliance.roster")

DB_PATH = "db/roster_sync.sqlite"
DEFAULTS = {
    "base_url": "https://api.mightpulse.com",
    "alliance_path": "/v1/alliances/{kid}/{tag}?include=info,roster&wait=30",
    "api_key": "",
    "auth_header": "Authorization",
    "auth_prefix": "Bearer ",
    "roster_path": "members",
    "fields": {
        "fid": "fid",
        "name": "nick_name",
        "kid": "kid",
        "power": "power",
        "level": "town_center_level",
        "avatar": "avatar_url",
        "rank": "alliance_rank",
    },
    "mode": "manual",
    "interval_hours": 12,
    "auto_register": 0,
    "auto_remove": 0,
    "api_test_ok": 0,
    "log_channel_id": 0,
}
def mark_selected(select):
    value = select.values[0]
    for option in select.options:
        option.default = option.value == value
    return next(option.label for option in select.options if option.default)


def utcnow():
    return datetime.now(timezone.utc)

def jdump(value):
    return json.dumps(value, ensure_ascii=False)

def get_path(obj: Any, path: str):
    if not path:
        return None
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
        if cur is None:
            return None
    return cur

def int_or_none(value):
    try:
        if value is None or isinstance(value, bool):
            return None
        return int(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None

class AllianceRosterSync(commands.Cog):
    """Independent roster snapshots; does not modify Player Sync settings."""
    def __init__(self, bot):
        self.bot = bot
        os.makedirs("db", exist_ok=True)
        self.db = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self._init_db()
        self._scan_lock = asyncio.Lock()
        self.auto_loop.start()
        self.cleanup_loop.start()

    def _init_db(self):
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY, value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS alliance_tags (
            alliance_id INTEGER PRIMARY KEY, tag TEXT NOT NULL,
            kid INTEGER, log_channel_id INTEGER,
            automatic INTEGER NOT NULL DEFAULT 0,
            auto_register INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS roster_members (
            alliance_id INTEGER NOT NULL, fid INTEGER NOT NULL,
            nickname TEXT, kid INTEGER, alliance_tag TEXT, external_aid TEXT,
            power INTEGER, furnace_lv INTEGER, avatar_url TEXT, alliance_rank TEXT,
            last_seen TEXT NOT NULL,
            PRIMARY KEY(alliance_id, fid)
        );
        CREATE TABLE IF NOT EXISTS scan_state (
            alliance_id INTEGER PRIMARY KEY, last_success TEXT,
            last_count INTEGER NOT NULL DEFAULT 0, baseline_done INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS pending_imports (
            alliance_id INTEGER NOT NULL, fid INTEGER NOT NULL,
            nickname TEXT, kid INTEGER, furnace_lv INTEGER, power INTEGER,
            discovered_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            PRIMARY KEY(alliance_id, fid)
        );
        CREATE TABLE IF NOT EXISTS roster_absences (
            alliance_id INTEGER NOT NULL, fid INTEGER NOT NULL,
            missing_since TEXT NOT NULL,
            PRIMARY KEY(alliance_id, fid)
        );
        CREATE TABLE IF NOT EXISTS report_messages (
            message_id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL,
            delete_at TEXT NOT NULL
        );
        """)
        tag_columns = {row[1] for row in self.db.execute("PRAGMA table_info(alliance_tags)")}
        if "kid" not in tag_columns:
            self.db.execute("ALTER TABLE alliance_tags ADD COLUMN kid INTEGER")
        if "log_channel_id" not in tag_columns:
            self.db.execute("ALTER TABLE alliance_tags ADD COLUMN log_channel_id INTEGER")
        if "automatic" not in tag_columns:
            self.db.execute("ALTER TABLE alliance_tags ADD COLUMN automatic INTEGER NOT NULL DEFAULT 0")
        if "auto_register" not in tag_columns:
            self.db.execute("ALTER TABLE alliance_tags ADD COLUMN auto_register INTEGER NOT NULL DEFAULT 0")
        if "interval_hours" not in tag_columns:
            self.db.execute("ALTER TABLE alliance_tags ADD COLUMN interval_hours INTEGER")
            self.db.execute("UPDATE alliance_tags SET auto_register=?", (int(bool(self.setting("auto_register"))),))
        if "grace_hours" not in tag_columns:
            self.db.execute("ALTER TABLE alliance_tags ADD COLUMN grace_hours INTEGER")
        if "removal_action" not in tag_columns:
            self.db.execute("ALTER TABLE alliance_tags ADD COLUMN removal_action TEXT")
        scan_columns = {row[1] for row in self.db.execute("PRAGMA table_info(scan_state)")}
        if "gift_deferred" not in scan_columns:
            self.db.execute("ALTER TABLE scan_state ADD COLUMN gift_deferred INTEGER NOT NULL DEFAULT 0")
        for key, value in DEFAULTS.items():
            self.db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
                            (key, jdump(value)))
        # Upgrade the previous incorrect roster-only endpoint without overwriting
        # a custom endpoint configured by an administrator.
        self.db.execute(
            "UPDATE settings SET value=? WHERE key='alliance_path' AND value=?",
            (jdump(DEFAULTS["alliance_path"]),
             jdump("/v1/alliances/{kid}/{tag}?include=roster")),
        )
        self.db.commit()

    def setting(self, key):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else DEFAULTS[key]

    def set_setting(self, key, value):
        self.db.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, jdump(value)))
        self.db.commit()

    async def _api_roster(self, kid: int, tag: str):
        """Fetch one complete, usable alliance snapshot from the configured API."""
        base = str(self.setting("base_url") or "").strip().rstrip("/")
        path = str(self.setting("alliance_path") or "").strip()
        if not base or not path:
            raise RuntimeError("Roster API base URL and endpoint must be configured.")
        if "{kid}" not in path or "{tag}" not in path:
            raise RuntimeError("Alliance endpoint path must include both {kid} and {tag}.")
        try:
            endpoint = path.format(kid=int(kid), tag=quote(str(tag), safe=""))
        except (KeyError, ValueError) as exc:
            raise RuntimeError("Alliance endpoint must contain valid {kid} and {tag} placeholders.") from exc
        url = base + "/" + endpoint.lstrip("/")
        headers = {"Accept": "application/json"}
        key = str(self.setting("api_key") or "").strip()
        header = str(self.setting("auth_header") or "Authorization").strip()
        prefix = str(self.setting("auth_prefix") or "")
        if key:
            headers[header] = prefix + key
        timeout = aiohttp.ClientTimeout(total=75, connect=15, sock_read=65)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers) as response:
                body = await response.text()
                try:
                    payload = json.loads(body) if body else {}
                except json.JSONDecodeError as exc:
                    if response.status == 200:
                        raise RuntimeError("API response was not valid JSON; snapshot was not changed.") from exc
                    payload = {}
                if response.status == 202 or (isinstance(payload, dict) and payload.get("pending") is True):
                    body_retry = payload.get("retry_after") if isinstance(payload, dict) else None
                    retry = response.headers.get("Retry-After") or body_retry
                    suffix = f" Retry after {retry} seconds." if retry else " Try the scan again shortly."
                    raise RuntimeError("MightPulse is still looking up this alliance." + suffix)
                if response.status == 429:
                    retry = response.headers.get("Retry-After")
                    suffix = f" Retry after {retry} seconds." if retry else ""
                    raise RuntimeError("MightPulse rate limit reached." + suffix)
                if response.status != 200:
                    detail = ""
                    if isinstance(payload, dict):
                        detail = str(payload.get("error") or payload.get("message") or payload.get("detail") or "")
                    if not detail:
                        detail = body[:220]
                    raise RuntimeError(f"API HTTP {response.status}: {detail or 'No error details returned.'}")
                if not isinstance(payload, dict):
                    raise RuntimeError("API response was not an object; snapshot was not changed.")
                if payload.get("ok") is False:
                    raise RuntimeError(str(payload.get("error") or payload.get("message") or "API rejected the request."))

        # The API normally exposes a top-level freshness flag. Compatible endpoints
        # may instead expose separate info and roster freshness flags.
        if payload.get("fresh") is False:
            retry = payload.get("retry_after")
            suffix = f" Retry after {retry} seconds." if retry else ""
            raise RuntimeError("MightPulse returned stale alliance data; previous snapshot preserved." + suffix)
        if payload.get("fresh") is not True:
            def has_fresh_section(node, section):
                if isinstance(node, dict):
                    for key, value in node.items():
                        lowered = str(key).lower()
                        if lowered == section and isinstance(value, dict) and value.get("fresh") is True:
                            return True
                        if lowered in (f"{section}_fresh", f"{section}fresh") and value is True:
                            return True
                        if has_fresh_section(value, section):
                            return True
                elif isinstance(node, list):
                    return any(has_fresh_section(value, section) for value in node)
                return False
            if not (has_fresh_section(payload, "info") and has_fresh_section(payload, "roster")):
                raise RuntimeError("MightPulse did not confirm that both alliance info and roster data are fresh; previous snapshot preserved.")

        # MightPulse documents alliance info under "alliance" and roster rows under
        # "members". Accept common wrapper variants too, so an API envelope does
        # not make a valid response look like an empty roster.
        def find_first_dict(nodes, names):
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                for name in names:
                    value = node.get(name)
                    if isinstance(value, dict):
                        return value
            return None

        def find_first_list(nodes, names):
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                for name in names:
                    value = node.get(name)
                    if isinstance(value, list):
                        return value
            return None

        containers = [payload]
        for key_name in ("data", "result", "response"):
            nested = payload.get(key_name)
            if isinstance(nested, dict):
                containers.append(nested)

        alliance = find_first_dict(containers, ("alliance", "info"))
        roster_path = str(self.setting("roster_path") or "members").strip()
        members = get_path(payload, roster_path)
        if not isinstance(members, list):
            members = find_first_list(containers, (roster_path, "members", "roster"))
        if not isinstance(alliance, dict) or not isinstance(members, list):
            top_keys = ", ".join(sorted(str(k) for k in payload.keys())[:30])
            raise RuntimeError(
                "MightPulse returned HTTP 200, but the expected alliance/member data "
                f"was not found (alliance object: {isinstance(alliance, dict)}, "
                f"member list: {isinstance(members, list)}). Top-level keys: {top_keys}. "
                "Check that the endpoint uses include=info,roster and member path is 'members'. "
                "Previous snapshot was preserved."
            )
        fields = self.setting("fields")
        if not isinstance(fields, dict):
            fields = DEFAULTS["fields"]
        result, seen = [], set()
        for raw in members:
            if not isinstance(raw, dict):
                raise RuntimeError("MightPulse returned an invalid member row; snapshot preserved.")
            configured_fid = get_path(raw, str(fields.get("fid") or "fid"))
            fid = int_or_none(configured_fid) or int_or_none(raw.get("governor_id")) or int_or_none(raw.get("fid"))
            if not fid or fid < 1 or fid in seen:
                raise RuntimeError("MightPulse returned an invalid or duplicate FID; snapshot preserved.")
            seen.add(fid)
            name = get_path(raw, str(fields.get("name") or "nick_name"))
            nickname = str(name or raw.get("nickname") or f"Player {fid}").strip()[:100]
            avatar = get_path(raw, str(fields.get("avatar") or "avatar_url"))
            if avatar is not None:
                avatar = str(avatar).strip()[:500] or None
            result.append({
                "fid": fid,
                "nickname": nickname,
                "kid": int_or_none(get_path(raw, str(fields.get("kid") or "kid"))),
                "power": int_or_none(get_path(raw, str(fields.get("power") or "power"))),
                "furnace_lv": int_or_none(get_path(raw, str(fields.get("level") or "town_center_level"))),
                "avatar_url": avatar,
                "alliance_rank": str(get_path(raw, str(fields.get("rank") or "alliance_rank")) or "")[:60],
                "external_aid": str(alliance.get("aid") or ""),
            })
        if members and not result:
            raise RuntimeError("Roster returned entries but none had a usable governor ID/FID; snapshot preserved.")
        return result

    async def _api_get_json(self, path):
        base = str(self.setting('base_url') or '').strip().rstrip('/')
        key = str(self.setting('api_key') or '').strip()
        if not base or not key:
            raise RuntimeError('Set the MightPulse API URL and API key first.')
        headers = {'Accept': 'application/json'}
        headers[str(self.setting('auth_header') or 'Authorization')] = str(self.setting('auth_prefix') or '') + key
        timeout = aiohttp.ClientTimeout(total=30, connect=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(base + '/' + path.lstrip('/'), headers=headers) as response:
                body = await response.text()
                try:
                    payload = json.loads(body) if body else {}
                except json.JSONDecodeError as exc:
                    raise RuntimeError('MightPulse returned invalid JSON.') from exc
                if response.status != 200:
                    detail = payload.get('error') or payload.get('message') or body[:200] if isinstance(payload, dict) else body[:200]
                    raise RuntimeError(f'MightPulse HTTP {response.status}: {detail}')
                if not isinstance(payload, dict) or payload.get('ok') is False:
                    raise RuntimeError('MightPulse rejected the request.')
                return payload

    async def test_api_connection(self):
        return await self._api_get_json('/v1/usage')

    async def _kingdom_alliances(self, kid):
        payload = await self._api_get_json(f'/v1/kingdoms/{int(kid)}/ranks?board=alliance_power&limit=100')
        rows = payload.get('rows') or get_path(payload, 'boards.0.rows')
        if not isinstance(rows, list):
            raise RuntimeError('MightPulse did not return alliance leaderboard rows.')
        result, seen = [], set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            tag = str(row.get('abbr') or '').strip()
            if not tag or tag.casefold() in seen:
                continue
            seen.add(tag.casefold())
            result.append({'kid': int(kid), 'tag': tag, 'name': str(row.get('name') or tag),
                           'aid': str(row.get('aid') or ''), 'power': int_or_none(row.get('score')) or 0})
        if not result:
            raise RuntimeError(f'No alliances found in kingdom {kid}.')
        return result
    def _alliance_info(self, alliance_id):
        with sqlite3.connect("db/alliance.sqlite", timeout=20) as conn:
            return conn.execute(
                "SELECT alliance_id,name,kid FROM alliance_list WHERE alliance_id=?",
                (alliance_id,)).fetchone()

    async def _import_one(self, alliance_id: int, item: dict):
        fid = int_or_none(item.get("fid"))
        if not fid:
            return "invalid-fid"
        ok, locked_kid = resolve_alliance_kid(alliance_id)
        if not ok:
            return "kingdom-check-unavailable"
        if locked_kid is not None and kingdom_lock_reason(locked_kid, item.get("kid")):
            return "kingdom-mismatch"
        # Users is the source of truth: insert only a genuinely new FID.
        # Importing preserves any existing row for this FID.
        with sqlite3.connect("db/users.sqlite", timeout=30) as conn:
            conn.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
            required = {"fid", "nickname", "furnace_lv", "kid", "stove_lv_content", "alliance"}
            if not required.issubset(columns):
                raise RuntimeError("Users database schema does not match Player Sync; no user record was changed.")
            cursor = conn.execute("""
                INSERT OR IGNORE INTO users
                    (fid,nickname,furnace_lv,kid,stove_lv_content,alliance)
                VALUES (?,?,?,?,NULL,?)
            """, (fid, str(item.get("nickname") or f"Player {fid}")[:100],
                  int_or_none(item.get("furnace_lv")) or 0, int_or_none(item.get("kid")),
                  alliance_id))
            if cursor.rowcount != 1:
                conn.rollback()
                return "already-exists"
            conn.commit()
        self.db.execute(
            "UPDATE pending_imports SET status='imported' WHERE alliance_id=? AND fid=?",
            (alliance_id, fid),
        )
        self.db.commit()
        return "imported"

    def _gift_hold(self):
        queue = self.bot.get_cog("ProcessQueue")
        if queue is None or not hasattr(queue, "gift_roster_hold"):
            return "Gift queue status is unavailable. Roster changes are on hold."
        try:
            return queue.gift_roster_hold()
        except (sqlite3.Error, ValueError):
            log.exception("Could not verify the gift queue before applying roster changes.")
            return "Gift queue status is unavailable. Roster changes are on hold."

    def _apply_due_removals(self, alliance_id):
        policy = self.db.execute(
            "SELECT grace_hours,removal_action FROM alliance_tags WHERE alliance_id=?",
            (alliance_id,),
        ).fetchone()
        if not policy or not policy["grace_hours"] or policy["removal_action"] not in ("unlink", "delete"):
            return [], None
        cutoff = (utcnow() - timedelta(hours=policy["grace_hours"])).isoformat(timespec="seconds")
        due = self.db.execute(
            "SELECT fid FROM roster_absences WHERE alliance_id=? AND missing_since<=?",
            (alliance_id, cutoff),
        ).fetchall()
        if not due:
            return [], None
        hold = self._gift_hold()
        if hold:
            return [], hold
        removed = []
        statement = (
            "DELETE FROM users WHERE fid=? AND alliance=?"
            if policy["removal_action"] == "delete"
            else "UPDATE users SET alliance=NULL WHERE fid=? AND alliance=?"
        )
        with sqlite3.connect("db/users.sqlite", timeout=30) as users:
            for row in due:
                if users.execute(statement, (row["fid"], alliance_id)).rowcount:
                    removed.append(row["fid"])
        return removed, None

    async def _scan_alliance(self, alliance_id: int, tag: str, roster=None):
        info = self._alliance_info(alliance_id)
        if not info:
            raise RuntimeError("Internal alliance ID does not exist.")
        _, alliance_name, db_kid = info
        if db_kid is None:
            raise RuntimeError("This alliance has no KID configured in alliance_list.")
        registered = self.db.execute(
            "SELECT kid,tag,auto_register FROM alliance_tags WHERE alliance_id=?", (alliance_id,)
        ).fetchone()
        if not registered:
            raise RuntimeError("This alliance is no longer registered for roster scanning.")
        registered_kid = int_or_none(registered["kid"])
        if registered_kid is not None and registered_kid != int(db_kid):
            raise RuntimeError(
                f"The registered KID ({registered_kid}) no longer matches the bot alliance KID "
                f"({db_kid}). Update the roster registration before scanning."
            )
        # Use the saved tag; MightPulse treats alliance tags as case-sensitive.
        tag = str(registered["tag"] or tag).strip()
        if not tag:
            raise RuntimeError("Alliance tag is empty.")
        if roster is None:
            roster = await self._api_roster(int(db_kid), tag)
        old_rows = self.db.execute(
            "SELECT fid,nickname FROM roster_members WHERE alliance_id=?", (alliance_id,)
        ).fetchall()
        old = {int(r["fid"]): r["nickname"] for r in old_rows}
        new = {int(p["fid"]): p for p in roster}
        state = self.db.execute(
            "SELECT baseline_done FROM scan_state WHERE alliance_id=?", (alliance_id,)
        ).fetchone()
        first = not state or not state["baseline_done"]
        if old and not roster:
            raise RuntimeError(
                "API returned an empty roster while a previous snapshot exists; "
                "refusing to classify every member as departed."
            )
        added = [] if first else [new[f] for f in sorted(new.keys() - old.keys())]
        departed = [] if first else [(fid, old[fid]) for fid in sorted(old.keys() - new.keys())]

        # Read-only comparison of every current roster member against Users.
        users_db_path = "db/users.sqlite"
        if not os.path.isfile(users_db_path):
            raise RuntimeError("Player database db/users.sqlite was not found; roster snapshot was not changed.")
        roster_fids = [int_or_none(player.get("fid")) for player in roster]
        roster_fids = [fid for fid in roster_fids if fid]
        user_data_fids = set()
        try:
            with sqlite3.connect(users_db_path, timeout=30) as users_conn:
                for offset in range(0, len(roster_fids), 800):
                    batch = roster_fids[offset:offset + 800]
                    if batch:
                        placeholders = ",".join("?" for _ in batch)
                        rows = users_conn.execute(
                            f"SELECT fid FROM users WHERE fid IN ({placeholders})", batch
                        ).fetchall()
                        user_data_fids.update(int(row[0]) for row in rows)
        except sqlite3.Error as exc:
            raise RuntimeError(f"Could not compare alliance roster with Player Sync user data: {exc}") from exc
        missing_from_data = [
            player for player in roster
            if int_or_none(player.get("fid")) not in user_data_fids
        ]
        for player in roster:
            player["_user_data_status"] = (
                "already_in_data" if int_or_none(player.get("fid")) in user_data_fids
                else "missing_from_data"
            )

        now = utcnow().isoformat(timespec="seconds")
        self.db.execute("BEGIN")
        try:
            self.db.execute("DELETE FROM roster_members WHERE alliance_id=?", (alliance_id,))
            self.db.executemany(
                "INSERT OR IGNORE INTO roster_absences VALUES (?,?,?)",
                [(alliance_id, fid, now) for fid, _ in departed],
            )
            self.db.executemany(
                "DELETE FROM roster_absences WHERE alliance_id=? AND fid=?",
                [(alliance_id, fid) for fid in new],
            )
            for p in roster:
                self.db.execute("""
                INSERT INTO roster_members
                (alliance_id,fid,nickname,kid,alliance_tag,external_aid,power,furnace_lv,
                 avatar_url,alliance_rank,last_seen)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """, (alliance_id,p["fid"],p["nickname"],p["kid"],tag,p["external_aid"],
                      p["power"],p["furnace_lv"],p["avatar_url"],p["alliance_rank"],now))
            self.db.execute("""
            INSERT INTO scan_state(alliance_id,last_success,last_count,baseline_done)
            VALUES(?,?,?,1) ON CONFLICT(alliance_id) DO UPDATE SET
            last_success=excluded.last_success,last_count=excluded.last_count,baseline_done=1
            """, (alliance_id,now,len(roster)))
            self.db.execute("""
                DELETE FROM pending_imports WHERE alliance_id=? AND status='pending'
                AND (fid NOT IN (SELECT fid FROM roster_members WHERE alliance_id=?))
            """, (alliance_id, alliance_id))
            for p in missing_from_data:
                self.db.execute("""
                INSERT OR IGNORE INTO pending_imports
                    (alliance_id,fid,nickname,kid,furnace_lv,power,discovered_at,status)
                VALUES(?,?,?,?,?,?,?,'pending')
                """, (alliance_id,p["fid"],p["nickname"],p["kid"],p["furnace_lv"],p["power"],now))
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        imported = skipped = 0

        # Manual/Automatic controls scan scheduling only.
        auto_register_enabled = bool(registered["auto_register"])
        hold = self._gift_hold() if auto_register_enabled and missing_from_data else None
        if auto_register_enabled and not hold:
            for player in missing_from_data:
                try:
                    outcome = await self._import_one(alliance_id, player)
                except Exception:
                    log.exception("Auto-register failed for player %s in alliance %s", player["fid"], alliance_id)
                    outcome = "error"
                if outcome == "imported":
                    player["_registration_status"] = "registered"
                    imported += 1
                elif outcome == "already-exists":
                    player["_user_data_status"] = "already_in_data"
                    player["_registration_status"] = "already_in_data"
                    self.db.execute(
                        "UPDATE pending_imports SET status='already_exists' WHERE alliance_id=? AND fid=?",
                        (alliance_id, player["fid"]),
                    )
                    skipped += 1
                else:
                    player["_registration_status"] = str(outcome)
                    skipped += 1
            self.db.commit()

        removed, removal_hold = self._apply_due_removals(alliance_id)
        hold = hold or removal_hold
        self.db.execute("UPDATE scan_state SET gift_deferred=? WHERE alliance_id=?", (int(bool(hold)), alliance_id))
        self.db.commit()
        return alliance_name, len(roster), len(old), added, departed, first, imported, skipped, missing_from_data, removed, hold

    async def _post_report(self, alliance_id, alliance_name, current, previous,
                           added, departed, first, imported=0, skipped=0,
                           missing_from_data=None, removed=(), hold=None):
        row = self.db.execute(
            "SELECT log_channel_id FROM alliance_tags WHERE alliance_id=?", (alliance_id,)
        ).fetchone()
        channel_id = int((row["log_channel_id"] if row else 0) or self.setting("log_channel_id") or 0)
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is None and channel_id:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden):
                log.warning("Roster report channel %s is unavailable.", channel_id)
                return
            except discord.HTTPException:
                log.exception("Could not fetch roster report channel %s.", channel_id)
                return
        if channel is None:
            log.info("Roster scan completed for %s, but no report channel is configured.", alliance_name)
            return
        lines = [f"**Alliance Roster — {discord.utils.escape_markdown(alliance_name)}**"]
        if first:
            lines.append("Baseline established. No members were classified as new or departed.")
        else:
            lines.append(f"**NEW MEMBERS ({len(added):02})**")
            lines.extend(f"• {discord.utils.escape_markdown(p['nickname'])} (`{p['fid']}`)" for p in added[:70])
            lines.append("")
            lines.append(f"**DEPARTED MEMBERS ({len(departed):02}/{previous})**")
            lines.extend(f"• {discord.utils.escape_markdown(name or str(fid))} (`{fid}`)" for fid, name in departed[:70])
            lines.append("")
            lines.append(f"**CURRENT MEMBERS ({current}/{previous})**")
            if not added and not departed:
                lines.append("No changes.")

        already_in_data = [p for p in added if p.get("_user_data_status") == "already_in_data"]
        missing_from_data = list(missing_from_data or [])
        registered_players = [p for p in missing_from_data if p.get("_registration_status") == "registered"]
        registration_failed = [p for p in missing_from_data if p.get("_registration_status") not in (None, "registered")]

        lines.append(f"**Already in User Data:** {current - len(missing_from_data)}")
        if added and already_in_data:
            lines.extend(["", f"**ALREADY IN USER DATA (new to roster: {len(already_in_data)})**"])
            lines.extend(f"• {discord.utils.escape_markdown(p['nickname'])} (`{p['fid']}`)" for p in already_in_data[:70])
        if missing_from_data:
            lines.extend(["", f"**MISSING FROM USER DATA ({len(missing_from_data)})**"])
            lines.extend(f"• {discord.utils.escape_markdown(p['nickname'])} (`{p['fid']}`)" for p in missing_from_data[:70])
            if registered_players:
                lines.extend(["", f"**AUTO-REGISTERED ({len(registered_players)})**"])
                lines.extend(f"• {discord.utils.escape_markdown(p['nickname'])} (`{p['fid']}`)" for p in registered_players[:70])
            if registration_failed:
                lines.extend(["", f"**REGISTRATION NEEDS ATTENTION ({len(registration_failed)})**"])
                lines.extend(
                    f"• {discord.utils.escape_markdown(p['nickname'])} (`{p['fid']}`) — {discord.utils.escape_markdown(str(p.get('_registration_status') or 'unknown'))}"
                    for p in registration_failed[:70]
                )
        if imported or skipped:
            lines.extend(["", f"**Auto-register:** {imported} added · {skipped} not added"])
        if departed:
            grace = self.db.execute(
                "SELECT grace_hours FROM alliance_tags WHERE alliance_id=?", (alliance_id,)
            ).fetchone()
            if grace and grace["grace_hours"]:
                lines.append(f"New absences have a {grace['grace_hours']}-hour grace period.")
        if removed:
            lines.append(f"**REMOVED FROM BOT ALLIANCE ({len(removed)})**")
            lines.extend(f"• `{fid}`" for fid in removed)
        if hold:
            lines.append(f"**Roster changes deferred.** {hold}")
        chunks, buf = [], ""
        for line in lines:
            if len(buf) + len(line) + 1 > 1850 and buf:
                chunks.append(buf)
                buf = ""
            buf += line + "\n"
        if buf:
            chunks.append(buf)
        for chunk in chunks:
            try:
                msg = await channel.send(chunk)
                self.db.execute(
                    "INSERT OR REPLACE INTO report_messages(message_id,channel_id,delete_at) VALUES(?,?,?)",
                    (msg.id, channel.id, (utcnow() + timedelta(hours=24)).isoformat()),
                )
                self.db.commit()
            except (discord.Forbidden, discord.NotFound):
                log.warning("Bot cannot post the roster report to channel %s.", channel_id)
                return
            except discord.HTTPException:
                log.exception("Failed to post roster report to channel %s.", channel_id)
                return

    async def show_panel(self, interaction: discord.Interaction):
        """Open the panel using the same entry flow as Player Sync."""
        try:
            if not await require_global_admin(
                interaction, RosterSetupPanel.denial_text
            ):
                return
            view = RosterSetupPanel(self, interaction.user.id)
            await view.show(interaction)
        except Exception as exc:
            log.exception("Could not open the Auto Alliance Scan panel.")
            await report_failed_click(interaction, "Auto Alliance Scan panel", exc)

    async def run_scan(self, interaction, alliance_id=None):
        if self._scan_lock.locked():
            await interaction.edit_original_response(content="A roster scan is already running. Please try again shortly.")
            return
        async with self._scan_lock:
            if alliance_id is None:
                rows = self.db.execute("SELECT alliance_id,tag FROM alliance_tags ORDER BY alliance_id").fetchall()
            else:
                rows = self.db.execute("SELECT alliance_id,tag FROM alliance_tags WHERE alliance_id=?", (alliance_id,)).fetchall()
            if not rows:
                await interaction.edit_original_response(content="No saved alliance scans yet. Use New Scan to enter a KID and choose an alliance.")
                return
            successful = 0
            failures = []
            holds = set()
            await interaction.edit_original_response(
                content=f"Starting roster sync for **{len(rows)}** alliance(s)…",
                embed=None, view=None,
            )
            for index, row in enumerate(rows, start=1):
                aid = row["alliance_id"]
                await interaction.edit_original_response(
                    content=f"🔄 Syncing alliance **{row['tag']}** ({index}/{len(rows)})…"
                )
                try:
                    result = await self._scan_alliance(aid, row["tag"])
                    successful += 1
                    if result[-1]:
                        holds.add(result[-1])
                    try:
                        await self._post_report(
                            aid, *result
                        )
                    except Exception:
                        log.exception("Roster data saved, but report delivery failed for alliance %s.", aid)
                except Exception as exc:
                    log.exception("Roster scan failed for alliance %s", aid)
                    failures.append(f"Alliance {aid}: {str(exc)[:220]}")
            summary = f"Roster sync finished. Successful scans: **{successful}/{len(rows)}**."
            if holds:
                summary += "\n**Roster changes deferred.** " + " ".join(sorted(holds))
            if failures:
                summary += "\n" + "\n".join(f"⚠️ {failure}" for failure in failures[:8])
            hub = RosterHubPanel(self, interaction.user.id)
            await interaction.edit_original_response(content=summary[:1900], embed=hub.embed(), view=hub)

    @tasks.loop(minutes=5)
    async def auto_loop(self):
        if self._scan_lock.locked():
            return
        rows = self.db.execute(
            """
            SELECT t.alliance_id,t.tag,t.interval_hours,t.automatic,s.last_success,s.gift_deferred
            FROM alliance_tags t LEFT JOIN scan_state s USING (alliance_id)
            WHERE t.automatic=1 OR s.gift_deferred=1
            ORDER BY t.alliance_id
            """
        ).fetchall()
        async with self._scan_lock:
            for row in rows:
                aid = row["alliance_id"]
                try:
                    retry_deferred = row["gift_deferred"] and not self._gift_hold()
                    if not row["automatic"] and not retry_deferred:
                        continue
                    state = row["last_success"]
                    last = datetime.fromisoformat(state) if state else None
                    if last is not None and last.tzinfo is None:
                        last = last.replace(tzinfo=timezone.utc)
                    interval = row["interval_hours"] or self.setting("interval_hours")
                    if not retry_deferred and last is not None and utcnow() - last < timedelta(hours=interval):
                        continue
                    result = await self._scan_alliance(aid, row["tag"])
                    try:
                        await self._post_report(aid, *result)
                    except Exception:
                        log.exception("Automatic roster report delivery failed for alliance %s.", aid)
                except Exception:
                    log.exception("Automatic roster scan failed for alliance %s", aid)

    @auto_loop.before_loop
    async def before_auto_loop(self):
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=10)
    async def cleanup_loop(self):
        now = utcnow().isoformat()
        rows = self.db.execute(
            "SELECT message_id,channel_id FROM report_messages WHERE delete_at<=?", (now,)
        ).fetchall()
        for row in rows:
            channel = self.bot.get_channel(row["channel_id"])
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(row["channel_id"])
                except discord.NotFound:
                    self.db.execute("DELETE FROM report_messages WHERE message_id=?", (row["message_id"],))
                    self.db.commit()
                    continue
                except (discord.Forbidden, discord.HTTPException):
                    log.warning("Cannot access roster report channel %s yet; will retry cleanup.", row["channel_id"])
                    continue
            try:
                await channel.get_partial_message(row["message_id"]).delete()
            except discord.NotFound:
                pass
            except (discord.Forbidden, discord.HTTPException):
                log.warning("Could not delete expired roster report %s; will retry.", row["message_id"])
                continue
            self.db.execute("DELETE FROM report_messages WHERE message_id=?", (row["message_id"],))
            self.db.commit()

    @cleanup_loop.before_loop
    async def before_cleanup_loop(self):
        await self.bot.wait_until_ready()

    async def cog_unload(self):
        self.auto_loop.cancel()
        self.cleanup_loop.cancel()
        self.db.close()
class RosterSetupPanel(GlobalAdminView):
    """First-stage API setup and connection gate."""
    denial_text = "Only global administrators can manage Auto Alliance Scan."

    def __init__(self, cog, owner_id):
        super().__init__(cog, owner_id)
        self.cog = cog
        self.refresh()

    def api_ready(self):
        return all(str(self.cog.setting(key) or "").strip() for key in
                   ("base_url", "api_key", "alliance_path", "roster_path"))

    def refresh(self):
        configured = self.api_ready()
        self.set_api.style = discord.ButtonStyle.success if configured else discord.ButtonStyle.danger
        self.test_api.style = (discord.ButtonStyle.success
                               if self.cog.setting("api_test_ok") and configured
                               else discord.ButtonStyle.danger)
        self.sync_now.style = discord.ButtonStyle.secondary
        self.sync_now.disabled = False

    def embed(self):
        rows = self.cog.db.execute(
            "SELECT alliance_id,tag,kid,log_channel_id,automatic FROM alliance_tags ORDER BY tag"
        ).fetchall()
        total = len(rows)
        channels = sum(1 for row in rows if row["log_channel_id"])
        embed = discord.Embed(
            title="Alliance Roster Sync · Setup",
            description=(
                f"**Saved Alliances:** {total}\n"
                f"**Report Channels:** {channels}/{total} configured\n"
                f"**Default Scan Interval:** {self.cog.setting('interval_hours')}h\n"
                f"**API Settings:** {'🟢 Complete' if self.api_ready() else '🔴 Incomplete'}\n"
                f"**API Test:** {'🟢 Passed' if self.cog.setting('api_test_ok') and self.api_ready() else '🔴 Not verified'}"
            ),
            color=discord.Color.blurple(),
        )
        summary = [
            f"**{row['tag']}** · KID `{row['kid'] or '—'}` · "
            f"{'Automatic' if row['automatic'] else 'Manual'} · "
            f"{'<#' + str(row['log_channel_id']) + '>' if row['log_channel_id'] else 'No channel'}"
            for row in rows
        ]
        embed.add_field(
            name=f"Alliance Summary ({total})",
            value="\n".join(summary)[:1024] if summary else "No saved alliances yet. Use New Scan after connecting.",
            inline=False,
        )
        embed.add_field(
            name="Quick Setup",
            value=(
                "**Sync Now** — Connect to MightPulse. If the connection succeeds, continue to Alliance Menu. "
                "This does not start a roster scan.\n"
                "**Set API** — Configure the API URL, key, endpoint, and member-list path. "
                "Green means all required settings are present; red means something is missing.\n"
                "**Test API Connection** — Test the saved API credentials. Green means the test passed; red means it failed or has not passed."
            ),
            inline=False,
        )
        return embed

    async def show(self, interaction):
        await safe_edit_message(interaction, embed=self.embed(), view=self, content=None)

    @discord.ui.button(label="Sync Now", style=discord.ButtonStyle.secondary, row=0)
    async def sync_now(self, interaction, button):
        # Defer as a message update so the existing panel transitions in place.
        await interaction.response.defer()
        try:
            await self.cog.test_api_connection()
            self.cog.set_setting("api_test_ok", 1)
            button.style = discord.ButtonStyle.success
            button.disabled = True
            await interaction.edit_original_response(content="✅ **Sync Now connected to MightPulse.**", view=self)
            hub = RosterHubPanel(self.cog, interaction.user.id)
            await interaction.edit_original_response(
                content="✅ **MightPulse connected.**",
                embed=hub.embed(),
                view=hub,
            )
        except Exception as exc:
            self.cog.set_setting("api_test_ok", 0)
            self.refresh()
            await interaction.edit_original_response(
                content=f"❌ API connection failed: {str(exc)[:900]}",
                embed=self.embed(),
                view=self,
            )

    @discord.ui.button(label="Set API", style=discord.ButtonStyle.danger, row=0)
    async def set_api(self, interaction, button):
        await interaction.response.send_modal(RosterApiModal(self.cog))

    @discord.ui.button(label="Main Menu", style=discord.ButtonStyle.secondary, row=1)
    async def main_menu(self, interaction, button):
        main_menu_cog = self.cog.bot.get_cog("MainMenu")
        if main_menu_cog is None:
            await interaction.response.send_message(
                "Main Menu is currently unavailable. Please reopen the bot menu.",
                ephemeral=True,
            )
            return
        await main_menu_cog.show_main_menu(interaction)

    @discord.ui.button(label="Test API Connection", style=discord.ButtonStyle.danger, row=0)
    async def test_api(self, interaction, button):
        # Update this panel in place when the test finishes.
        await interaction.response.defer()
        try:
            await self.cog.test_api_connection()
            self.cog.set_setting("api_test_ok", 1)
            self.refresh()
            await interaction.edit_original_response(
                content="✅ MightPulse API connection successful.",
                embed=self.embed(),
                view=self,
            )
        except Exception as exc:
            self.cog.set_setting("api_test_ok", 0)
            self.refresh()
            await interaction.edit_original_response(
                content=f"❌ API connection failed: {str(exc)[:900]}",
                embed=self.embed(),                view=self,
            )


class RosterHubPanel(GlobalAdminView):
    """Second-stage menu: choose a sync target, discover alliances, or open settings."""
    denial_text = "Only global administrators can manage Auto Alliance Scan."

    def __init__(self, cog, owner_id):
        super().__init__(cog, owner_id)
        self.cog = cog

    def embed(self):
        rows = self.cog.db.execute(
            "SELECT alliance_id,tag,log_channel_id,automatic FROM alliance_tags ORDER BY tag"
        ).fetchall()
        total = len(rows)
        channels = sum(1 for row in rows if row["log_channel_id"])
        embed = discord.Embed(
            title="Alliance Roster Sync · Alliance Menu",
            description=(
                f"**Saved Alliances:** {total} · **Configured Channels:** {channels}/{total}\n"
                "Press **Sync Alliance** to choose all saved alliances or select one yourself. "
                "The scan will only start after you confirm."
            ),
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="Saved Alliances & Report Channels",
            value="\n".join(
                f"**{r['tag']}** · {'Automatic' if r['automatic'] else 'Manual'} · "
                f"{'<#' + str(r['log_channel_id']) + '>' if r['log_channel_id'] else 'Channel not set'}"
                for r in rows
            ) or "No saved alliances yet. Use New Scan to discover one.",
            inline=False,
        )
        embed.add_field(
            name="Button Guide",
            value=(
                "**Sync Alliance** — Open the complete saved-alliance selector. Choose all or one alliance, then confirm to start.\n"
                "**New Scan** — Search a kingdom by KID and add an alliance to the saved list.\n"
                "**Manage Alliances** — Open registration, scan mode, interval, report-channel, and review settings.\n"
                "**Back** — Return to API setup."
            ),
            inline=False,
        )
        return embed

    @discord.ui.button(label="Sync Alliance", style=discord.ButtonStyle.primary, row=0)
    async def sync_alliance(self, interaction, button):
        rows = self.cog.db.execute(
            "SELECT alliance_id,tag FROM alliance_tags ORDER BY tag"
        ).fetchall()
        if not rows:
            await interaction.response.send_message(
                "No saved alliances yet. Use New Scan to add an alliance first.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            "Choose **All saved alliances** or select one alliance. Press **Start Sync** when ready.",
            view=RosterSyncSelectView(self.cog, interaction.user.id, rows),
            ephemeral=True,
        )

    @discord.ui.button(label="New Scan", style=discord.ButtonStyle.success, row=0)
    async def new_scan(self, interaction, button):
        await interaction.response.send_modal(RosterKidModal(self.cog))

    @discord.ui.button(label="Manage Alliances", style=discord.ButtonStyle.secondary, row=0)
    async def manage(self, interaction, button):
        view = RosterManagementPanel(self.cog, interaction.user.id)
        await safe_edit_message(interaction, embed=view.embed(), view=view, content=None)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=0)
    async def back(self, interaction, button):
        view = RosterSetupPanel(self.cog, interaction.user.id)
        await safe_edit_message(interaction, embed=view.embed(), view=view, content=None)


class RosterSyncSelectView(GlobalAdminView):
    """Explicit all-or-one alliance picker with paging and a separate confirmation."""
    def __init__(self, cog, owner_id, rows, page=0, selected_alliance_id=None):
        super().__init__(cog, owner_id)
        self.cog = cog
        self.rows = list(rows)
        self.page = max(0, min(page, max(0, (len(self.rows) - 1) // 24)))
        self.selected_alliance_id = selected_alliance_id
        self._build()

    def _build(self):
        page_count = max(1, (len(self.rows) + 23) // 24)
        start = self.page * 24
        page_rows = self.rows[start:start + 24]
        options = [
            discord.SelectOption(
                label="All saved alliances",
                value="all",
                description=f"Sync all {len(self.rows)} saved alliances",
                default=self.selected_alliance_id is None,
            )
        ]
        options.extend(
            discord.SelectOption(
                label=str(row["tag"])[:100],
                value=str(row["alliance_id"]),
                default=self.selected_alliance_id == int(row["alliance_id"]),
            )
            for row in page_rows
        )
        select = discord.ui.Select(
            placeholder=f"Choose sync target · Page {self.page + 1}/{page_count}",
            options=options,
            min_values=1,
            max_values=1,
            row=0,
        )
        select.callback = self.choose
        self.add_item(select)

        if self.page > 0:
            previous = discord.ui.Button(
                label="Previous", style=discord.ButtonStyle.secondary, row=1
            )
            previous.callback = self.previous
            self.add_item(previous)
        if start + 24 < len(self.rows):
            following = discord.ui.Button(
                label="Next", style=discord.ButtonStyle.secondary, row=1
            )
            following.callback = self.next
            self.add_item(following)

        start_button = discord.ui.Button(
            label="Start Sync", style=discord.ButtonStyle.success, row=2
        )
        start_button.callback = self.start_sync
        self.add_item(start_button)

    def _summary(self):
        if self.selected_alliance_id is None:
            return f"Selected: **All saved alliances ({len(self.rows)})**."
        row = next(
            (item for item in self.rows
             if int(item["alliance_id"]) == self.selected_alliance_id),
            None,
        )
        return (
            f"Selected: **{row['tag']}**."
            if row else "Selected alliance is no longer registered. Please choose again."
        )

    async def choose(self, interaction):
        select = next(item for item in self.children if isinstance(item, discord.ui.Select))
        mark_selected(select)
        value = select.values[0]
        self.selected_alliance_id = None if value == "all" else int(value)
        await interaction.response.edit_message(
            content=self._summary() + " Press **Start Sync** to begin.",
            view=self,
        )

    async def previous(self, interaction):
        view = RosterSyncSelectView(
            self.cog, self.owner_id, self.rows, self.page - 1,
            self.selected_alliance_id,
        )
        await interaction.response.edit_message(view=view)

    async def next(self, interaction):
        view = RosterSyncSelectView(
            self.cog, self.owner_id, self.rows, self.page + 1,
            self.selected_alliance_id,
        )
        await interaction.response.edit_message(view=view)

    async def start_sync(self, interaction):
        # Refresh registration data before scanning so a removed alliance cannot be selected.
        rows = self.cog.db.execute(
            "SELECT alliance_id,tag FROM alliance_tags ORDER BY tag"
        ).fetchall()
        if self.selected_alliance_id is not None and not any(
            int(row["alliance_id"]) == self.selected_alliance_id for row in rows
        ):
            await interaction.response.edit_message(
                content="That alliance is no longer saved. Reopen the selector and choose again.",
                view=None,
            )
            return
        await interaction.response.defer()
        await self.cog.run_scan(interaction, self.selected_alliance_id)


class RosterManagementPanel(GlobalAdminView):
    """Dedicated alliance-management screen; no legacy setup or scan controls."""
    denial_text = "Only global administrators can manage Auto Alliance Scan."

    def __init__(self, cog, owner_id):
        super().__init__(cog, owner_id)
        self.cog = cog

    def embed(self):
        rows = self.cog.db.execute(
             "SELECT alliance_id,tag,kid,log_channel_id,automatic,auto_register,interval_hours,grace_hours,removal_action "
            "FROM alliance_tags ORDER BY tag"
        ).fetchall()
        total = len(rows)
        channels = sum(1 for row in rows if row["log_channel_id"])
        embed = discord.Embed(
            title="Alliance Roster Sync · Manage Alliances",
            description=(
                f"**Saved Alliances:** {total} · **Report Channels:** {channels}/{total}"
            ),
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name=f"Alliance Settings ({total})",
            value="\n".join(
                f"**{row['tag']}** · KID `{row['kid'] or '—'}` · "
                f"{'Automatic' if row['automatic'] else 'Manual'} · "
                f"{row['interval_hours'] or self.cog.setting('interval_hours')}h · "
                f"Auto Register: {'ON' if row['auto_register'] else 'OFF'} · "
                f"Auto Remove: {row['removal_action'] or 'OFF'} · Grace: {row['grace_hours'] or 'unset'} · "
                f"{'<#' + str(row['log_channel_id']) + '>' if row['log_channel_id'] else 'No report channel'}"
                for row in rows
            )[:1024] or "No alliances registered. Use **Back** and choose **New Scan**.",
            inline=False,
        )
        embed.add_field(
            name="Management Guide",
            value=(
                "**Alliance Settings** — Set auto-register, scan interval, grace period and removal action.\n"
                "**Manual / Automatic** — Choose which saved alliances use scheduled scans.\n"
                "**Set Report Channel** — Assign a report channel to a saved alliance.\n"
                "**Review New Members** — Review discoveries before importing them.\n"
                "**Back** — Return to the Alliance Menu."
            ),
            inline=False,
        )
        return embed

    async def show(self, interaction):
        await safe_edit_message(interaction, embed=self.embed(), view=self, content=None)

    @discord.ui.button(label="Alliance Settings", style=discord.ButtonStyle.primary, row=0)
    async def settings(self, interaction, button):
        rows = self.cog.db.execute(
            "SELECT * FROM alliance_tags ORDER BY tag"
        ).fetchall()
        if not rows:
            await interaction.response.edit_message(content="Save an alliance using New Scan.")
            return
        view = RosterSettingsView(self.cog, interaction.user.id, rows)
        await interaction.response.edit_message(content="Choose a saved alliance.", embed=None, view=view)

    @discord.ui.button(label="Manual / Automatic", style=discord.ButtonStyle.secondary, row=1)
    async def mode(self, interaction, button):
        await interaction.response.edit_message(
            content="Choose which saved alliance(s) should use Manual or Automatic mode.",
            embed=None, view=RosterModeSelectView(self.cog, interaction.user.id),
        )

    @discord.ui.button(label="Set Report Channel", style=discord.ButtonStyle.secondary, row=2)
    async def channel(self, interaction, button):
        rows = self.cog.db.execute(
            "SELECT alliance_id,tag FROM alliance_tags ORDER BY tag"
        ).fetchall()
        if not rows:
            await interaction.response.edit_message(content="Save an alliance first using New Scan.")
            return
        await interaction.response.edit_message(
            content="Choose the alliance, then choose its report channel.",
            embed=None, view=RosterChannelSelectView(self.cog, rows, interaction.user.id),
        )

    @discord.ui.button(label="Review New Members", style=discord.ButtonStyle.secondary, row=2)
    async def review(self, interaction, button):
        view = ReviewView(self.cog, interaction.user.id)
        await view.show(interaction)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=3)
    async def back(self, interaction, button):
        view = RosterHubPanel(self.cog, interaction.user.id)
        await safe_edit_message(interaction, embed=view.embed(), view=view, content=None)


class RosterSettingsView(GlobalAdminView):
    def __init__(self, cog, owner_id, rows, page=0):
        super().__init__(cog, owner_id)
        self.cog, self.owner_id, self.rows, self.page = cog, owner_id, rows, page
        options = []
        for row in rows[page * 25:(page + 1) * 25]:
            linked = cog._alliance_info(row["alliance_id"])
            name = linked[1] if linked else str(row["alliance_id"])
            options.append(discord.SelectOption(
                label=str(row["tag"])[:100], value=str(row["alliance_id"]),
                description=f"Alliance Bot Data Link: {name}"[:100],
            ))
        self.target = discord.ui.Select(placeholder="Choose alliance", options=options, row=0)
        self.target.callback = self.choose
        self.add_item(self.target)
        self.previous.disabled = page == 0
        self.next.disabled = (page + 1) * 25 >= len(rows)

    async def choose(self, interaction):
        alliance_id = int(self.target.values[0])
        row = self.cog.db.execute(
            "SELECT * FROM alliance_tags WHERE alliance_id=?", (alliance_id,)
        ).fetchone()
        if not row:
            await interaction.response.edit_message(content="This alliance is no longer saved.")
            return
        name = mark_selected(self.target)
        await interaction.response.send_modal(RosterPolicyModal(self.cog, row))
        await interaction.edit_original_response(content=f"Selected alliance: **{name}**", view=self)

    @discord.ui.button(label="Previous", row=1)
    async def previous(self, interaction, button):
        await interaction.response.edit_message(view=RosterSettingsView(
            self.cog, self.owner_id, self.rows, self.page - 1
        ))

    @discord.ui.button(label="Next", row=1)
    async def next(self, interaction, button):
        await interaction.response.edit_message(view=RosterSettingsView(
            self.cog, self.owner_id, self.rows, self.page + 1
        ))

    @discord.ui.button(label="Back", row=1)
    async def back(self, interaction, button):
        await RosterManagementPanel(self.cog, self.owner_id).show(interaction)


class RosterPolicyModal(discord.ui.Modal, title="Alliance Settings"):
    hours = discord.ui.TextInput(label="Scan interval in hours (1–720)", max_length=3)
    auto_add = discord.ui.TextInput(label="Auto Register (on or off)", max_length=3)
    grace = discord.ui.TextInput(label="Grace period in hours (1–720)", required=False, max_length=3)
    removal = discord.ui.TextInput(label="Auto Remove (off, unlink, or delete)", max_length=6)

    def __init__(self, cog, row):
        super().__init__()
        self.title = f"Alliance Settings · {row['tag']}"[:45]
        self.cog, self.row = cog, row
        self.hours.default = str(row["interval_hours"] or cog.setting("interval_hours"))
        self.auto_add.default = "on" if row["auto_register"] else "off"
        self.grace.default = str(row["grace_hours"] or "")
        self.removal.default = row["removal_action"] or "off"

    async def on_submit(self, interaction):
        if not await require_global_admin(interaction, RosterManagementPanel.denial_text):
            return
        hours = int_or_none(self.hours.value)
        auto_add = self.auto_add.value.strip().lower()
        grace = self.grace.value.strip()
        grace_hours = int_or_none(grace)
        removal = self.removal.value.strip().lower()
        if (hours is None or not 1 <= hours <= 720 or auto_add not in ("on", "off")
                or (grace and (grace_hours is None or not 1 <= grace_hours <= 720))
                or removal not in ("off", "unlink", "delete")
                or (removal != "off" and grace_hours is None)):
            await interaction.response.edit_message(
                content="Enter valid settings. Auto Remove requires a grace period."
            )
            return
        self.cog.db.execute("""
            UPDATE alliance_tags SET interval_hours=?,auto_register=?,grace_hours=?,removal_action=?
            WHERE alliance_id=? AND tag=? AND kid IS ?
        """, (hours, int(auto_add == "on"), grace_hours, None if removal == "off" else removal,
              self.row["alliance_id"], self.row["tag"], self.row["kid"]))
        changed = self.cog.db.execute("SELECT changes()").fetchone()[0]
        self.cog.db.commit()
        view = RosterManagementPanel(self.cog, interaction.user.id)
        await interaction.response.edit_message(
            content=f"Settings saved for **{self.row['tag']}**." if changed else "The alliance link changed. Reopen settings.",
            embed=view.embed(), view=view,
        )


class RosterApiModal(discord.ui.Modal, title="Roster API Configuration"):
    base_url = discord.ui.TextInput(label="Base URL", default="https://api.mightpulse.com", max_length=200)
    api_key = discord.ui.TextInput(
        label="API Key (leave blank to keep current)",
        required=False, style=discord.TextStyle.short, max_length=300,
    )
    path = discord.ui.TextInput(
        label="Alliance endpoint path",
        default="/v1/alliances/{kid}/{tag}?include=info,roster&wait=30",
        max_length=300,
    )
    roster_path = discord.ui.TextInput(
        label="Member list JSON path", default="members", max_length=100,
    )

    def __init__(self, cog):
        super().__init__()
        self.cog = cog
        self.base_url.default = self.cog.setting("base_url")
        self.path.default = self.cog.setting("alliance_path")
        self.roster_path.default = self.cog.setting("roster_path")

    async def on_submit(self, interaction):
        base_url = str(self.base_url.value).strip().rstrip("/")
        endpoint = str(self.path.value).strip()
        roster_path = str(self.roster_path.value).strip()
        if not base_url or not endpoint or not roster_path:
            await interaction.response.send_message(
                "Base URL, endpoint path, and member list path are required.", ephemeral=True
            )
            return
        self.cog.set_setting("base_url", base_url)
        self.cog.set_setting("alliance_path", endpoint)
        self.cog.set_setting("roster_path", roster_path)
        self.cog.set_setting("api_test_ok", 0)
        # Never display the saved key in the modal; a blank value preserves it.
        if str(self.api_key.value or "").strip():
            self.cog.set_setting("api_key", str(self.api_key.value).strip())
        view = RosterSetupPanel(self.cog, interaction.user.id)
        await interaction.response.edit_message(
            content="Roster API settings saved. Use Test API Connection to verify the key.",
            embed=view.embed(), view=view,
        )

class RosterKidModal(discord.ui.Modal, title="Start New Alliance Scan"):
    kid = discord.ui.TextInput(label="Kingdom ID (KID)", placeholder="Enter kingdom number", max_length=8)

    def __init__(self, cog):
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction):
        kid = int_or_none(self.kid.value)
        if kid is None or kid <= 0:
            await interaction.response.edit_message(content="Enter a valid positive KID.")
            return
        await interaction.response.defer()
        try:
            alliances = await self.cog._kingdom_alliances(kid)
            await interaction.edit_original_response(
                content=f"Found {len(alliances)} alliances in KID {kid}. Choose the alliance to scan.",
                embed=None, view=ExternalAllianceSelectView(self.cog, interaction.user.id, alliances))
        except Exception as exc:
            await interaction.edit_original_response(content=f"Could not load kingdom alliances: {str(exc)[:1000]}")


class ExternalAllianceSelectView(GlobalAdminView):
    def __init__(self, cog, owner_id, alliances, page=0):
        super().__init__(cog, owner_id)
        self.cog, self.alliances, self.page = cog, alliances, page
        start = page * 25
        options = [
            discord.SelectOption(label=(str(a["name"]) + " [" + str(a["tag"]) + "]")[:100],
                                 value=str(i), description=("Power: " + format(a["power"], ","))[:100])
            for i, a in enumerate(alliances[start:start+25], start=start)
        ]
        select = discord.ui.Select(placeholder=f"Choose alliance ({page+1}/{max(1,(len(alliances)+24)//25)})", options=options, row=0)
        select.callback = self.choose
        self.add_item(select)
        if page > 0:
            button = discord.ui.Button(label="Previous", row=1)
            button.callback = self.previous
            self.add_item(button)
        if start + 25 < len(alliances):
            button = discord.ui.Button(label="Next", row=1)
            button.callback = self.next
            self.add_item(button)

    @discord.ui.button(label="Back", row=2)
    async def back(self, interaction, button):
        hub = RosterHubPanel(self.cog, interaction.user.id)
        await safe_edit_message(interaction, embed=hub.embed(), view=hub, content=None)

    async def previous(self, interaction):
        await interaction.response.edit_message(view=ExternalAllianceSelectView(self.cog, self.owner_id, self.alliances, self.page-1))

    async def next(self, interaction):
        await interaction.response.edit_message(view=ExternalAllianceSelectView(self.cog, self.owner_id, self.alliances, self.page+1))

    async def choose(self, interaction):
        select = next(x for x in self.children if isinstance(x, discord.ui.Select))
        source = self.alliances[int(select.values[0])]
        name = mark_selected(select)
        await interaction.response.edit_message(content=f"Selected **{name}**. Loading roster…", view=self)
        try:
            roster = await self.cog._api_roster(source["kid"], source["tag"])
            with sqlite3.connect("db/alliance.sqlite", timeout=20) as conn:
                targets = conn.execute("SELECT alliance_id,name,kid FROM alliance_list WHERE kid=? ORDER BY name", (source["kid"],)).fetchall()
            if not targets:
                await interaction.edit_original_response(content=f"Selected **{name}** · {len(roster)} members. No bot alliances are configured for KID {source['kid']}.", view=self)
                return
            await interaction.edit_original_response(
                content=f"Selected {source['name']} [{source['tag']}] · {len(roster)} members found. Choose the destination alliance.",
                view=TargetAllianceSelectView(self.cog, interaction.user.id, source, roster, targets))
        except Exception as exc:
            await interaction.edit_original_response(content=f"Alliance scan failed: {str(exc)[:1000]}")


class TargetAllianceSelectView(GlobalAdminView):
    def __init__(self, cog, owner_id, source, roster, targets):
        super().__init__(cog, owner_id)
        self.cog, self.source, self.roster = cog, source, roster
        options = [discord.SelectOption(label=str(x[1])[:100], value=str(x[0]), description=f"KID {x[2]}")
                   for x in targets[:25]]
        select = discord.ui.Select(placeholder="Alliance Bot Data Link", options=options, row=0)
        select.callback = self.choose_target
        self.add_item(select)
        # Restrict the picker to channels that can receive roster report messages.
        channel = discord.ui.ChannelSelect(
            placeholder="Choose report channel",
            channel_types=[
                discord.ChannelType.text,
                discord.ChannelType.news,
                discord.ChannelType.public_thread,
                discord.ChannelType.private_thread,
                discord.ChannelType.news_thread,
            ],
            min_values=1,
            max_values=1,
            row=1,
        )
        channel.callback = self.choose_channel
        self.add_item(channel)
        self.target_id = None

    @discord.ui.button(label="Back", row=2)
    async def back(self, interaction, button):
        hub = RosterHubPanel(self.cog, interaction.user.id)
        await safe_edit_message(interaction, embed=hub.embed(), view=hub, content=None)

    async def choose_target(self, interaction):
        select = next(x for x in self.children if isinstance(x, discord.ui.Select))
        self.target_id = int(select.values[0])
        name = mark_selected(select)
        await interaction.response.edit_message(
            content=f"Selected **{self.source['tag']}** → **{name}**. Choose the report channel.", view=self
        )

    async def choose_channel(self, interaction):
        if not self.target_id:
            await interaction.response.edit_message(content="Choose the destination bot alliance first.")
            return
        channel = next(x for x in self.children if isinstance(x, discord.ui.ChannelSelect)).values[0]
        
        source, target_id = self.source, self.target_id
        if self.cog._scan_lock.locked():
            await interaction.response.edit_message(content="A scan is running. Try again shortly.")
            return
        await interaction.response.defer()
        async with self.cog._scan_lock:
            linked = self.cog._alliance_info(target_id)
            if not linked or int_or_none(linked[2]) != source["kid"]:
                await interaction.edit_original_response(content="The bot alliance KID changed. Start a New Scan.")
                return
            previous = self.cog.db.execute(
                "SELECT tag,kid FROM alliance_tags WHERE alliance_id=?", (target_id,)
            ).fetchone()
            if previous and (previous["tag"] != source["tag"] or previous["kid"] not in (None, source["kid"])):
                for table in ("roster_members", "roster_absences", "scan_state", "pending_imports"):
                    self.cog.db.execute(f"DELETE FROM {table} WHERE alliance_id=?", (target_id,))
                self.cog.db.execute("""
                    UPDATE alliance_tags SET automatic=0,auto_register=0,grace_hours=NULL,removal_action=NULL
                    WHERE alliance_id=?
                """, (target_id,))
            self.cog.db.execute("""
                INSERT INTO alliance_tags(alliance_id,tag,kid,log_channel_id) VALUES(?,?,?,?)
                ON CONFLICT(alliance_id) DO UPDATE SET
                    tag=excluded.tag,kid=excluded.kid,log_channel_id=excluded.log_channel_id
            """, (target_id, source["tag"], source["kid"], channel.id))
            self.cog.db.commit()
            try:
                result = await self.cog._scan_alliance(
                    target_id, source["tag"], self.roster if previous is None else None
                )
                await self.cog._post_report(target_id, *result)
                message = f"Saved {source['tag']} → {linked[1]}. Scanned {result[1]} members."
                if result[-1]:
                    message += f"\n**Roster changes deferred.** {result[-1]}"
            except Exception as exc:
                log.exception("Initial roster scan or report failed for %s", target_id)
                message = f"Alliance link saved. Scan or report failed: {str(exc)[:500]}"
        view = RosterManagementPanel(self.cog, interaction.user.id)
        await interaction.edit_original_response(content=message, embed=view.embed(), view=view)


class RosterModeSelectView(GlobalAdminView):
    """Per-alliance manual/automatic controls for saved roster scans."""
    def __init__(self, cog, owner_id):
        super().__init__(cog, owner_id)
        self.cog = cog
        self.selected = None
        rows = self.cog.db.execute(
            "SELECT alliance_id,tag,automatic FROM alliance_tags ORDER BY tag"
        ).fetchall()
        options = [discord.SelectOption(label="All saved alliances", value="all")]
        options.extend(
            discord.SelectOption(
                label=str(row["tag"])[:100], value=str(row["alliance_id"]),
                description="Automatic" if row["automatic"] else "Manual",
            ) for row in rows[:24]
        )
        target = discord.ui.Select(placeholder="Choose one alliance or all", options=options, row=0)
        target.callback = self.choose_target
        self.add_item(target)
        mode = discord.ui.Select(
            placeholder="Choose Manual or Automatic",            options=[
                discord.SelectOption(label="Manual", value="manual"),
                discord.SelectOption(label="Automatic", value="automatic"),
            ], row=1,
        )
        mode.callback = self.choose_mode
        self.add_item(mode)

    @discord.ui.button(label="Back", row=3)
    async def back(self, interaction, button):
        await RosterManagementPanel(self.cog, interaction.user.id).show(interaction)

    async def choose_target(self, interaction):
        select = next(item for item in self.children
                      if isinstance(item, discord.ui.Select) and item.row == 0)
        self.selected = select.values[0]
        self.selected_name = mark_selected(select)
        mode = next(item for item in self.children if isinstance(item, discord.ui.Select) and item.row == 1)
        for option in mode.options:
            option.default = False
        await interaction.response.edit_message(
            content=f"Selected **{self.selected_name}**. Choose Manual or Automatic.", view=self
        )

    async def choose_mode(self, interaction):
        select = next(item for item in self.children
                      if isinstance(item, discord.ui.Select) and item.row == 1)
        if self.selected is None:
            await interaction.response.edit_message(content="Choose an alliance or All saved alliances first.")
            return
        mark_selected(select)
        automatic = 1 if select.values[0] == "automatic" else 0
        if self.selected == "all":
            self.cog.db.execute(
                "UPDATE alliance_tags SET automatic=?", (automatic,)
            )
        else:
            self.cog.db.execute(
                "UPDATE alliance_tags SET automatic=? WHERE alliance_id=?",
                (automatic, int(self.selected)),
            )
        affected = self.cog.db.execute("SELECT changes()").fetchone()[0]
        self.cog.db.commit()
        label = "Automatic (scheduled scans)" if automatic else "Manual (no scheduled scans)"
        await interaction.response.edit_message(
            content=f"Saved **{label}** for **{self.selected_name}** ({affected} alliance(s)).", view=self
        )


class RosterChannelSelectView(GlobalAdminView):
    def __init__(self, cog, rows, owner_id):
        super().__init__(cog, owner_id)
        self.cog = cog
        self.selected_alliance_id = None
        options = [
            discord.SelectOption(label=str(row["tag"])[:100], value=str(row["alliance_id"]))
            for row in rows[:25]
        ]
        alliance_select = discord.ui.Select(
            placeholder="Select alliance",
            options=options,
            row=0,
        )
        alliance_select.callback = self.select_alliance
        self.add_item(alliance_select)
        channel_select = discord.ui.ChannelSelect(
            placeholder="Select report channel",
            channel_types=[
                discord.ChannelType.text,
                discord.ChannelType.news,
                discord.ChannelType.public_thread,
                discord.ChannelType.private_thread,
                discord.ChannelType.news_thread,
            ],
            min_values=1,
            max_values=1,
            row=1,
        )
        channel_select.callback = self.select_channel
        self.add_item(channel_select)

    @discord.ui.button(label="Back", row=3)
    async def back(self, interaction, button):
        await RosterManagementPanel(self.cog, interaction.user.id).show(interaction)

    async def select_alliance(self, interaction):
        select = next(item for item in self.children if isinstance(item, discord.ui.Select))
        self.selected_alliance_id = int(select.values[0])
        self.selected_name = mark_selected(select)
        row = self.cog.db.execute(
            "SELECT log_channel_id FROM alliance_tags WHERE alliance_id=?", (self.selected_alliance_id,)
        ).fetchone()
        channel_id = row["log_channel_id"] if row else None
        current = f"<#{channel_id}>" if channel_id else "None"
        channel_menu = next(item for item in self.children if isinstance(item, discord.ui.ChannelSelect))
        channel_menu.default_values = [discord.Object(id=channel_id)] if channel_id else []
        await interaction.response.edit_message(
            content=f"Selected alliance: **{self.selected_name}**\nCurrent report channel: {current}", view=self
        )

    async def select_channel(self, interaction):
        select = next(item for item in self.children if isinstance(item, discord.ui.ChannelSelect))
        if self.selected_alliance_id is None:
            await interaction.response.edit_message(content="Select an alliance first.")
            return
        await self.save_channel(interaction, select.values[0].id)

    async def save_channel(self, interaction, channel_id):
        updated = self.cog.db.execute(
            "UPDATE alliance_tags SET log_channel_id=? WHERE alliance_id=?",
            (channel_id, self.selected_alliance_id),
        )
        self.cog.db.commit()
        if not updated.rowcount:
            await interaction.response.edit_message(content="This alliance is no longer saved.")
            return
        menu = next(item for item in self.children if isinstance(item, discord.ui.ChannelSelect))
        menu.default_values = [discord.Object(id=channel_id)]
        await interaction.response.edit_message(
            content=f"✅ Saved report channel for **{self.selected_name}** → <#{channel_id}>.", view=self
        )

    @discord.ui.button(label="Use This Channel", style=discord.ButtonStyle.secondary, row=2)
    async def use_current(self, interaction, button):
        if self.selected_alliance_id is None or not isinstance(interaction.channel, (discord.TextChannel, discord.Thread)):
            await interaction.response.edit_message(content="Select an alliance and use a text, announcement, or thread channel.")
            return
        await self.save_channel(interaction, interaction.channel_id)


class ReviewView(GlobalAdminView):
    PAGE_SIZE = 15

    def __init__(self, cog, owner_id, page=0):
        super().__init__(cog, owner_id)
        self.cog = cog
        self.selected = set()
        count = self.cog.db.execute(
            "SELECT COUNT(*) FROM pending_imports WHERE status='pending'"
        ).fetchone()[0]
        self.pages = max(1, (count + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self.page = min(max(0, page), self.pages - 1)
        self.rows = self.cog.db.execute("""
            SELECT p.*, t.tag FROM pending_imports p
            LEFT JOIN alliance_tags t ON t.alliance_id = p.alliance_id
            WHERE p.status='pending'
            ORDER BY p.discovered_at,p.alliance_id,p.fid LIMIT ? OFFSET ?
        """, (self.PAGE_SIZE, self.page * self.PAGE_SIZE)).fetchall()
        self.previous.disabled = self.page == 0
        self.next_page.disabled = self.page + 1 >= self.pages
        if self.rows:
            self.picker = discord.ui.Select(
                placeholder="Select players on this page", row=0, min_values=0, max_values=len(self.rows),
                options=[
                    discord.SelectOption(
                        label=f"{row['nickname'] or row['fid']} · {row['tag'] or row['alliance_id']}"[:100],
                        description=f"FID {row['fid']}", value=str(index)
                    ) for index, row in enumerate(self.rows)
                ],
            )
            self.picker.callback = self.choose
            self.add_item(self.picker)

    async def show(self, interaction, content=None):
        embed = discord.Embed(title="New Members Review", color=discord.Color.gold())
        embed.description = (
            "\n".join(
                f"**{discord.utils.escape_markdown(str(r['nickname'] or r['fid']))[:95]}**"
                f" · `{r['fid']}` · {discord.utils.escape_markdown(str(r['tag'] or r['alliance_id']))[:50]}"
                for r in self.rows
            ) or "No pending discoveries."
        )
        embed.set_footer(text=f"Page {self.page + 1}/{self.pages} · {len(self.selected)} selected")
        self.import_selected.disabled = self.keep_selected.disabled = not self.selected
        await safe_edit_message(interaction, content=content, embed=embed, view=self)

    async def choose(self, interaction):
        self.selected = set(self.picker.values)
        for option in self.picker.options:
            option.default = option.value in self.selected
        await self.show(interaction)

    @discord.ui.button(label="Previous", row=1)
    async def previous(self, interaction, button):
        await ReviewView(self.cog, self.owner_id, self.page - 1).show(interaction)

    @discord.ui.button(label="Next", row=1)
    async def next_page(self, interaction, button):
        await ReviewView(self.cog, self.owner_id, self.page + 1).show(interaction)

    @discord.ui.button(label="Back", row=1)
    async def back(self, interaction, button):
        await RosterManagementPanel(self.cog, interaction.user.id).show(interaction)

    @discord.ui.button(label="Import Selected", style=discord.ButtonStyle.success, row=2)
    async def import_selected(self, interaction, button):
        await self.apply(interaction, import_players=True)

    @discord.ui.button(label="Keep Selected Without Importing", style=discord.ButtonStyle.secondary, row=2)
    async def keep_selected(self, interaction, button):
        await self.apply(interaction, import_players=False)

    async def apply(self, interaction, *, import_players):
        rows = [row for i, row in enumerate(self.rows) if str(i) in self.selected]
        await interaction.response.defer()
        if not rows:
            await self.show(interaction, "Select players first.")
            return
        if import_players and (hold := self.cog._gift_hold()):
            await self.show(interaction, f"Import on hold. {hold}")
            return
        applied = skipped = 0
        for selected in rows:
            key = (selected["alliance_id"], selected["fid"], selected["discovered_at"])
            row = self.cog.db.execute("""
                SELECT * FROM pending_imports WHERE alliance_id=? AND fid=?
                AND discovered_at=? AND status='pending'
            """, key).fetchone()
            if row is None:
                skipped += 1
                continue
            if not import_players:
                self.cog.db.execute("""
                    UPDATE pending_imports SET status='kept'
                    WHERE alliance_id=? AND fid=? AND discovered_at=? AND status='pending'
                """, key)
                self.cog.db.commit()
                applied += 1
                continue
            try:
                outcome = await self.cog._import_one(row["alliance_id"], dict(row))
            except Exception:
                log.exception("Manual roster import failed for player %s.", row["fid"])
                outcome = "error"
            if outcome == "already-exists":
                self.cog.db.execute("""
                    UPDATE pending_imports SET status='already_exists'
                    WHERE alliance_id=? AND fid=? AND discovered_at=? AND status='pending'
                """, key)
                self.cog.db.commit()
            applied += outcome == "imported"
            skipped += outcome != "imported"
        label = "Imported" if import_players else "Kept without importing"
        await ReviewView(self.cog, self.owner_id, self.page).show(
            interaction, f"{label}: **{applied}** · Skipped: **{skipped}**"
        )


async def setup(bot):
    await bot.add_cog(AllianceRosterSync(bot))
