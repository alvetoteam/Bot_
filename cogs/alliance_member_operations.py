import discord
from discord.ext import commands
from discord import app_commands
import sqlite3
import asyncio
import time
from typing import List
from datetime import datetime
import os
import csv
import io
import re
from .login_handler import LoginHandler
from .alliance import resolve_alliance_kid, kingdom_lock_reason
from .process_queue import MEMBER_ADD, PreemptedException
from .pimp_my_bot import safe_edit_message

def add_member_navigation(view, owner_id, back=None):
    async def check(interaction):
        if interaction.user.id == owner_id:
            return True
        await interaction.response.send_message("This menu belongs to another user.", ephemeral=True)
        return False

    view.interaction_check = check
    if back is not None:
        back_button = discord.ui.Button(label="Back", style=discord.ButtonStyle.secondary, row=4)
        back_button.callback = back
        view.add_item(back_button)

    async def close(interaction):
        await interaction.response.defer()
        try:
            await interaction.delete_original_response()
        except discord.NotFound:
            pass
        except discord.Forbidden:
            await safe_edit_message(interaction, content="Closed.", clear_attachments=True)

    close_button = discord.ui.Button(label="Close", style=discord.ButtonStyle.danger, row=4)
    close_button.callback = close
    view.add_item(close_button)
    return view


def member_page_back(view, embed):
    async def back(interaction):
        await safe_edit_message(interaction, embed=embed, view=view, clear_attachments=True)
    return back


def member_result_view(owner_id, back):
    return add_member_navigation(discord.ui.View(timeout=300), owner_id, back)


