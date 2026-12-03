from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Callable

import discord

from .characters import save_character
from .config import ROOT, config, load_settings, save_settings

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
        config.gemini2_keys = values
        config.embedding_keys = values
        await interaction.response.send_message("บันทึก Gemini API Key แล้ว", ephemeral=True)


class ModelModal(discord.ui.Modal, title="Gemini Model Settings"):
    gemini1 = discord.ui.TextInput(label="Gemini 1 Live model", max_length=100)
    gemini2 = discord.ui.TextInput(label="Gemini 2 Live model", max_length=100)
    decision = discord.ui.TextInput(label="Assistant routing model", max_length=100)
    embedding = discord.ui.TextInput(label="Embedding model", max_length=100)

    def __init__(self):
        super().__init__()
        settings = load_settings()
        self.gemini1.default = config.gemini1_model
        self.gemini2.default = config.gemini2_model
        self.decision.default = config.decision_model
        self.embedding.default = settings.get("embeddingModel", config.embedding_model)

    async def on_submit(self, interaction: discord.Interaction):
        settings = load_settings()
        settings.update({
            "gemini1Model": str(self.gemini1.value).strip(),
            "gemini2Model": str(self.gemini2.value).strip(),
            "decisionModel": str(self.decision.value).strip(),
            "embeddingModel": str(self.embedding.value).strip(),
        })
        save_settings(settings)
        config.gemini1_model = settings["gemini1Model"]
        config.gemini2_model = settings["gemini2Model"]
        config.decision_model = settings["decisionModel"]
        config.embedding_model = settings["embeddingModel"]
        await interaction.response.send_message("บันทึก Model แล้ว มีผลกับคำขอถัดไป", ephemeral=True)


class CharacterModal(discord.ui.Modal, title="Character Editor"):
    character_id = discord.ui.TextInput(label="Character ID (a-z, 0-9, _ or -)", max_length=32)
    name = discord.ui.TextInput(label="ชื่อที่แสดง", max_length=80)
    aliases = discord.ui.TextInput(label="ชื่อเรียกอื่น คั่นด้วย comma", required=False, max_length=500)
    prompt = discord.ui.TextInput(
        label="บุคลิก / System Prompt (เว้นว่างเพื่อคงค่าเดิม)",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=4000,
    )
    enabled = discord.ui.TextInput(label="เปิดใช้งาน? true หรือ false", required=False, max_length=5, default="true")

    async def on_submit(self, interaction: discord.Interaction):
        try:
            active = str(self.enabled.value or "true").strip().lower()
            if active not in {"true", "false"}:
                raise ValueError("ค่าเปิดใช้งานต้องเป็น true หรือ false")
            character_id = str(self.character_id.value).strip().lower()
            prompt_text = str(self.prompt.value).strip()
            if not prompt_text:
                definition_path = ROOT / "characters" / f"{character_id}.json"
                definition = json.loads(definition_path.read_text("utf-8"))
                prompt_path = (ROOT / "characters" / str(definition["promptFile"])).resolve()
                prompt_text = prompt_path.read_text("utf-8")
            save_character(
                character_id,
                str(self.name.value).strip(),
                [x.strip() for x in str(self.aliases.value).split(",") if x.strip()],
                prompt_text,
                active == "true",
            )
        except (ValueError, OSError) as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.send_message("บันทึกตัวละครแล้ว มีผลกับข้อความถัดไป", ephemeral=True)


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

    @discord.ui.button(label="เพิ่ม / แก้ตัวละคร", style=discord.ButtonStyle.secondary, custom_id="aira:character")
    async def character_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._ensure_owner(interaction):
            return
        await interaction.response.send_modal(CharacterModal())

    @discord.ui.button(label="รีเฟรช", style=discord.ButtonStyle.success, custom_id="aira:refresh")
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._ensure_owner(interaction):
            return
        await interaction.response.edit_message(embed=self.bot_ref.panel_embed(), view=self)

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
            await interaction.edit_original_response(embed=self.bot_ref.panel_embed(), view=self)
        except (discord.HTTPException, OSError, ValueError):
            log.exception("Failed to save selected response channel")
            await interaction.followup.send("บันทึกห้องไม่สำเร็จ กรุณาลองใหม่อีกครั้ง", ephemeral=True)
