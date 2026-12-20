from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Callable

import discord

from .characters import load_character, load_character_prompt, save_isla
from .config import config, load_settings, save_settings

if TYPE_CHECKING:
    from .discord_app import AiraBot

log = logging.getLogger("aira.discord")


class ApiKeyModal(discord.ui.Modal, title="Gemini API Key"):
    keys = discord.ui.TextInput(
        label="API key(s), คั่นด้วย comma",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=4000,
        placeholder="AIza...",
    )

    async def on_submit(self, interaction: discord.Interaction):
        values = [part.strip() for part in str(self.keys.value).split(",") if part.strip()]
        if not values:
            await interaction.response.send_message("กรุณาใส่ API Key อย่างน้อยหนึ่งค่า", ephemeral=True)
            return
        settings = load_settings()
        settings["geminiApiKeys"] = ",".join(values)
        save_settings(settings)
        config.gemini_keys = values
        config.gemini1_keys = values
        config.embedding_keys = values
        await interaction.response.send_message("บันทึก Gemini API Key แล้ว", ephemeral=True)


class ModelModal(discord.ui.Modal, title="Gemini Model Settings"):
    gemini1 = discord.ui.TextInput(label="Gemini Live model", max_length=100)
    embedding = discord.ui.TextInput(label="Embedding model", max_length=100)

    def __init__(self):
        super().__init__()
        settings = load_settings()
        self.gemini1.default = config.gemini1_model
        self.embedding.default = settings.get("embeddingModel", config.embedding_model)

    async def on_submit(self, interaction: discord.Interaction):
        settings = load_settings()
        settings.update({
            "gemini1Model": str(self.gemini1.value).strip(),
            "embeddingModel": str(self.embedding.value).strip(),
        })
        save_settings(settings)
        config.gemini1_model = settings["gemini1Model"]
        config.embedding_model = settings["embeddingModel"]
        await interaction.response.send_message("บันทึก Model แล้ว มีผลกับคำขอถัดไป", ephemeral=True)


class CharacterModal(discord.ui.Modal, title="แก้ไขตัวละคร Isla"):
    name = discord.ui.TextInput(label="ชื่อที่แสดง", max_length=80)
    prompt = discord.ui.TextInput(
        label="บุคลิก / System Prompt",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=4000,
    )

    def __init__(self):
        super().__init__()
        character = load_character()
        self.name.default = character.name
        self.prompt.default = load_character_prompt(character)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            prompt_text = str(self.prompt.value).strip() or load_character_prompt(load_character())
            save_isla(str(self.name.value).strip(), prompt_text)
        except (ValueError, OSError) as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.send_message("บันทึกตัวละคร Isla แล้ว มีผลกับข้อความถัดไป", ephemeral=True)


class PanelView(discord.ui.View):
    def __init__(self, bot: "AiraBot", on_set_channel: Callable[[str | None], None] | None = None):
        super().__init__(timeout=None)
        self.bot_ref = bot
        self._on_set_channel = on_set_channel

    async def _ensure_owner(self, interaction: discord.Interaction) -> bool:
        if self.bot_ref.is_owner(interaction.user.id):
            return True
        await interaction.response.send_message("แผงควบคุมนี้ใช้ได้เฉพาะเจ้าของบอท", ephemeral=True)
        return False

    @discord.ui.button(label="ตั้งค่า Gemini API", style=discord.ButtonStyle.primary, custom_id="aira:api")
    async def api_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._ensure_owner(interaction):
            return
        await interaction.response.send_modal(ApiKeyModal())

    @discord.ui.button(label="ตั้งค่า Model", style=discord.ButtonStyle.secondary, custom_id="aira:models")
    async def models_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._ensure_owner(interaction):
            return
        await interaction.response.send_modal(ModelModal())

    @discord.ui.button(label="แก้ไขตัวละคร Isla", style=discord.ButtonStyle.secondary, custom_id="aira:character")
    async def character_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._ensure_owner(interaction):
            return
        await interaction.response.send_modal(CharacterModal())

    @discord.ui.button(label="รีเฟรช", style=discord.ButtonStyle.success, custom_id="aira:refresh")
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._ensure_owner(interaction):
            return
        await interaction.response.edit_message(content=self.bot_ref.panel_content(), view=self)

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text],
        placeholder="เลือกห้องที่ให้ Aira ตอบ",
        min_values=1,
        max_values=1,
        custom_id="aira:channel",
    )
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        if not await self._ensure_owner(interaction):
            return

        # A component interaction has a strict 3-second acknowledgement deadline.
        # Defer before permission checks and disk I/O, then edit the original panel.
        await interaction.response.defer()
        try:
            selected = select.values[0]
            guild = interaction.guild
            bot_member = guild.me if guild else None
            # ChannelSelect returns AppCommandChannel, not a full GuildChannel.
            # Resolve it from cache or fetch it before checking the bot's own perms.
            channel = selected.resolve()
            if channel is None:
                channel = await selected.fetch()
            permissions = channel.permissions_for(bot_member) if bot_member else None
            if not permissions or not permissions.view_channel or not permissions.send_messages:
                await interaction.followup.send("บอทไม่มีสิทธิ์ดูหรือส่งข้อความในห้องนี้", ephemeral=True)
                return
            if self._on_set_channel is not None:
                self._on_set_channel(str(selected.id))
            else:
                from . import discord_app
                discord_app.set_response_channel_id(str(selected.id))
            await interaction.edit_original_response(content=self.bot_ref.panel_content(), view=self)
        except (discord.HTTPException, OSError, ValueError):
            log.exception("Failed to save selected response channel")
            await interaction.followup.send("บันทึกห้องไม่สำเร็จ กรุณาลองใหม่อีกครั้ง", ephemeral=True)