class PaginationView(discord.ui.View):
    def __init__(self, chunks: List[discord.Embed], author_id: int):
        super().__init__(timeout=7200)
        self.chunks = chunks
        self.current_page = 0
        self.message = None
        self.author_id = author_id
        self.update_buttons()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("You cannot use these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(emoji="⬅️", style=discord.ButtonStyle.blurple, disabled=True)
    async def previous_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_page_change(interaction, -1)

    @discord.ui.button(emoji="➡️", style=discord.ButtonStyle.blurple)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_page_change(interaction, 1)

    async def _handle_page_change(self, interaction: discord.Interaction, change: int):
        self.current_page = max(0, min(self.current_page + change, len(self.chunks) - 1))
        self.update_buttons()
        await self.update_page(interaction)

    def update_buttons(self):
        self.previous_page.disabled = self.current_page == 0
        self.next_page.disabled = self.current_page == len(self.chunks) - 1

    async def update_page(self, interaction: discord.Interaction):
        embed = self.chunks[self.current_page]
        embed.set_footer(text=f"Page {self.current_page + 1}/{len(self.chunks)}")
        await interaction.response.edit_message(embed=embed, view=self)

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

def fix_rtl(text):
    return f"\u202B{text}\u202C"

class AllianceMemberOperations(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.conn_alliance = sqlite3.connect('db/alliance.sqlite')
        self.c_alliance = self.conn_alliance.cursor()
        
        self.conn_users = sqlite3.connect('db/users.sqlite')
        self.c_users = self.conn_users.cursor()
        
        self.level_mapping = {
            31: "30-1", 32: "30-2", 33: "30-3", 34: "30-4",
            35: "TG 1", 36: "TG 1 - 1", 37: "TG 1 - 2", 38: "TG 1 - 3", 39: "TG 1 - 4",
            40: "TG 2", 41: "TG 2 - 1", 42: "TG 2 - 2", 43: "TG 2 - 3", 44: "TG 2 - 4",
            45: "TG 3", 46: "TG 3 - 1", 47: "TG 3 - 2", 48: "TG 3 - 3", 49: "TG 3 - 4",
            50: "TG 4", 51: "TG 4 - 1", 52: "TG 4 - 2", 53: "TG 4 - 3", 54: "TG 4 - 4",
            55: "TG 5", 56: "TG 5 - 1", 57: "TG 5 - 2", 58: "TG 5 - 3", 59: "TG 5 - 4",
            60: "TG 6", 61: "TG 6 - 1", 62: "TG 6 - 2", 63: "TG 6 - 3", 64: "TG 6 - 4",
            65: "TG 7", 66: "TG 7 - 1", 67: "TG 7 - 2", 68: "TG 7 - 3", 69: "TG 7 - 4",
            70: "TG 8", 71: "TG 8 - 1", 72: "TG 8 - 2", 73: "TG 8 - 3", 74: "TG 8 - 4",
            75: "TG 9", 76: "TG 9 - 1", 77: "TG 9 - 2", 78: "TG 9 - 3", 79: "TG 9 - 4",
            80: "TG 10", 81: "TG 10 - 1", 82: "TG 10 - 2", 83: "TG 10 - 3", 84: "TG 10 - 4"
        }

        self.fl_emojis = {
            range(35, 40): "<:fc1:1326751863764156528>",
            range(40, 45): "<:fc2:1326751886954594315>",
            range(45, 50): "<:fc3:1326751903912034375>",
            range(50, 55): "<:fc4:1326751938674692106>",
            range(55, 60): "<:fc5:1326751952750776331>",
            range(60, 65): "<:fc6:1326751966184869981>",
            range(65, 70): "<:fc7:1326751983939489812>",
            range(70, 75): "<:fc8:1326751996707082240>",
            range(75, 80): "<:fc9:1326752008505528331>",
            range(80, 85): "<:fc10:1326752023001174066>"
        }

        self.log_directory = 'log'
        if not os.path.exists(self.log_directory):
            os.makedirs(self.log_directory)
        self.log_file = os.path.join(self.log_directory, 'alliance_memberlog.txt')
        
        # Initialize login handler for centralized API management
        self.login_handler = LoginHandler()

    def log_message(self, message: str):
        timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        log_entry = f"[{timestamp}] {message}\n"
        
        with open(self.log_file, 'a', encoding='utf-8') as f:
            f.write(log_entry)

    def get_fl_emoji(self, fl_level: int) -> str:
        for level_range, emoji in self.fl_emojis.items():
            if fl_level in level_range:
                return emoji
        return "🏰"

    async def show_manage_members_for(self, interaction: discord.Interaction, alliance_id: int):
        alliances, _, _ = await self.get_admin_alliances(interaction.user.id, interaction.guild_id)
        alliance = next((row for row in alliances if row[0] == alliance_id), None)
        if alliance is None:
            await interaction.response.send_message(
                "❌ You do not have access to this alliance.", ephemeral=True
            )
            return
        await self.handle_member_operations(interaction, alliance)

    async def show_transfer_members(self, interaction: discord.Interaction):
        await self.handle_member_operations(interaction, action="transfer_member_button")

    async def show_export_members(self, interaction: discord.Interaction):
        await self.handle_member_operations(interaction, action="export_members_button")

    async def show_power_rankings_for(self, interaction: discord.Interaction, alliance_id: int):
        alliances, _, _ = await self.get_admin_alliances(interaction.user.id, interaction.guild_id)
        name = next((name for aid, name in alliances if aid == alliance_id), None)
        if name is None:
            await interaction.response.send_message("You do not have access to this alliance.", ephemeral=True)
            return
        columns = {row[1] for row in self.c_users.execute("PRAGMA table_info(users)")}
        rows = []
        if "power" in columns:
            rows = self.c_users.execute(
                "SELECT fid,nickname,CAST(power AS INTEGER) AS ranking_power FROM users "
                "WHERE alliance=? AND CAST(power AS INTEGER) > 0 "
                "ORDER BY ranking_power DESC, fid", (alliance_id,)
            ).fetchall()
        entries = [
            f"**{rank}.** {discord.utils.escape_markdown(str(nickname or fid))[:90]} · **{power:,}**"
            for rank, (fid, nickname, power) in enumerate(rows, 1)
        ] or ["No power data is available for this alliance."]
        embeds = [
            discord.Embed(title=f"{name} · Power Rankings", description="\n".join(entries[i:i + 25]))
            for i in range(0, len(entries), 25)
        ]
        view = PaginationView(embeds, interaction.user.id)

        async def back(component_interaction):
            await self.show_main_menu(component_interaction, alliance_id)

        add_member_navigation(view, interaction.user.id, back)
        await view.update_page(interaction)

    async def handle_member_operations(self, interaction: discord.Interaction, alliance=None, *, action=None):
        scoped_alliance_id, alliance_name = alliance if alliance else (None, None)
        embed = discord.Embed(
            title=f"👥 {alliance_name} · Manage Members" if alliance_name else "👥 Alliance Member Operations",
            description=(
                "Please select an operation from below:\n\n"
                "**Available Operations:**\n"
                "➕ `Add Members` - Add new members (supports IDs, CSV/TSV imports)\n"
                "🔄 `Transfer Members` - Transfer members to another alliance\n"
                "➖ `Remove Members` - Remove members from alliance\n"
                "👥 `View Members` - View alliance member list\n"
                "📊 `Export Members` - Export member data to CSV/TSV\n"
                "🏠 `Main Menu` - Return to main menu"
            ),
            color=discord.Color.blue()
        )
        
        embed.set_footer(text="Select an option to continue")

        owner_id = interaction.user.id

        async def back_to_operations(component_interaction):
            if action:
                menu = self.bot.get_cog("MainMenu")
                if menu is None:
                    await safe_edit_message(component_interaction, content="Alliance Management is unavailable.")
                    return
                await menu.show_alliance_management(component_interaction)
                return
            await safe_edit_message(component_interaction, embed=embed, view=operations_view)

        class MemberOperationsView(discord.ui.View):
            def __init__(self, cog):
                super().__init__()
                self.cog = cog
                self.bot = cog.bot

            @discord.ui.button(
                label="Add Members",
                emoji="➕",
                style=discord.ButtonStyle.success,
                custom_id="add_member",
                row=0
            )
            async def add_member_button(self, button_interaction: discord.Interaction, button: discord.ui.Button):
                try:
                    is_admin = False
                    is_initial = 0
                    
                    with sqlite3.connect('db/settings.sqlite') as settings_db:
                        cursor = settings_db.cursor()
                        cursor.execute("SELECT is_initial FROM admin WHERE id = ?", (button_interaction.user.id,))
                        result = cursor.fetchone()
                        
                        if result:
                            is_admin = True
                            is_initial = result[0] if result[0] is not None else 0
                        
                    if not is_admin:
                        await button_interaction.response.send_message(
                            "❌ You don't have permission to use this command.", 
                            ephemeral=True
                        )
                        return

                    alliances, special_alliances, is_global = await self.cog.get_admin_alliances(
                        button_interaction.user.id, 
                        button_interaction.guild_id
                    )
                    
                    if scoped_alliance_id is not None:
                        alliances = [row for row in alliances if row[0] == scoped_alliance_id]
                        special_alliances = [row for row in special_alliances if row[0] == scoped_alliance_id]
                    if not alliances:
                        await button_interaction.response.send_message(
                            "❌ No alliances found for your permissions.", 
                            ephemeral=True
                        )
                        return

                    special_alliance_text = ""
                    if special_alliances:
                        special_alliance_text = "\n\n**Special Access Alliances**\n"
                        special_alliance_text += "━━━━━━━━━━━━━━━━━━━━━━\n"
                        for _, name in special_alliances:
                            special_alliance_text += f"🔸 {name}\n"
                        special_alliance_text += "━━━━━━━━━━━━━━━━━━━━━━"

                    select_embed = discord.Embed(
                        title="📋 Alliance Selection",
                        description=(
                            "Please select an alliance to add members:\n\n"
                            "**Permission Details**\n"
                            "━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"👤 **Access Level:** `{'Global Admin' if is_initial == 1 else 'Server Admin'}`\n"
                            f"🔍 **Access Type:** `{'All Alliances' if is_initial == 1 else 'Server + Special Access'}`\n"
                            f"📊 **Available Alliances:** `{len(alliances)}`\n"
                            "━━━━━━━━━━━━━━━━━━━━━━"
                            f"{special_alliance_text}"
                        ),
                        color=discord.Color.green()
                    )

                    alliances_with_counts = []
                    for alliance_id, name in alliances:
                        with sqlite3.connect('db/users.sqlite') as users_db:
                            cursor = users_db.cursor()
                            cursor.execute("SELECT COUNT(*) FROM users WHERE alliance = ?", (alliance_id,))
                            member_count = cursor.fetchone()[0]
                            alliances_with_counts.append((alliance_id, name, member_count))

                    view = AllianceSelectView(alliances_with_counts, self.cog)
                    
                    async def select_callback(interaction: discord.Interaction):
                        alliance_id = int(view.current_select.values[0])
                        await interaction.response.send_modal(AddMemberModal(alliance_id, member_page_back(view, select_embed)))

                    view.callback = select_callback
                    add_member_navigation(view, owner_id, back_to_operations)
                    await button_interaction.response.send_message(
                        embed=select_embed,
                        view=view,
                        ephemeral=True
                    )

                except Exception as e:
                    self.log_message(f"Error in add_member_button: {e}")
                    await button_interaction.response.send_message(
                        "An error occurred while processing your request.", 
                        ephemeral=True
                    )

            @discord.ui.button(
                label="Remove Members",
                emoji="➖",
                style=discord.ButtonStyle.danger,
                custom_id="remove_member",
                row=0
            )
            async def remove_member_button(self, button_interaction: discord.Interaction, button: discord.ui.Button):
                try:
                    with sqlite3.connect('db/settings.sqlite') as settings_db:
                        cursor = settings_db.cursor()
                        cursor.execute("SELECT is_initial FROM admin WHERE id = ?", (button_interaction.user.id,))
                        admin_result = cursor.fetchone()
                        
                        if not admin_result:
                            await button_interaction.response.send_message(
                                "❌ You are not authorized to use this command.", 
                                ephemeral=True
                            )
                            return
                            
                        is_initial = admin_result[0]

                    alliances, special_alliances, is_global = await self.cog.get_admin_alliances(
                        button_interaction.user.id, 
                        button_interaction.guild_id
                    )
                    
                    if scoped_alliance_id is not None:
                        alliances = [row for row in alliances if row[0] == scoped_alliance_id]
                        special_alliances = [row for row in special_alliances if row[0] == scoped_alliance_id]
                    if not alliances:
                        await button_interaction.response.send_message(
                            "❌ Your authorized alliance was not found.", 
                            ephemeral=True
                        )
                        return

                    special_alliance_text = ""
                    if special_alliances:
                        special_alliance_text = "\n\n**Special Access Alliances**\n"
                        special_alliance_text += "━━━━━━━━━━━━━━━━━━━━━━\n"
                        for _, name in special_alliances:
                            special_alliance_text += f"🔸 {name}\n"
                        special_alliance_text += "━━━━━━━━━━━━━━━━━━━━━━"

                    select_embed = discord.Embed(
                        title="🗑️ Alliance Selection - Member Deletion",
                        description=(
                            "Please select an alliance to remove members:\n\n"
                            "**Permission Details**\n"
                            "━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"👤 **Access Level:** `{'Global Admin' if is_initial == 1 else 'Server Admin'}`\n"
                            f"🔍 **Access Type:** `{'All Alliances' if is_initial == 1 else 'Server + Special Access'}`\n"
                            f"📊 **Available Alliances:** `{len(alliances)}`\n"
                            "━━━━━━━━━━━━━━━━━━━━━━"
                            f"{special_alliance_text}"
                        ),
                        color=discord.Color.red()
                    )

                    alliances_with_counts = []
                    for alliance_id, name in alliances:
                        with sqlite3.connect('db/users.sqlite') as users_db:
                            cursor = users_db.cursor()
                            cursor.execute("SELECT COUNT(*) FROM users WHERE alliance = ?", (alliance_id,))
                            member_count = cursor.fetchone()[0]
                            alliances_with_counts.append((alliance_id, name, member_count))

                    view = AllianceSelectView(alliances_with_counts, self.cog)
                    
                    async def select_callback(interaction: discord.Interaction):
                        alliance_id = int(view.current_select.values[0])
                        
                        with sqlite3.connect('db/alliance.sqlite') as alliance_db:
                            cursor = alliance_db.cursor()
                            cursor.execute("SELECT name FROM alliance_list WHERE alliance_id = ?", (alliance_id,))
                            alliance_name = cursor.fetchone()[0]
                        
                        with sqlite3.connect('db/users.sqlite') as users_db:
                            cursor = users_db.cursor()
                            cursor.execute("""
                                SELECT fid, nickname, furnace_lv 
                                FROM users 
                                WHERE alliance = ? 
                                ORDER BY furnace_lv DESC, nickname
                            """, (alliance_id,))
                            members = cursor.fetchall()
                            
                        if not members:
                            await interaction.response.send_message(
                                "❌ No members found in this alliance.", 
                                ephemeral=True
                            )
                            return

                        max_fl = max(member[2] for member in members)
                        avg_fl = sum(member[2] for member in members) / len(members)

                        member_embed = discord.Embed(
                            title=f"👥 {alliance_name} -  Member Selection",
                            description=(
                                "```ml\n"
                                "Alliance Statistics\n"
                                "══════════════════════════\n"
                                f"📊 Total Member     : {len(members)}\n"
                                f"⚔️ Highest Level    : {self.cog.level_mapping.get(max_fl, str(max_fl))}\n"
                                f"📈 Average Level    : {self.cog.level_mapping.get(int(avg_fl), str(int(avg_fl)))}\n"
                                "══════════════════════════\n"
                                "```\n"
                                "Select the member you want to delete:"
                            ),
                            color=discord.Color.red()
                        )

                        member_view = MemberSelectView(
                            members,
                            alliance_name,
                            self.cog,
                            is_remove_operation=True,
                            alliance_id=alliance_id,
                            alliances=alliances_with_counts
                        )

                        async def member_callback(member_interaction: discord.Interaction, selected_fids=None, delete_all=False):
                            # Handle multi-select or delete all
                            if delete_all or (selected_fids and len(selected_fids) == len(members)):
                                # Delete all members
                                selected_value = "all"
                                confirm_embed = discord.Embed(
                                    title="⚠️ Confirmation Required",
                                    description=f"A total of **{len(members)}** members will be deleted.\nDo you confirm?",
                                    color=discord.Color.red()
                                )
                                
                                confirm_view = discord.ui.View()
                                confirm_button = discord.ui.Button(
                                    label="✅ Confirm", 
                                    style=discord.ButtonStyle.danger, 
                                    custom_id="confirm_all"
                                )
                                cancel_button = discord.ui.Button(
                                    label="❌ Cancel", 
                                    style=discord.ButtonStyle.secondary, 
                                    custom_id="cancel_all"
                                )
                                
                                confirm_view.add_item(confirm_button)
                                confirm_view.add_item(cancel_button)

                                async def confirm_callback(confirm_interaction: discord.Interaction):
                                    if confirm_interaction.data["custom_id"] == "confirm_all":
                                        with sqlite3.connect('db/users.sqlite') as users_db:
                                            cursor = users_db.cursor()
                                            cursor.execute("SELECT fid, nickname FROM users WHERE alliance = ?", (alliance_id,))
                                            removed_members = cursor.fetchall()
                                            cursor.execute("DELETE FROM users WHERE alliance = ?", (alliance_id,))
                                            users_db.commit()
                                        
                                        try:
                                            with sqlite3.connect('db/settings.sqlite') as settings_db:
                                                cursor = settings_db.cursor()
                                                cursor.execute("""
                                                    SELECT channel_id 
                                                    FROM alliance_logs 
                                                    WHERE alliance_id = ?
                                                """, (alliance_id,))
                                                alliance_log_result = cursor.fetchone()
                                                
                                                if alliance_log_result and alliance_log_result[0]:
                                                    log_embed = discord.Embed(
                                                        title="🗑️ Mass Member Removal",
                                                        description=(
                                                            f"**Alliance:** {alliance_name}\n"
                                                            f"**Administrator:** {confirm_interaction.user.name} (`{confirm_interaction.user.id}`)\n"
                                                            f"**Date:** {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                                                            f"**Total Members Removed:** {len(removed_members)}\n\n"
                                                            "**Removed Members:**\n"
                                                            "```\n" + 
                                                            "\n".join([f"ID{idx+1}: {fid}" for idx, (fid, _) in enumerate(removed_members[:20])]) +
                                                            (f"\n... ve {len(removed_members) - 20} ID more" if len(removed_members) > 20 else "") +
                                                            "\n```"
                                                        ),
                                                        color=discord.Color.red()
                                                    )
                                                    
                                                    try:
                                                        alliance_channel_id = int(alliance_log_result[0])
                                                        alliance_log_channel = self.bot.get_channel(alliance_channel_id)
                                                        if alliance_log_channel:
                                                            await alliance_log_channel.send(embed=log_embed)
                                                    except Exception as e:
                                                        self.log_message(f"Alliance Log Sending Error: {e}")
                                        except Exception as e:
                                            self.log_message(f"Log record error: {e}")
                                        
                                        success_embed = discord.Embed(
                                            title="✅ Members Deleted",
                                            description=f"A total of **{len(removed_members)}** members have been successfully deleted.",
                                            color=discord.Color.green()
                                        )
                                        await confirm_interaction.response.edit_message(
                                            embed=success_embed, view=member_result_view(owner_id, member_page_back(view, select_embed))
                                        )
                                    else:
                                        cancel_embed = discord.Embed(
                                            title="❌ Operation Cancelled",
                                            description="Member deletion operation has been cancelled.",
                                            color=discord.Color.orange()
                                        )
                                        await confirm_interaction.response.edit_message(embed=cancel_embed, view=member_result_view(owner_id, member_page_back(member_view, member_embed)))

                                confirm_button.callback = confirm_callback
                                cancel_button.callback = confirm_callback
                                
                                await member_interaction.response.edit_message(
                                    embed=confirm_embed,
                                    view=add_member_navigation(confirm_view, owner_id, member_page_back(member_view, member_embed))
                                )
                            
                            elif selected_fids:
                                # Bulk delete selected members
                                try:
                                    with sqlite3.connect('db/users.sqlite') as users_db:
                                        cursor = users_db.cursor()
                                        placeholders = ','.join('?' * len(selected_fids))
                                        cursor.execute(f"SELECT fid, nickname FROM users WHERE fid IN ({placeholders})", selected_fids)
                                        removed_members = cursor.fetchall()

                                        cursor.execute(f"DELETE FROM users WHERE fid IN ({placeholders})", selected_fids)
                                        users_db.commit()

                                    try:
                                        with sqlite3.connect('db/settings.sqlite') as settings_db:
                                            cursor = settings_db.cursor()
                                            cursor.execute("""
                                                SELECT channel_id
                                                FROM alliance_logs
                                                WHERE alliance_id = ?
                                            """, (alliance_id,))
                                            alliance_log_result = cursor.fetchone()

                                            if alliance_log_result and alliance_log_result[0]:
                                                log_embed = discord.Embed(
                                                    title="🗑️ Bulk Member Removal",
                                                    description=(
                                                        f"**Alliance:** {alliance_name}\n"
                                                        f"**Administrator:** {member_interaction.user.name} (`{member_interaction.user.id}`)\n"
                                                        f"**Date:** {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                                                        f"**Total Members Removed:** {len(removed_members)}\n\n"
                                                        "**Removed Members:**\n"
                                                        "```\n" +
                                                        "\n".join([f"ID{idx+1}: {fid} - {nickname}" for idx, (fid, nickname) in enumerate(removed_members[:20])]) +
                                                        (f"\n... and {len(removed_members) - 20} more" if len(removed_members) > 20 else "") +
                                                        "\n```"
                                                    ),
                                                    color=discord.Color.red()
                                                )

                                                try:
                                                    alliance_channel_id = int(alliance_log_result[0])
                                                    alliance_log_channel = self.bot.get_channel(alliance_channel_id)
                                                    if alliance_log_channel:
                                                        await alliance_log_channel.send(embed=log_embed)
                                                except Exception as e:
                                                    self.log_message(f"Alliance Log Sending Error: {e}")
                                    except Exception as e:
                                        self.log_message(f"Log record error: {e}")

                                    success_embed = discord.Embed(
                                        title="✅ Members Deleted",
                                        description=f"Successfully deleted **{len(removed_members)}** member(s).",
                                        color=discord.Color.green()
                                    )
                                    try:
                                        await member_interaction.response.edit_message(embed=success_embed, view=member_result_view(owner_id, member_page_back(view, select_embed)))
                                    except:
                                        await member_interaction.edit_original_response(embed=success_embed, view=member_result_view(owner_id, member_page_back(view, select_embed)))

                                except Exception as e:
                                    self.log_message(f"Error in bulk member removal: {e}")
                                    error_embed = discord.Embed(
                                        title="❌ Error",
                                        description="An error occurred during member removal.",
                                        color=discord.Color.red()
                                    )
                                    try:
                                        await member_interaction.response.send_message(embed=error_embed, ephemeral=True)
                                    except:
                                        await member_interaction.followup.send(embed=error_embed, ephemeral=True)

                        member_view.callback = member_callback
                        await interaction.response.edit_message(
                            embed=member_embed,
                            view=add_member_navigation(member_view, owner_id, member_page_back(view, select_embed))
                        )

                    view.callback = select_callback
                    add_member_navigation(view, owner_id, back_to_operations)
                    await button_interaction.response.send_message(
                        embed=select_embed,
                        view=view,
                        ephemeral=True
                    )

                except Exception as e:
                    self.log_message(f"Error in remove_member_button: {e}")
                    await button_interaction.response.send_message(
                        "❌ An error occurred during the member deletion process.",
                        ephemeral=True
                    )

            @discord.ui.button(
                label="View Members",
                emoji="👥",
                style=discord.ButtonStyle.primary,
                custom_id="view_members",
                row=1
            )
            async def view_members_button(self, button_interaction: discord.Interaction, button: discord.ui.Button):
                try:
                    with sqlite3.connect('db/settings.sqlite') as settings_db:
                        cursor = settings_db.cursor()
                        cursor.execute("SELECT is_initial FROM admin WHERE id = ?", (button_interaction.user.id,))
                        admin_result = cursor.fetchone()
                        
                        if not admin_result:
                            await button_interaction.response.send_message(
                                "❌ You do not have permission to use this command.", 
                                ephemeral=True
                            )
                            return
                            
                        is_initial = admin_result[0]

                    alliances, special_alliances, is_global = await self.cog.get_admin_alliances(
                        button_interaction.user.id, 
                        button_interaction.guild_id
                    )
                    
                    if scoped_alliance_id is not None:
                        alliances = [row for row in alliances if row[0] == scoped_alliance_id]
                        special_alliances = [row for row in special_alliances if row[0] == scoped_alliance_id]
                    if not alliances:
                        await button_interaction.response.send_message(
                            "❌ No alliance found that you have permission for.", 
                            ephemeral=True
                        )
                        return

                    special_alliance_text = ""
                    if special_alliances:
                        special_alliance_text = "\n\n**Special Access Alliances**\n"
                        special_alliance_text += "━━━━━━━━━━━━━━━━━━━━━━\n"
                        for _, name in special_alliances:
                            special_alliance_text += f"🔸 {name}\n"
                        special_alliance_text += "━━━━━━━━━━━━━━━━━━━━━━"

                    select_embed = discord.Embed(
                        title="👥 Alliance Selection",
                        description=(
                            "Please select an alliance to view members:\n\n"
                            "**Permission Details**\n"
                            "━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"👤 **Access Level:** `{'Global Admin' if is_initial == 1 else 'Server Admin'}`\n"
                            f"🔍 **Access Type:** `{'All Alliances' if is_initial == 1 else 'Server + Special Access'}`\n"
                            f"📊 **Available Alliances:** `{len(alliances)}`\n"
                            "━━━━━━━━━━━━━━━━━━━━━━"
                            f"{special_alliance_text}"
                        ),
                        color=discord.Color.blue()
                    )

                    alliances_with_counts = []
                    for alliance_id, name in alliances:
                        with sqlite3.connect('db/users.sqlite') as users_db:
                            cursor = users_db.cursor()
                            cursor.execute("SELECT COUNT(*) FROM users WHERE alliance = ?", (alliance_id,))
                            member_count = cursor.fetchone()[0]
                            alliances_with_counts.append((alliance_id, name, member_count))

                    view = AllianceSelectView(alliances_with_counts, self.cog)
                    
                    async def select_callback(interaction: discord.Interaction):
                        alliance_id = int(view.current_select.values[0])
                        
                        with sqlite3.connect('db/alliance.sqlite') as alliance_db:
                            cursor = alliance_db.cursor()
                            cursor.execute("SELECT name FROM alliance_list WHERE alliance_id = ?", (alliance_id,))
                            alliance_name = cursor.fetchone()[0]
                        
                        with sqlite3.connect('db/users.sqlite') as users_db:
                            cursor = users_db.cursor()
                            cursor.execute("""
                                SELECT fid, nickname, furnace_lv, kid
                                FROM users 
                                WHERE alliance = ? 
                                ORDER BY furnace_lv DESC, nickname
                            """, (alliance_id,))
                            members = cursor.fetchall()
                        
                        if not members:
                            await safe_edit_message(
                                interaction, content="No members found in this alliance.",
                                view=member_result_view(owner_id, member_page_back(view, select_embed)),
                            )
                            return

                        max_fl = max(member[2] for member in members)
                        avg_fl = sum(member[2] for member in members) / len(members)

                        public_embed = discord.Embed(
                            title=f"👥 {alliance_name} - Member List",
                            description=(
                                "```ml\n"
                                "Alliance Statistics\n"
                                "══════════════════════════\n"
                                f"📊 Total Members    : {len(members)}\n"
                                f"⚔️ Highest Level    : {self.cog.level_mapping.get(max_fl, str(max_fl))}\n"
                                f"📈 Average Level    : {self.cog.level_mapping.get(int(avg_fl), str(int(avg_fl)))}\n"
                                "══════════════════════════\n"
                                "```\n"
                                "**Member List**\n"
                                "━━━━━━━━━━━━━━━━━━━━━━\n"
                            ),
                            color=discord.Color.blue()
                        )

                        members_per_page = 15
                        member_chunks = [members[i:i + members_per_page] for i in range(0, len(members), members_per_page)]
                        embeds = []

                        for page, chunk in enumerate(member_chunks):
                            embed = public_embed.copy()
                            
                            member_list = ""
                            for idx, (fid, nickname, furnace_lv, kid) in enumerate(chunk, start=page * members_per_page + 1):
                                level = self.cog.level_mapping.get(furnace_lv, str(furnace_lv))
                                member_list += f"👤 {nickname}\n└ ⚔ {level}\n└ 🆔 ID: {fid}\n└ 👑 Kingdom: {kid}\n\n"

                            embed.description += member_list
                            
                            if len(member_chunks) > 1:
                                embed.set_footer(text=f"Page {page + 1}/{len(member_chunks)}")
                            
                            embeds.append(embed)

                        pagination_view = PaginationView(embeds, owner_id)
                        add_member_navigation(pagination_view, owner_id, member_page_back(view, select_embed))
                        await pagination_view.update_page(interaction)
                        try:
                            pagination_view.message = await interaction.original_response()
                        except discord.HTTPException:
                            pass

                    view.callback = select_callback
                    add_member_navigation(view, owner_id, back_to_operations)
                    await button_interaction.response.send_message(
                        embed=select_embed,
                        view=view,
                        ephemeral=True
                    )

                except Exception as e:
                    self.log_message(f"Error in view_members_button: {e}")
                    if not button_interaction.response.is_done():
                        await button_interaction.response.send_message(
                            "❌ An error occurred while displaying the member list.",
                            ephemeral=True
                        )

            @discord.ui.button(
                label="Export Members",
                emoji="📊",
                style=discord.ButtonStyle.primary,
                custom_id="export_members",
                row=1
            )
            async def export_members_button(self, button_interaction: discord.Interaction, button: discord.ui.Button):
                try:
                    # Check admin permissions
                    with sqlite3.connect('db/settings.sqlite') as settings_db:
                        cursor = settings_db.cursor()
                        cursor.execute("SELECT is_initial FROM admin WHERE id = ?", (button_interaction.user.id,))
                        admin_result = cursor.fetchone()
                        
                        if not admin_result:
                            await button_interaction.response.send_message(
                                "❌ You do not have permission to use this command.", 
                                ephemeral=True
                            )
                            return
                            
                        is_initial = admin_result[0]

                    # Get available alliances
                    alliances, special_alliances, is_global = await self.cog.get_admin_alliances(
                        button_interaction.user.id, 
                        button_interaction.guild_id
                    )
                    
                    if scoped_alliance_id is not None:
                        alliances = [row for row in alliances if row[0] == scoped_alliance_id]
                        special_alliances = [row for row in special_alliances if row[0] == scoped_alliance_id]
                    if not alliances:
                        await button_interaction.response.send_message(
                            "❌ No alliance found with your permissions.", 
                            ephemeral=True
                        )
                        return

                    # Create special alliance text for display
                    special_alliance_text = ""
                    if special_alliances:
                        special_alliance_text = "\n\n**Special Access Alliances**\n"
                        special_alliance_text += "━━━━━━━━━━━━━━━━━━━━━━\n"
                        for _, name in special_alliances:
                            special_alliance_text += f"🔸 {name}\n"
                        special_alliance_text += "━━━━━━━━━━━━━━━━━━━━━━"

                    select_embed = discord.Embed(
                        title="📊 Alliance Selection - Export Members",
                        description=(
                            "Select the alliance to export members from:\n\n"
                            "**Permission Details**\n"
                            "━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"👤 **Access Level:** `{'Global Admin' if is_initial == 1 else 'Server Admin'}`\n"
                            f"🔍 **Access Type:** `{'All Alliances' if is_initial == 1 else 'Server + Special Access'}`\n"
                            f"📊 **Available Alliances:** `{len(alliances)}`\n"
                            "━━━━━━━━━━━━━━━━━━━━━━"
                            f"{special_alliance_text}"
                        ),
                        color=discord.Color.blue()
                    )

                    # Get member counts for alliances
                    alliances_with_counts = []
                    for alliance_id, name in alliances:
                        with sqlite3.connect('db/users.sqlite') as users_db:
                            cursor = users_db.cursor()
                            cursor.execute("SELECT COUNT(*) FROM users WHERE alliance = ?", (alliance_id,))
                            member_count = cursor.fetchone()[0]
                            alliances_with_counts.append((alliance_id, name, member_count))

                    # Create view for alliance selection with ALL option
                    view = AllianceSelectViewWithAll(alliances_with_counts, self.cog)
                    
                    async def select_callback(interaction: discord.Interaction):
                        selected_value = view.current_select.values[0]
                        
                        if selected_value == "all":
                            alliance_id = "all"
                            alliance_name = "ALL ALLIANCES"
                            
                            # Show column selection with alliance name column
                            column_embed = discord.Embed(
                                title="📊 Select Export Columns",
                                description=(
                                    f"**Export Type:** ALL ALLIANCES\n"
                                    f"**Total Alliances:** {len(alliances_with_counts)}\n\n"
                                    "Click the buttons to toggle columns on/off.\n"
                                    "All columns are selected by default.\n\n"
                                    "**Available Columns:**\n"
                                    "• **Alliance** - Alliance name\n"
                                    "• **ID** - Member ID\n"
                                    "• **Name** - Member's nickname\n"
                                    "• **TC Level** - Town Center level\n"
                                    "• **Kingdom** - Kingdom ID"
                                ),
                                color=discord.Color.blue()
                            )
                            
                            column_view = ExportColumnSelectView(alliance_id, alliance_name, self.cog, include_alliance=True)
                        else:
                            alliance_id = int(selected_value)
                            # Get alliance name
                            alliance_name = next((name for aid, name, _ in alliances_with_counts if aid == alliance_id), "Unknown")
                            
                            # Show column selection view for single alliance
                            column_embed = discord.Embed(
                                title="📊 Select Export Columns",
                                description=(
                                    f"**Alliance:** {alliance_name}\n\n"
                                    "Click the buttons to toggle columns on/off.\n"
                                    "All columns are selected by default.\n\n"
                                    "**Available Columns:**\n"
                                    "• **ID** - Member ID\n"
                                    "• **Name** - Member's nickname\n"
                                    "• **TC Level** - Town Center level\n"
                                    "• **Kingdom** - Kingdom ID"
                                ),
                                color=discord.Color.blue()
                            )
                            
                            column_view = ExportColumnSelectView(alliance_id, alliance_name, self.cog, include_alliance=False)
                        
                        column_view.back_to_picker = member_page_back(view, select_embed)
                        column_view.parent_embed = column_embed
                        add_member_navigation(column_view, owner_id, column_view.back_to_picker)
                        await interaction.response.edit_message(embed=column_embed, view=column_view)

                    view.callback = select_callback
                    add_member_navigation(view, owner_id, back_to_operations)
                    await button_interaction.response.send_message(
                        embed=select_embed,
                        view=view,
                        ephemeral=True
                    )

                except Exception as e:
                    self.cog.log_message(f"Error in export_members_button: {e}")
                    await button_interaction.response.send_message(
                        "❌ An error occurred during the export process.",
                        ephemeral=True
                    )
            
            @discord.ui.button(
                label="Back", 
                emoji="🏠", 
                style=discord.ButtonStyle.secondary,
                row=2
            )
            async def main_menu_button(self, interaction: discord.Interaction, button: discord.ui.Button):
                await self.cog.show_main_menu(interaction, scoped_alliance_id)

            @discord.ui.button(label="Transfer Members", emoji="🔄", style=discord.ButtonStyle.primary, row=0)
            async def transfer_member_button(self, button_interaction: discord.Interaction, button: discord.ui.Button):
                try:
                    with sqlite3.connect('db/settings.sqlite') as settings_db:
                        cursor = settings_db.cursor()
                        cursor.execute("SELECT is_initial FROM admin WHERE id = ?", (button_interaction.user.id,))
                        admin_result = cursor.fetchone()
                        
                        if not admin_result:
                            await button_interaction.response.send_message(
                                "❌ You do not have permission to use this command.", 
                                ephemeral=True
                            )
                            return
                            
                        is_initial = admin_result[0]

                    alliances, special_alliances, is_global = await self.cog.get_admin_alliances(
                        button_interaction.user.id, 
                        button_interaction.guild_id
                    )
                    
                    if not alliances:
                        await button_interaction.response.send_message(
                            "❌ No alliance found with your permissions.", 
                            ephemeral=True
                        )
                        return

                    special_alliance_text = ""
                    if special_alliances:
                        special_alliance_text = "\n\n**Special Access Alliances**\n"
                        special_alliance_text += "━━━━━━━━━━━━━━━━━━━━━━\n"
                        for _, name in special_alliances:
                            special_alliance_text += f"🔸 {name}\n"
                        special_alliance_text += "━━━━━━━━━━━━━━━━━━━━━━"

                    select_embed = discord.Embed(
                        title="🔄 Alliance Selection - Member Transfer",
                        description=(
                            "Select the **source** alliance from which you want to transfer members:\n\n"
                            "**Permission Details**\n"
                            "━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"👤 **Access Level:** `{'Global Admin' if is_initial == 1 else 'Server Admin'}`\n"
                            f"🔍 **Access Type:** `{'All Alliances' if is_initial == 1 else 'Server + Special Access'}`\n"
                            f"📊 **Available Alliances:** `{len(alliances)}`\n"
                            "━━━━━━━━━━━━━━━━━━━━━━"
                            f"{special_alliance_text}"
                        ),
                        color=discord.Color.blue()
                    )

                    alliances_with_counts = []
                    for alliance_id, name in alliances:
                        with sqlite3.connect('db/users.sqlite') as users_db:
                            cursor = users_db.cursor()
                            cursor.execute("SELECT COUNT(*) FROM users WHERE alliance = ?", (alliance_id,))
                            member_count = cursor.fetchone()[0]
                            alliances_with_counts.append((alliance_id, name, member_count))

                    source_alliances = [
                        row for row in alliances_with_counts
                        if scoped_alliance_id is None or row[0] == scoped_alliance_id
                    ]
                    if not source_alliances:
                        await button_interaction.response.send_message(
                            "❌ You do not have access to this alliance.", ephemeral=True
                        )
                        return
                    view = AllianceSelectView(source_alliances, self.cog)
                    
                    async def source_callback(interaction: discord.Interaction):
                        try:
                            source_alliance_id = int(view.current_select.values[0])
                            
                            with sqlite3.connect('db/alliance.sqlite') as alliance_db:
                                cursor = alliance_db.cursor()
                                cursor.execute("SELECT name FROM alliance_list WHERE alliance_id = ?", (source_alliance_id,))
                                source_alliance_name = cursor.fetchone()[0]
                            
                            with sqlite3.connect('db/users.sqlite') as users_db:
                                cursor = users_db.cursor()
                                cursor.execute("""
                                    SELECT fid, nickname, furnace_lv 
                                    FROM users 
                                    WHERE alliance = ? 
                                    ORDER BY furnace_lv DESC, nickname
                                """, (source_alliance_id,))
                                members = cursor.fetchall()

                            if not members:
                                await interaction.response.send_message(
                                    "❌ No members found in this alliance.", 
                                    ephemeral=True
                                )
                                return

                            max_fl = max(member[2] for member in members)
                            avg_fl = sum(member[2] for member in members) / len(members)

                            
                            member_embed = discord.Embed(
                                title=f"👥 {source_alliance_name} - Member Selection",
                                description=(
                                    "```ml\n"
                                    "Alliance Statistics\n"
                                    "══════════════════════════\n"
                                    f"📊 Total Members    : {len(members)}\n"
                                    f"⚔️ Highest Level    : {self.cog.level_mapping.get(max_fl, str(max_fl))}\n"
                                    f"📈 Average Level    : {self.cog.level_mapping.get(int(avg_fl), str(int(avg_fl)))}\n"
                                    "══════════════════════════\n"
                                    "```\n"
                                    "Select the member to transfer:\n\n"
                                    "**Selection Methods**\n"
                                    "1️⃣ Select member from menu below\n"
                                    "2️⃣ Click 'Select by ID' button and enter ID\n"
                                    "━━━━━━━━━━━━━━━━━━━━━━"
                                ),
                                color=discord.Color.blue()
                            )

                            member_view = MemberSelectView(
                                members,
                                source_alliance_name,
                                self.cog,
                                is_remove_operation=False,
                                alliance_id=source_alliance_id,
                                alliances=alliances_with_counts
                            )

                            async def member_callback(member_interaction: discord.Interaction, selected_fids=None):
                                if not selected_fids:
                                    await member_interaction.response.send_message("No members selected", ephemeral=True)
                                    return

                                # Get member names for confirmation
                                with sqlite3.connect('db/users.sqlite') as users_db:
                                    cursor = users_db.cursor()
                                    placeholders = ','.join('?' * len(selected_fids))
                                    cursor.execute(f"SELECT fid, nickname FROM users WHERE fid IN ({placeholders})", selected_fids)
                                    selected_members = cursor.fetchall()

                                member_list = "\n".join([f"• {nickname} (ID: {fid})" for fid, nickname in selected_members[:10]])
                                if len(selected_members) > 10:
                                    member_list += f"\n... and {len(selected_members) - 10} more"

                                target_embed = discord.Embed(
                                    title="🎯 Target Alliance Selection",
                                    description=(
                                        f"**Transferring {len(selected_fids)} member(s):**\n"
                                        f"{member_list}\n\n"
                                        f"Select the target alliance:"
                                    ),
                                    color=discord.Color.blue()
                                )

                                target_options = [
                                    discord.SelectOption(
                                        label=f"{name[:50]}",
                                        value=str(alliance_id),
                                        description=f"ID: {alliance_id} | Members: {count}",
                                        emoji="🏰"
                                    ) for alliance_id, name, count in alliances_with_counts
                                    if alliance_id != source_alliance_id
                                ]

                                target_select = discord.ui.Select(
                                    placeholder="🎯 Select target alliance...",
                                    options=target_options
                                )
                                
                                target_view = discord.ui.View()
                                target_view.add_item(target_select)

                                async def target_callback(target_interaction: discord.Interaction):
                                    target_alliance_id = int(target_select.values[0])

                                    try:
                                        with sqlite3.connect('db/alliance.sqlite') as alliance_db:
                                            cursor = alliance_db.cursor()
                                            cursor.execute("SELECT name FROM alliance_list WHERE alliance_id = ?", (target_alliance_id,))
                                            target_alliance_name = cursor.fetchone()[0]

                                        # Bulk transfer
                                        with sqlite3.connect('db/users.sqlite') as users_db:
                                            cursor = users_db.cursor()
                                            placeholders = ','.join('?' * len(selected_fids))
                                            cursor.execute(
                                                f"UPDATE users SET alliance = ? WHERE fid IN ({placeholders})",
                                                [target_alliance_id] + selected_fids
                                            )
                                            users_db.commit()

                                        success_embed = discord.Embed(
                                            title="✅ Transfer Successful",
                                            description=(
                                                f"**Members Transferred:** {len(selected_fids)}\n"
                                                f"📤 **Source:** {source_alliance_name}\n"
                                                f"📥 **Target:** {target_alliance_name}\n\n"
                                                f"**Transferred Members:**\n{member_list}"
                                            ),
                                            color=discord.Color.green()
                                        )

                                        await target_interaction.response.edit_message(
                                            embed=success_embed,
                                            view=member_result_view(owner_id, member_page_back(view, select_embed))
                                        )

                                        # Log the bulk transfer
                                        self.cog.log_message(
                                            f"Bulk transfer: {len(selected_fids)} members from {source_alliance_name} to {target_alliance_name}"
                                        )

                                    except Exception as e:
                                        print(f"Transfer error: {e}")
                                        self.cog.log_message(f"Bulk transfer error: {e}")
                                        error_embed = discord.Embed(
                                            title="❌ Error",
                                            description="An error occurred during the transfer operation.",
                                            color=discord.Color.red()
                                        )
                                        await target_interaction.response.edit_message(
                                            embed=error_embed,
                                            view=member_result_view(owner_id, member_page_back(member_view, member_embed))
                                        )

                                target_select.callback = target_callback
                                add_member_navigation(target_view, owner_id, member_page_back(member_view, member_embed))
                                try:
                                    await member_interaction.response.edit_message(
                                        embed=target_embed,
                                        view=target_view
                                    )
                                except:
                                    await member_interaction.edit_original_response(
                                        embed=target_embed,
                                        view=target_view
                                    )

                            member_view.callback = member_callback
                            await interaction.response.edit_message(
                                embed=member_embed,
                                view=add_member_navigation(member_view, owner_id, member_page_back(view, select_embed))
                            )

                        except Exception as e:
                            self.log_message(f"Source callback error: {e}")
                            await interaction.response.send_message(
                                "❌ An error occurred. Please try again.",
                                ephemeral=True
                            )

                    view.callback = source_callback
                    add_member_navigation(view, owner_id, back_to_operations)
                    await button_interaction.response.send_message(
                        embed=select_embed,
                        view=view,
                        ephemeral=True
                    )

                except Exception as e:
                    self.log_message(f"Error in transfer_member_button: {e}")
                    await button_interaction.response.send_message(
                        "❌ An error occurred during the transfer operation.",
                        ephemeral=True
                    )

        operations_view = add_member_navigation(MemberOperationsView(self), owner_id)
        if action:
            await getattr(operations_view, action).callback(interaction)
            return
        await safe_edit_message(interaction, embed=embed, view=operations_view)

    def register_queue_handlers(self, queue):
        queue.register_handler("member_add", self.handle_member_add_process)

    async def cog_load(self):
        queue = self.bot.get_cog("ProcessQueue")
        if queue is not None:
            self.register_queue_handlers(queue)

    async def add_user(self, interaction: discord.Interaction, alliance_id: int, ids: str, *, back=None):
        alliance_id = int(alliance_id)
        alliances, _, _ = await self.get_admin_alliances(interaction.user.id, interaction.guild_id)
        if not any(aid == alliance_id for aid, _ in alliances):
            await interaction.response.send_message("You do not have access to this alliance.", ephemeral=True)
            return
        fids = self.parse_member_ids(ids)
        if not fids:
            await interaction.response.send_message("Enter at least one valid player ID.", ephemeral=True)
            return
        queue = self.bot.get_cog("ProcessQueue")
        if queue is None:
            await interaction.response.send_message("The process queue is unavailable.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        process_id = queue.enqueue("member_add", MEMBER_ADD, alliance_id=alliance_id, details={
            "fids": fids, "requester_id": interaction.user.id, "guild_id": interaction.guild_id,
        })
        queue.attach_runtime_context(process_id, {"interaction": interaction})
        try:
            await interaction.edit_original_response(
                content=f"Queued **{len(fids)}** player ID(s). Job **#{process_id}**.",
                view=member_result_view(interaction.user.id, back),
            )
        except discord.HTTPException:
            self.log_message(f"Could not show the confirmation for member add #{process_id}.")

    @staticmethod
    def parse_member_ids(ids):
        header = next((line for line in ids.splitlines() if line.strip()), "")
        delimiter = "\t" if "\t" in header else ","
        rows = list(csv.reader(io.StringIO(ids.strip()), delimiter=delimiter))
        if not rows:
            return []
        fields = [part.strip().lower() for part in rows[0]]
        field = next((idx for idx, key in enumerate(fields) if key in {"fid", "id", "player id"}), None)
        if field is not None:
            candidates = [row[field].strip() for row in rows[1:] if len(row) > field]
        elif len(rows) > 1 and any(not part.strip().isdigit() for row in rows for part in row if part.strip()):
            candidates = [row[0].strip() for row in rows if row]
        else:
            candidates = re.split(r"[,\s]+", ids.strip())
        return list(dict.fromkeys(str(int(fid)) for fid in candidates
                                  if re.fullmatch(r"[0-9]{1,19}", fid) and 0 < int(fid) < 2**63))

    async def handle_member_add_process(self, process):
        queue = self.bot.get_cog("ProcessQueue")
        details = process["details"]
        alliance_id = process["alliance_id"]
        interaction = queue.get_runtime_context(process["id"]).get("interaction")

        async def progress(message):
            if interaction and not interaction.is_expired():
                try:
                    await interaction.edit_original_response(content=message)
                except discord.HTTPException:
                    pass

        alliances, _, _ = await self.get_admin_alliances(details.get("requester_id"), details.get("guild_id"))
        name = next((name for aid, name in alliances if aid == alliance_id), None)
        if name is None:
            await progress("Member addition stopped because access to this alliance is unavailable.")
            raise RuntimeError("Member addition requires access to the target alliance.")

        fids = details.get("fids") or self.parse_member_ids(details.get("ids", ""))
        if not fids:
            raise RuntimeError("The member-add job has no player IDs.")
        state = details.get("member_add_progress", {})
        done, added, existing, failed = (state.get(key, 0) for key in ("done", "added", "existing", "failed"))
        if done < len(fids) and not self.login_handler.available_apis:
            availability = await self.login_handler.check_apis_availability()
            if not availability.get("api1_available"):
                await progress("Kingshot player lookup is unavailable. Try again later.")
                raise RuntimeError("Kingshot player lookup is unavailable.")
        while done < len(fids):
            if queue.should_preempt():
                if queue.stop_requested():
                    await progress(f"Member addition stopped after **{done}/{len(fids)}** player IDs.")
                raise PreemptedException()
            fid = fids[done]
            if self.c_users.execute("SELECT 1 FROM users WHERE fid=?", (fid,)).fetchone():
                existing += 1
            else:
                result = await self.login_handler.fetch_player_data(fid)
                if queue.should_preempt():
                    if queue.stop_requested():
                        await progress(f"Member addition stopped after **{done}/{len(fids)}** player IDs.")
                    raise PreemptedException()
                if result["status"] == "rate_limited":
                    wait = max(1, result.get("wait_time") or 60)
                    while wait > 0:
                        if queue.should_preempt():
                            if queue.stop_requested():
                                await progress(f"Member addition stopped after **{done}/{len(fids)}** player IDs.")
                            raise PreemptedException()
                        step = min(wait, 2)
                        await asyncio.sleep(step)
                        wait -= step
                    continue
                data = result.get("data") or {}
                ok, locked_kid = resolve_alliance_kid(alliance_id)
                if (result["status"] != "success" or not data.get("nickname") or not ok
                        or (locked_kid is not None and kingdom_lock_reason(locked_kid, data.get("kid")))):
                    failed += 1
                    self.log_message(f"Member add #{process['id']}: player {fid} could not be added ({result['status']}).")
                else:
                    with self.conn_users:
                        self.c_users.execute(
                            "INSERT INTO users(fid,nickname,furnace_lv,kid,stove_lv_content,alliance) "
                            "VALUES (?,?,?,?,?,?) ON CONFLICT(fid) DO NOTHING",
                            (fid, data["nickname"], data.get("stove_lv") or 0, data.get("kid"),
                             data.get("stove_lv_content"), alliance_id),
                        )
                    inserted = self.c_users.rowcount == 1
                    added += int(inserted)
                    existing += int(not inserted)
            done += 1
            details["member_add_progress"] = dict(done=done, added=added, existing=existing, failed=failed)
            queue.update_details(process["id"], details)
            if done % 5 == 0 and done < len(fids):
                await progress(f"Processed **{done}/{len(fids)}** player IDs for **{name}**.")

        summary = f"Member addition for **{name}** · Added **{added}** · Already exists **{existing}** · Failed **{failed}**."
        await progress(summary)
        self.log_message(f"Member add #{process['id']}: {summary}")
        with sqlite3.connect("db/settings.sqlite") as db:
            row = db.execute("SELECT channel_id FROM alliance_logs WHERE alliance_id=?", (alliance_id,)).fetchone()
        channel = self.bot.get_channel(row[0]) if row and row[0] else None
        if channel is not None:
            try:
                await channel.send(summary, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                self.log_message(f"Could not post member add #{process['id']} to the alliance log.")

    async def is_admin(self, user_id):
        try:
            with sqlite3.connect('db/settings.sqlite') as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT id FROM admin WHERE id = ?", (user_id,))
                result = cursor.fetchone()
                is_admin = result is not None
                return is_admin
        except Exception as e:
            self.log_message(f"Error in admin check: {str(e)}")
            self.log_message(f"Error details: {str(e.__class__.__name__)}")
            return False

    def cog_unload(self):
        self.conn_users.close()
        self.conn_alliance.close()

    async def get_admin_alliances(self, user_id: int, guild_id: int):
        try:
            with sqlite3.connect('db/settings.sqlite') as settings_db:
                cursor = settings_db.cursor()
                cursor.execute("SELECT is_initial FROM admin WHERE id = ?", (user_id,))
                admin_result = cursor.fetchone()
                
                if not admin_result:
                    self.log_message(f"User {user_id} is not an admin")
                    return [], [], False
                    
                is_initial = admin_result[0]
                
            if is_initial == 1:
                
                with sqlite3.connect('db/alliance.sqlite') as alliance_db:
                    cursor = alliance_db.cursor()
                    cursor.execute("SELECT alliance_id, name FROM alliance_list ORDER BY name")
                    alliances = cursor.fetchall()
                    return alliances, [], True
            
            server_alliances = []
            special_alliances = []
            
            with sqlite3.connect('db/alliance.sqlite') as alliance_db:
                cursor = alliance_db.cursor()
                cursor.execute("""
                    SELECT DISTINCT alliance_id, name 
                    FROM alliance_list 
                    WHERE discord_server_id = ?
                    ORDER BY name
                """, (guild_id,))
                server_alliances = cursor.fetchall()
            
            with sqlite3.connect('db/settings.sqlite') as settings_db:
                cursor = settings_db.cursor()
                cursor.execute("""
                    SELECT alliances_id 
                    FROM adminserver 
                    WHERE admin = ?
                """, (user_id,))
                special_alliance_ids = cursor.fetchall()
                
            if special_alliance_ids:
                with sqlite3.connect('db/alliance.sqlite') as alliance_db:
                    cursor = alliance_db.cursor()
                    placeholders = ','.join('?' * len(special_alliance_ids))
                    cursor.execute(f"""
                        SELECT DISTINCT alliance_id, name
                        FROM alliance_list
                        WHERE alliance_id IN ({placeholders})
                        ORDER BY name
                    """, [aid[0] for aid in special_alliance_ids])
                    special_alliances = cursor.fetchall()
            
            all_alliances = list({(aid, name) for aid, name in (server_alliances + special_alliances)})
            
            if not all_alliances and not special_alliances:
                return [], [], False
            
            return all_alliances, special_alliances, False
                
        except Exception as e:
            return [], [], False

    async def handle_button_interaction(self, interaction: discord.Interaction):
        custom_id = interaction.data["custom_id"]
        
        if custom_id == "main_menu":
            await self.show_main_menu(interaction)
    
    async def process_member_export(self, interaction: discord.Interaction, alliance_id, alliance_name: str, selected_columns: list, export_format: str, *, back=None):
        """Process the member export with selected columns and format"""
        result_view = member_result_view(interaction.user.id, back)
        try:
            # Update the message to show processing
            processing_embed = discord.Embed(
                title="⏳ Processing Export",
                description="Generating your export file...",
                color=discord.Color.blue()
            )
            await interaction.response.edit_message(embed=processing_embed, view=None)
            
            # Build the SQL query based on selected columns
            db_columns = [col[0] for col in selected_columns]
            headers = [col[1] for col in selected_columns]
            
            # Check if exporting all alliances
            if alliance_id == "all":
                # Need to join with alliance table to get alliance names
                with sqlite3.connect('db/users.sqlite') as users_db:
                    # Attach the alliance database to get alliance names
                    cursor = users_db.cursor()
                    cursor.execute("ATTACH DATABASE 'db/alliance.sqlite' AS alliance_db")
                    
                    # Build query columns
                    query_columns = []
                    for db_col, _ in selected_columns:
                        if db_col == 'alliance_name':
                            query_columns.append('a.name AS alliance_name')
                        else:
                            query_columns.append(f'u.{db_col}')
                    
                    # Query with join
                    query = f"""
                        SELECT {', '.join(query_columns)}
                        FROM users u
                        JOIN alliance_db.alliance_list a ON u.alliance = a.alliance_id
                        ORDER BY a.name, u.furnace_lv DESC, u.nickname
                    """
                    cursor.execute(query)
                    members = cursor.fetchall()
                    cursor.execute("DETACH DATABASE alliance_db")
            else:
                # Single alliance export
                with sqlite3.connect('db/users.sqlite') as users_db:
                    cursor = users_db.cursor()
                    # Filter out alliance_name if it's in the columns (not applicable for single alliance)
                    filtered_columns = [col for col in selected_columns if col[0] != 'alliance_name']
                    db_columns = [col[0] for col in filtered_columns]
                    headers = [col[1] for col in filtered_columns]
                    
                    query = f"SELECT {', '.join(db_columns)} FROM users WHERE alliance = ? ORDER BY furnace_lv DESC, nickname"
                    cursor.execute(query, (alliance_id,))
                    members = cursor.fetchall()
            
            if not members:
                error_embed = discord.Embed(
                    title="❌ No Members Found",
                    description="No members found in this alliance to export.",
                    color=discord.Color.red()
                )
                await interaction.edit_original_response(embed=error_embed, view=result_view)
                return
            
            # Create the export file in memory
            output = io.StringIO()
            delimiter = '\t' if export_format == 'tsv' else ','
            writer = csv.writer(output, delimiter=delimiter)
            
            # Write headers
            writer.writerow(headers)
            
            # Process and write member data
            for member in members:
                row = []
                # Use the appropriate columns list based on whether it's a single or all export
                columns_to_use = selected_columns if alliance_id == "all" else filtered_columns
                for i, (db_col, header) in enumerate(columns_to_use):
                    value = member[i]
                    
                    # Special formatting for TC Level
                    if db_col == 'furnace_lv' and value is not None:
                        value = self.level_mapping.get(value, str(value))
                    
                    # Handle None values
                    if value is None:
                        value = ''
                    
                    row.append(value)
                
                writer.writerow(row)
            
            # Get the CSV/TSV content
            output.seek(0)
            file_content = output.getvalue()
            
            # Create filename with timestamp
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            filename = f"{alliance_name.replace(' ', '_')}_members_{timestamp}.{export_format}"
            
            # Create Discord file
            file = discord.File(io.BytesIO(file_content.encode('utf-8')), filename=filename)
            
            # Create summary embed
            summary_embed = discord.Embed(
                title="📊 Export Ready",
                description=(
                    f"**Alliance:** {alliance_name}\n"
                    f"**Total Members:** {len(members)}\n"
                    f"**Format:** {export_format.upper()}\n"
                    f"**Columns Included:** {', '.join(headers)}\n\n"
                    "Attempting to send the file via DM..."
                ),
                color=discord.Color.green()
            )
            
            # Try to DM the user
            try:
                dm_embed = discord.Embed(
                    title="📊 Alliance Member Export",
                    description=(
                        f"**Alliance:** {alliance_name}\n"
                        f"**Export Date:** {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                        f"**Total Members:** {len(members)}\n"
                        f"**Format:** {export_format.upper()}\n"
                        f"**Columns:** {', '.join(headers)}\n"
                    ),
                    color=discord.Color.blue()
                )
                
                # Add statistics
                if 'furnace_lv' in db_columns:
                    fc_index = db_columns.index('furnace_lv')
                    fc_levels = [m[fc_index] for m in members if m[fc_index] is not None]
                    if fc_levels:
                        max_fc = max(fc_levels)
                        avg_fc = sum(fc_levels) / len(fc_levels)
                        dm_embed.add_field(
                            name="📈 Statistics",
                            value=(
                                f"**Highest TC:** {self.level_mapping.get(max_fc, str(max_fc))}\n"
                                f"**Average TC:** {self.level_mapping.get(int(avg_fc), str(int(avg_fc)))}"
                            ),
                            inline=False
                        )
                
                # Send DM with file
                await interaction.user.send(embed=dm_embed, file=file)
                
                # Update summary embed with success
                summary_embed.description += "\n\n✅ **File successfully sent via DM!**"
                summary_embed.color = discord.Color.green()
                
                # Log the export
                self.log_message(
                    f"Export completed - User: {interaction.user.name} ({interaction.user.id}), "
                    f"Alliance: {alliance_name} ({alliance_id}), Members: {len(members)}, "
                    f"Format: {export_format}, Columns: {', '.join(headers)}"
                )
                
            except discord.Forbidden:
                # DM failed, provide alternative
                summary_embed.description += (
                    "\n\n❌ **Could not send DM** (DMs may be disabled)\n"
                    "The file will be posted here instead."
                )
                summary_embed.color = discord.Color.orange()
                
                # Since DM failed, edit the original message with the file
                fallback_file = discord.File(io.BytesIO(file_content.encode("utf-8")), filename=filename)
                await interaction.edit_original_response(embed=summary_embed, attachments=[fallback_file], view=result_view)
                return
            
            await interaction.edit_original_response(embed=summary_embed, view=result_view)
            
        except Exception as e:
            self.log_message(f"Error in process_member_export: {e}")
            error_embed = discord.Embed(
                title="❌ Export Failed",
                description=f"An error occurred during the export process: {str(e)}",
                color=discord.Color.red()
            )
            if interaction.response.is_done():
                await interaction.edit_original_response(embed=error_embed, view=result_view)
            else:
                await interaction.response.send_message(embed=error_embed, view=result_view, ephemeral=True)

    async def show_main_menu(self, interaction: discord.Interaction, alliance_id=None):
        menu = self.bot.get_cog("MainMenu")
        if menu is None:
            await interaction.response.send_message("Main menu is unavailable.", ephemeral=True)
        elif alliance_id is not None:
            await menu.show_alliance_hub(interaction, alliance_id)
        else:
            await menu.show_main_menu(interaction)


class AddMemberModal(discord.ui.Modal):
    def __init__(self, alliance_id, back=None):
        super().__init__(title="Add Member")
        self.alliance_id = alliance_id
        self.back = back
        self.add_item(discord.ui.TextInput(
            label="Enter IDs or paste CSV/TSV data",
            placeholder="12345,67890, or newline-separated IDs, or paste your CSV/TSV export",
            style=discord.TextStyle.paragraph
        ))

    async def on_submit(self, interaction: discord.Interaction):
        try:
            ids = self.children[0].value
            await interaction.client.get_cog("AllianceMemberOperations").add_user(
                interaction, 
                self.alliance_id,
                ids, back=self.back
            )
        except Exception as e:
            print(f"ERROR: Modal submit error - {str(e)}")
            await interaction.response.send_message(
                "An error occurred. Please try again.", 
                ephemeral=True
            )

class AllianceSelectView(discord.ui.View):
    def __init__(self, alliances_with_counts, cog=None, page=0, context="transfer", extra_options=None):
        super().__init__(timeout=7200)
        self.alliances = alliances_with_counts
        self.cog = cog
        self.page = page
        self.extra_options = list(extra_options or ())
        self.page_size = 25 - len(self.extra_options)
        if self.page_size < 1:
            raise ValueError("At least one alliance option must fit on each page.")
        self.max_page = max(0, (len(alliances_with_counts) - 1) // self.page_size)
        self.current_select = None
        self.callback = None
        self.member_dict = {}
        self.selected_alliance_id = None
        self.context = context  # "transfer", "furnace_history", or "nickname_history"
        self.update_select_menu()

    def update_select_menu(self):
        for item in self.children[:]:
            if isinstance(item, discord.ui.Select):
                self.remove_item(item)

        start_idx = self.page * self.page_size
        end_idx = min(start_idx + self.page_size, len(self.alliances))
        current_alliances = self.alliances[start_idx:end_idx]

        options = list(self.extra_options)
        for alliance_data in current_alliances:
            # Handle both 3-tuple and 4-tuple formats
            if len(alliance_data) == 4:
                alliance_id, name, count, is_assigned = alliance_data
                label = f"{name[:45]} {'✓ Assigned' if is_assigned else ''}"[:50]
                description = f"ID: {alliance_id} | Members: {count}{' | Already Assigned' if is_assigned else ''}"[:100]
            else:
                alliance_id, name, count = alliance_data
                label = f"{name[:50]}"
                description = f"ID: {alliance_id} | Members: {count}"

            options.append(
                discord.SelectOption(
                    label=label,
                    value=str(alliance_id),
                    description=description,
                    emoji="✅" if len(alliance_data) == 4 and alliance_data[3] else "🏰"
                )
            )

        select = discord.ui.Select(
            placeholder=f"🏰 Select an alliance... (Page {self.page + 1}/{self.max_page + 1})",
            options=options
        )
        
        async def select_callback(interaction: discord.Interaction):
            if self.callback:
                await self.callback(interaction)
        
        select.callback = self.current_select.callback if self.current_select is not None else select_callback
        self.add_item(select)
        self.current_select = select

        if hasattr(self, 'prev_button'):
            self.prev_button.disabled = self.page == 0
        if hasattr(self, 'next_button'):
            self.next_button.disabled = self.page == self.max_page

    @discord.ui.button(label="◀️", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = max(0, self.page - 1)
        self.update_select_menu()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="▶️", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = min(self.max_page, self.page + 1)
        self.update_select_menu()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Select by ID", emoji="🔍", style=discord.ButtonStyle.secondary)
    async def fid_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            if self.current_select and self.current_select.values:
                self.selected_alliance_id = self.current_select.values[0]
            
            modal = IDSearchModal(
                selected_alliance_id=self.selected_alliance_id,
                alliances=self.alliances,
                callback=self.callback,
                context=self.context,
                cog=self.cog,
                back=member_page_back(self, interaction.message.embeds[0] if interaction.message.embeds else None),
            )
            await interaction.response.send_modal(modal)
        except Exception as e:
            print(f"ID button error: {e}")
            await interaction.response.send_message(
                "❌ An error has occurred. Please try again.",
                ephemeral=True
            )

class IDSearchModal(discord.ui.Modal):
    def __init__(self, selected_alliance_id=None, alliances=None, callback=None, context="transfer", cog=None, back=None):
        super().__init__(title="Select Alliance by ID" if context == "giftcode" else "Search Members with ID")
        self.selected_alliance_id = selected_alliance_id
        self.alliances = alliances
        self.callback = callback
        self.context = context
        self.cog = cog
        self.back = back
        
        self.add_item(discord.ui.TextInput(
            label="Alliance ID" if context == "giftcode" else "Member ID",
            placeholder="Example: 12345",
            min_length=1,
            max_length=20,
            required=True
        ))

    async def on_submit(self, interaction: discord.Interaction):
        try:
            fid = self.children[0].value.strip()
            
            # Validate ID input
            if not fid:
                await interaction.response.send_message(
                    "❌ Please enter a valid ID.",
                    ephemeral=True
                )
                return
            
            if self.context == "giftcode":
                alliance = next((aid for aid, *_ in self.alliances if str(aid) == fid), None)
                if alliance is None or self.callback is None:
                    await interaction.response.send_message("Choose an available alliance ID.", ephemeral=True)
                    return
                await self.callback(interaction, alliance_id=alliance)
                return

            # Check if we're in a history context
            if self.context in ["furnace_history", "nickname_history"]:
                # Get the Changes cog
                changes_cog = self.cog.bot.get_cog("Changes") if self.cog else interaction.client.get_cog("Changes")
                if changes_cog:
                    await interaction.response.defer()
                    if self.context == "furnace_history":
                        await changes_cog.show_furnace_history(interaction, int(fid))
                    else:
                        await changes_cog.show_nickname_history(interaction, int(fid))
                else:
                    await interaction.response.send_message(
                        "❌ History feature is not available.",
                        ephemeral=True
                    )
                return

            # Get member information
            with sqlite3.connect('db/users.sqlite') as users_db:
                cursor = users_db.cursor()
                cursor.execute("""
                    SELECT fid, nickname, furnace_lv, alliance
                    FROM users
                    WHERE fid = ?
                """, (fid,))
                user_result = cursor.fetchone()

                if not user_result:
                    await interaction.response.send_message(
                        "❌ No member with this ID was found.",
                        ephemeral=True
                    )
                    return

                fid, nickname, furnace_lv, current_alliance_id = user_result

                with sqlite3.connect('db/alliance.sqlite') as alliance_db:
                    cursor = alliance_db.cursor()
                    cursor.execute("SELECT name FROM alliance_list WHERE alliance_id = ?", (current_alliance_id,))
                    current_alliance_name = cursor.fetchone()[0]

                # Handle remove context
                if self.context == "remove":
                    embed = discord.Embed(
                        title="✅ Member Found - Delete Process",
                        description=(
                            f"**Member Information:**\n"
                            f"👤 **Name:** {nickname}\n"
                            f"🆔 **ID:** {fid}\n"
                            f"⚔️ **Level:** {self.cog.level_mapping.get(furnace_lv, str(furnace_lv))}\n"
                            f"🏰 **Current Alliance:** {current_alliance_name}\n\n"
                            "⚠️ **Are you sure you want to delete this member?**"
                        ),
                        color=discord.Color.red()
                    )

                    view = discord.ui.View()
                    confirm_button = discord.ui.Button(
                        label="✅ Confirm Delete",
                        style=discord.ButtonStyle.danger
                    )
                    cancel_button = discord.ui.Button(
                        label="❌ Cancel",
                        style=discord.ButtonStyle.secondary
                    )

                    async def confirm_callback(confirm_interaction: discord.Interaction):
                        try:
                            with sqlite3.connect('db/users.sqlite') as users_db:
                                cursor = users_db.cursor()
                                cursor.execute("DELETE FROM users WHERE fid = ?", (fid,))
                                users_db.commit()

                            success_embed = discord.Embed(
                                title="✅ Member Deleted",
                                description=(
                                    f"👤 **Member:** {nickname}\n"
                                    f"🆔 **ID:** {fid}\n"
                                    f"🏰 **Alliance:** {current_alliance_name}"
                                ),
                                color=discord.Color.green()
                            )

                            await confirm_interaction.response.edit_message(
                                embed=success_embed,
                                view=member_result_view(interaction.user.id, self.back)
                            )

                            # Log the deletion
                            self.cog.log_message(f"Member deleted via ID search: {nickname} (ID: {fid}) from {current_alliance_name}")

                        except Exception as e:
                            print(f"Delete error: {e}")
                            error_embed = discord.Embed(
                                title="❌ Error",
                                description="An error occurred during the delete operation.",
                                color=discord.Color.red()
                            )
                            await confirm_interaction.response.edit_message(
                                embed=error_embed,
                                view=member_result_view(interaction.user.id, self.back)
                            )

                    async def cancel_callback(cancel_interaction: discord.Interaction):
                        cancel_embed = discord.Embed(
                            title="❌ Deletion Cancelled",
                            description="Member was not deleted.",
                            color=discord.Color.orange()
                        )
                        await cancel_interaction.response.edit_message(
                            embed=cancel_embed,
                            view=member_result_view(interaction.user.id, self.back)
                        )

                    add_member_navigation(view, interaction.user.id, self.back)
                    confirm_button.callback = confirm_callback
                    cancel_button.callback = cancel_callback
                    view.add_item(confirm_button)
                    view.add_item(cancel_button)

                    await interaction.response.send_message(
                        embed=embed,
                        view=view,
                        ephemeral=True
                    )
                    return

                # Transfer logic
                embed = discord.Embed(
                    title="✅ Member Found - Transfer Process",
                    description=(
                        f"**Member Information:**\n"
                        f"👤 **Name:** {nickname}\n"
                        f"🆔 **ID:** {fid}\n"
                        f"⚔️ **Level:** {self.cog.level_mapping.get(furnace_lv, str(furnace_lv))}\n"
                        f"🏰 **Current Alliance:** {current_alliance_name}\n\n"
                        "**Transfer Process**\n"
                        "Please select the alliance you want to transfer the member to:"
                    ),
                    color=discord.Color.blue()
                )

                select = discord.ui.Select(
                    placeholder="🎯 Choose the target alliance...",
                    options=[
                        discord.SelectOption(
                            label=f"{name[:50]}",
                            value=str(alliance_id),
                            description=f"ID: {alliance_id}",
                            emoji="🏰"
                        ) for alliance_id, name, _ in self.alliances
                        if alliance_id != current_alliance_id
                    ]
                )

                view = discord.ui.View()
                view.add_item(select)

                async def select_callback(select_interaction: discord.Interaction):
                    target_alliance_id = int(select.values[0])

                    try:
                        with sqlite3.connect('db/alliance.sqlite') as alliance_db:
                            cursor = alliance_db.cursor()
                            cursor.execute("SELECT name FROM alliance_list WHERE alliance_id = ?", (target_alliance_id,))
                            target_alliance_name = cursor.fetchone()[0]


                        with sqlite3.connect('db/users.sqlite') as users_db:
                            cursor = users_db.cursor()
                            cursor.execute(
                                "UPDATE users SET alliance = ? WHERE fid = ?",
                                (target_alliance_id, fid)
                            )
                            users_db.commit()


                        success_embed = discord.Embed(
                            title="✅ Transfer Successful",
                            description=(
                                f"👤 **Member:** {nickname}\n"
                                f"🆔 **ID:** {fid}\n"
                                f"📤 **Source:** {current_alliance_name}\n"
                                f"📥 **Target:** {target_alliance_name}"
                            ),
                            color=discord.Color.green()
                        )

                        await select_interaction.response.edit_message(
                            embed=success_embed,
                            view=member_result_view(interaction.user.id, self.back)
                        )

                    except Exception as e:
                        print(f"Transfer error: {e}")
                        error_embed = discord.Embed(
                            title="❌ Error",
                            description="An error occurred during the transfer operation.",
                            color=discord.Color.red()
                        )
                        await select_interaction.response.edit_message(
                            embed=error_embed,
                            view=member_result_view(interaction.user.id, self.back)
                        )

                add_member_navigation(view, interaction.user.id, self.back)
                select.callback = select_callback
                await interaction.response.send_message(
                    embed=embed,
                    view=view,
                    ephemeral=True
                )

        except Exception as e:
            print(f"Error details: {str(e.__class__.__name__)}")
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "❌ An error has occurred. Please try again.",
                    ephemeral=True
                )

class AllianceSelectViewWithAll(discord.ui.View):
    def __init__(self, alliances_with_counts, cog):
        super().__init__(timeout=300)
        self.alliances = alliances_with_counts
        self.cog = cog
        self.current_select = None
        self.callback = None
        
        # Calculate total members across all alliances
        total_members = sum(count for _, _, count in alliances_with_counts)
        
        # Create select menu with ALL option
        options = [
            discord.SelectOption(
                label="ALL ALLIANCES",
                value="all",
                description=f"Export all {total_members} members from {len(alliances_with_counts)} alliances",
                emoji="🌍"
            )
        ]
        
        # Add individual alliance options
        for alliance_id, name, count in alliances_with_counts[:24]:  # Discord limit is 25 options
            options.append(
                discord.SelectOption(
                    label=f"{name[:50]}",
                    value=str(alliance_id),
                    description=f"ID: {alliance_id} | Members: {count}",
                    emoji="🏰"
                )
            )
        
        select = discord.ui.Select(
            placeholder="🏰 Select an alliance or ALL...",
            options=options
        )
        
        async def select_callback(interaction: discord.Interaction):
            self.current_select = select
            if self.callback:
                await self.callback(interaction)
        
        select.callback = select_callback
        self.add_item(select)
        self.current_select = select

class ExportColumnSelectView(discord.ui.View):
    def __init__(self, alliance_id, alliance_name, cog, include_alliance=False):
        super().__init__(timeout=300)
        self.alliance_id = alliance_id
        self.alliance_name = alliance_name
        self.cog = cog
        self.include_alliance = include_alliance
        
        # Track selected columns (all selected by default)
        self.selected_columns = {
            'id': True,
            'name': True,
            'fc_level': True,
            'state': True
        }
        
        # Add alliance column if needed
        if include_alliance:
            self.selected_columns['alliance'] = True
            alliance_btn = discord.ui.Button(
                label="✅ Alliance", 
                style=discord.ButtonStyle.primary, 
                custom_id="toggle_alliance", 
                row=0
            )
            alliance_btn.callback = self.toggle_alliance_button
            self.add_item(alliance_btn)
        
        # Add other column buttons
        id_btn = discord.ui.Button(label="✅ ID", style=discord.ButtonStyle.primary, custom_id="toggle_id", row=0)
        id_btn.callback = self.toggle_id_button
        self.add_item(id_btn)
        
        name_btn = discord.ui.Button(label="✅ Name", style=discord.ButtonStyle.primary, custom_id="toggle_name", row=0)
        name_btn.callback = self.toggle_name_button
        self.add_item(name_btn)
        
        fc_btn = discord.ui.Button(label="✅ TC Level", style=discord.ButtonStyle.primary, custom_id="toggle_fc", row=0 if not include_alliance else 1)
        fc_btn.callback = self.toggle_fc_button
        self.add_item(fc_btn)
        
        state_btn = discord.ui.Button(label="✅ Kingdom", style=discord.ButtonStyle.primary, custom_id="toggle_state", row=0 if not include_alliance else 1)
        state_btn.callback = self.toggle_state_button
        self.add_item(state_btn)
        
        next_btn = discord.ui.Button(label="Next ➡️", style=discord.ButtonStyle.success, custom_id="next_step", row=1 if not include_alliance else 2)
        next_btn.callback = self.next_button
        self.add_item(next_btn)
        
        cancel_btn = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.danger, custom_id="cancel", row=1 if not include_alliance else 2)
        cancel_btn.callback = self.cancel_button
        self.add_item(cancel_btn)
        
        self.update_buttons()
    
    def update_buttons(self):
        # Update button styles based on selection state
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                if item.custom_id == 'toggle_alliance' and self.include_alliance:
                    item.style = discord.ButtonStyle.primary if self.selected_columns.get('alliance', False) else discord.ButtonStyle.secondary
                    item.label = "✅ Alliance" if self.selected_columns.get('alliance', False) else "❌ Alliance"
                elif item.custom_id == 'toggle_id':
                    item.style = discord.ButtonStyle.primary if self.selected_columns['id'] else discord.ButtonStyle.secondary
                    item.label = "✅ ID" if self.selected_columns['id'] else "❌ ID"
                elif item.custom_id == 'toggle_name':
                    item.style = discord.ButtonStyle.primary if self.selected_columns['name'] else discord.ButtonStyle.secondary
                    item.label = "✅ Name" if self.selected_columns['name'] else "❌ Name"
                elif item.custom_id == 'toggle_fc':
                    item.style = discord.ButtonStyle.primary if self.selected_columns['fc_level'] else discord.ButtonStyle.secondary
                    item.label = "✅ TC Level" if self.selected_columns['fc_level'] else "❌ TC Level"
                elif item.custom_id == 'toggle_state':
                    item.style = discord.ButtonStyle.primary if self.selected_columns['state'] else discord.ButtonStyle.secondary
                    item.label = "✅ Kingdom" if self.selected_columns['state'] else "❌ Kingdom"

    async def toggle_alliance_button(self, interaction: discord.Interaction):
        if self.include_alliance:
            self.selected_columns['alliance'] = not self.selected_columns.get('alliance', True)
            self.update_buttons()
            
            if not any(self.selected_columns.values()):
                self.selected_columns['alliance'] = True
                self.update_buttons()
                await interaction.response.edit_message(
                    content="⚠️ At least one column must be selected!",
                    view=self
                )
            else:
                await interaction.response.edit_message(view=self)
    
    async def toggle_id_button(self, interaction: discord.Interaction):
        self.selected_columns['id'] = not self.selected_columns['id']
        self.update_buttons()
        
        if not any(self.selected_columns.values()):
            self.selected_columns['id'] = True
            self.update_buttons()
            await interaction.response.edit_message(
                content="⚠️ At least one column must be selected!",
                view=self
            )
        else:
            await interaction.response.edit_message(view=self)
    
    async def toggle_name_button(self, interaction: discord.Interaction):
        self.selected_columns['name'] = not self.selected_columns['name']
        self.update_buttons()
        
        if not any(self.selected_columns.values()):
            self.selected_columns['name'] = True
            self.update_buttons()
            await interaction.response.edit_message(
                content="⚠️ At least one column must be selected!",
                view=self
            )
        else:
            await interaction.response.edit_message(view=self)
    
    async def toggle_fc_button(self, interaction: discord.Interaction):
        self.selected_columns['fc_level'] = not self.selected_columns['fc_level']
        self.update_buttons()
        
        if not any(self.selected_columns.values()):
            self.selected_columns['fc_level'] = True
            self.update_buttons()
            await interaction.response.edit_message(
                content="⚠️ At least one column must be selected!",
                view=self
            )
        else:
            await interaction.response.edit_message(view=self)
    
    async def toggle_state_button(self, interaction: discord.Interaction):
        self.selected_columns['state'] = not self.selected_columns['state']
        self.update_buttons()
        
        if not any(self.selected_columns.values()):
            self.selected_columns['state'] = True
            self.update_buttons()
            await interaction.response.edit_message(
                content="⚠️ At least one column must be selected!",
                view=self
            )
        else:
            await interaction.response.edit_message(view=self)
    
    async def next_button(self, interaction: discord.Interaction):
        # Build selected columns list
        columns = []
        if self.include_alliance and self.selected_columns.get('alliance', False):
            columns.append(('alliance_name', 'Alliance'))
        if self.selected_columns['id']:
            columns.append(('fid', 'ID'))
        if self.selected_columns['name']:
            columns.append(('nickname', 'Name'))
        if self.selected_columns['fc_level']:
            columns.append(('furnace_lv', 'TC Level'))
        if self.selected_columns['state']:
            columns.append(('kid', 'Kingdom'))
        
        # Show format selection
        format_embed = discord.Embed(
            title="📄 Select Export Format",
            description=(
                f"**Alliance:** {self.alliance_name}\n"
                f"**Selected Columns:** {', '.join([col[1] for col in columns])}\n\n"
                "Please select the export format:"
            ),
            color=discord.Color.blue()
        )
        
        back = member_page_back(self, getattr(self, "parent_embed", None) or interaction.message.embeds[0])
        format_view = ExportFormatSelectView(self.alliance_id, self.alliance_name, columns, self.cog, back)
        add_member_navigation(format_view, interaction.user.id, back)
        await interaction.response.edit_message(embed=format_embed, view=format_view, content=None)
    
    async def cancel_button(self, interaction: discord.Interaction):
        await interaction.response.edit_message(
            content="❌ Export cancelled.",
            embed=None,
            view=member_result_view(interaction.user.id, getattr(self, "back_to_picker", None))
        )

class ExportFormatSelectView(discord.ui.View):
    def __init__(self, alliance_id, alliance_name, selected_columns, cog, back):
        super().__init__(timeout=300)
        self.alliance_id = alliance_id
        self.alliance_name = alliance_name
        self.selected_columns = selected_columns
        self.cog = cog
        self.back = back
    
    @discord.ui.button(label="CSV (Comma-separated)", emoji="📊", style=discord.ButtonStyle.primary, custom_id="csv")
    async def csv_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.process_member_export(
            interaction,
            self.alliance_id,
            self.alliance_name,
            self.selected_columns,
            'csv', back=self.back
        )
    
    @discord.ui.button(label="TSV (Tab-separated)", emoji="📋", style=discord.ButtonStyle.primary, custom_id="tsv")
    async def tsv_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.process_member_export(
            interaction,
            self.alliance_id,
            self.alliance_name,
            self.selected_columns,
            'tsv', back=self.back
        )
    
    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger, custom_id="cancel")
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            content="❌ Export cancelled.",
            embed=None,
            view=member_result_view(interaction.user.id, self.back)
        )

class MemberSelectView(discord.ui.View):
    def __init__(self, members, source_alliance_name, cog, page=0, is_remove_operation=False, alliance_id=None, alliances=None):
        super().__init__(timeout=7200)
        self.members = members
        self.source_alliance_name = source_alliance_name
        self.cog = cog
        self.page = page
        self.max_page = (len(members) - 1) // 25
        self.current_select = None
        self.callback = None
        self.member_dict = {str(fid): nickname for fid, nickname, _ in members}
        self.selected_alliance_id = alliance_id
        self.alliances = alliances
        self.is_remove_operation = is_remove_operation
        self.context = "remove" if is_remove_operation else "transfer"
        self.pending_selections = set()  # Track selected FIDs across pages

        # Remove "Delete All" button if not in remove operation mode
        if not is_remove_operation:
            self.remove_item(self._delete_all_button)

        self.update_select_menu()
        self.update_action_buttons()

    def update_select_menu(self):
        for item in self.children[:]:
            if isinstance(item, discord.ui.Select):
                self.remove_item(item)

        start_idx = self.page * 25
        end_idx = min(start_idx + 25, len(self.members))
        current_members = self.members[start_idx:end_idx]

        options = []

        # Build member options
        for fid, nickname, furnace_lv in current_members:
            # Mark as default if already selected
            is_selected = int(fid) in self.pending_selections
            options.append(discord.SelectOption(
                label=f"{nickname[:50]}",
                value=str(fid),
                description=f"ID: {fid} | TC: {self.cog.level_mapping.get(furnace_lv, str(furnace_lv))}",
                emoji="✅" if is_selected else "👤",
                default=is_selected
            ))

        # Determine placeholder based on context (remove vs transfer)
        if self.is_remove_operation:
            placeholder_text = f"👥 Select members to remove (Page {self.page + 1}/{self.max_page + 1})"
        else:
            placeholder_text = f"👥 Select members to transfer (Page {self.page + 1}/{self.max_page + 1})"

        # Multi-select dropdown
        max_vals = min(len(options), 25)
        select = discord.ui.Select(
            placeholder=placeholder_text,
            options=options,
            max_values=max_vals,
            min_values=0
        )

        async def select_callback(interaction: discord.Interaction):
            try:
                self.current_select = select

                # Get FIDs on current page
                current_page_fids = {int(fid) for fid, _, _ in current_members}

                # Remove old selections from this page
                self.pending_selections -= current_page_fids

                # Add new selections
                for val in select.values:
                    self.pending_selections.add(int(val))

                # Update UI
                self.update_select_menu()
                self.update_action_buttons()
                await self.update_main_embed(interaction)

            except Exception as e:
                print(f"Select callback error: {e}")
                error_embed = discord.Embed(
                    title="❌ Error",
                    description="An error occurred while selecting members. Please try again.",
                    color=discord.Color.red()
                )
                try:
                    await interaction.response.edit_message(embed=error_embed, view=self)
                except:
                    await interaction.followup.send(embed=error_embed, ephemeral=True)

        select.callback = select_callback
        self.add_item(select)
        self.current_select = select

        # Update navigation button states
        if hasattr(self, '_prev_button'):
            self._prev_button.disabled = self.page == 0
        if hasattr(self, '_next_button'):
            self._next_button.disabled = self.page == self.max_page

    async def update_main_embed(self, interaction: discord.Interaction):
        """Update the main embed with current selection count"""
        max_fl = max(member[2] for member in self.members)
        avg_fl = sum(member[2] for member in self.members) / len(self.members)

        selection_text = ""
        if self.pending_selections:
            selection_text = f"\n\n**📌 Selected: {len(self.pending_selections)} member(s)**"

        embed = discord.Embed(
            title=f"👥 {self.source_alliance_name} - Member Selection",
            description=(
                "```ml\n"
                "Alliance Statistics\n"
                "══════════════════════════\n"
                f"📊 Total Members    : {len(self.members)}\n"
                f"⚔️ Highest Level    : {self.cog.level_mapping.get(max_fl, str(max_fl))}\n"
                f"📈 Average Level    : {self.cog.level_mapping.get(int(avg_fl), str(int(avg_fl)))}\n"
                "══════════════════════════\n"
                "```"
                f"{selection_text}\n"
                f"Select members using the dropdown below:"
            ),
            color=discord.Color.red() if self.is_remove_operation else discord.Color.blue()
        )

        # For dropdown interactions, we need to defer first, then edit
        if not interaction.response.is_done():
            await interaction.response.defer()

        await interaction.edit_original_response(embed=embed, view=self)

    def update_action_buttons(self):
        """Update the state of action buttons based on selections"""
        has_selections = len(self.pending_selections) > 0

        if hasattr(self, '_process_button'):
            self._process_button.disabled = not has_selections
        if hasattr(self, '_clear_button'):
            self._clear_button.disabled = not has_selections

    @discord.ui.button(label="◀️", style=discord.ButtonStyle.secondary, row=1)
    async def _prev_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = max(0, self.page - 1)
        self.update_select_menu()
        await self.update_main_embed(interaction)

    @discord.ui.button(label="▶️", style=discord.ButtonStyle.secondary, row=1)
    async def _next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = min(self.max_page, self.page + 1)
        self.update_select_menu()
        await self.update_main_embed(interaction)

    @discord.ui.button(label="Select by ID", emoji="🔍", style=discord.ButtonStyle.secondary, row=1)
    async def fid_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            
            if self.current_select and self.current_select.values:
                self.selected_alliance_id = self.current_select.values[0]
            
            modal = IDSearchModal(
                selected_alliance_id=self.selected_alliance_id,
                alliances=self.alliances,
                callback=self.callback,
                context=self.context,
                cog=self.cog,
                back=member_page_back(self, interaction.message.embeds[0] if interaction.message.embeds else None),
            )
            await interaction.response.send_modal(modal)
        except Exception as e:
            print(f"ID button error: {e}")
            await interaction.response.send_message(
                "❌ An error has occurred. Please try again.",
                ephemeral=True
            )

    @discord.ui.button(label="Process Selected", emoji="✅", style=discord.ButtonStyle.success, row=2, disabled=True)
    async def _process_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Process selected members (delete or transfer)"""
        if not self.pending_selections:
            await interaction.response.send_message("No members selected", ephemeral=True)
            return

        if self.callback:
            await self.callback(interaction, list(self.pending_selections))

    @discord.ui.button(label="Clear Selection", emoji="🗑️", style=discord.ButtonStyle.secondary, row=2, disabled=True)
    async def _clear_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Clear all selected members"""
        self.pending_selections.clear()
        self.update_select_menu()
        self.update_action_buttons()
        await self.update_main_embed(interaction)

    @discord.ui.button(label="Delete All", emoji="⚠️", style=discord.ButtonStyle.danger, row=2)
    async def _delete_all_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Delete all members in the alliance (only shown for remove operations)"""
        if not self.is_remove_operation:
            return

        parent_embed = interaction.message.embeds[0] if interaction.message.embeds else None
        back = member_page_back(self, parent_embed)
        confirm = DeleteAllConfirmView(self, back)
        add_member_navigation(confirm, interaction.user.id, back)
        await interaction.response.edit_message(
            content=f"⚠️ This will delete ALL {len(self.members)} members from **{self.source_alliance_name}**. Are you sure?",
            embed=None, view=confirm,
        )

class DeleteAllConfirmView(discord.ui.View):
    def __init__(self, parent_view, back):
        super().__init__(timeout=60)
        self.parent_view = parent_view
        self.back = back

    @discord.ui.button(label="✅ Confirm Delete All", style=discord.ButtonStyle.danger)
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Call the parent's delete all callback
        if self.parent_view.callback:
            all_fids = [fid for fid, _, _ in self.parent_view.members]
            await self.parent_view.callback(interaction, all_fids, delete_all=True)

    @discord.ui.button(label="❌ Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.back(interaction)

async def setup(bot):
    await bot.add_cog(AllianceMemberOperations(bot))