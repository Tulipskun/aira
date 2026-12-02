from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import time
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from . import gemini
from .characters import character_session_key, load_characters, save_character
from .config import ROOT, config, load_settings, save_settings
from .media import prepare_attachments
from .liveness import Liveness
from .idle import idle_target_minutes, quiet_hours
from .pipeline import (
    _save_incoming_message, decide_handoff, decide_task_owner, process_character_reply,
    room_history, select_characters, shutdown_pipeline, work_summary,
)
from .scheduler import MessageScheduler
from .store import group_session_key, store, utc_now
from .token_budget import assistant_token_budget, decision_token_budget, live_token_budget

log = logging.getLogger("aira.discord")
# A paced exchange may wait for the window to refill, but not forever.
MAX_CHAIN_WAIT_SECONDS = 120.0
IDLE_POLL_SECONDS = 20.0


CHARACTER_WEBHOOK_PREFIX = "Aira Character ("


def _is_character_webhook(message: discord.Message) -> bool:
    """True when the message came from one of this bot's own character webhooks."""
    author = getattr(message, "author", None)
    name = str(getattr(author, "name", "") or "")
    return bool(getattr(message, "webhook_id", None)) and name.startswith(CHARACTER_WEBHOOK_PREFIX)


def _quiet_minutes(timestamp: str) -> float | None:
    """Minutes since the stored message timestamp, or None when unreadable."""
    try:
        moment = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ZoneInfo("UTC"))
    return (datetime.now(ZoneInfo("UTC")) - moment).total_seconds() / 60
DISCORD_CONFIG = ROOT / ".aira" / "discord-config.json"
CHARACTER_WEBHOOKS: dict[tuple[int, str], discord.Webhook] = {}
CHARACTER_WEBHOOK_AVATARS: set[tuple[int, str]] = set()
# A person sees where their message stands: waiting its turn, then being worked on.
QUEUE_WAITING = "⏳"
QUEUE_WORKING = "✅"
# One colour for everything the bot posts, so a reply, a work log and a notice read
# as the same product. It says nothing about mood.
EMBED_COLOR = 0x7C6EE6
# A chain of handoffs stops here; who answers next is the model's call, not a rule.
MAX_HANDOFF_HOPS = 4
# The team keeps working on an open task while each step changes something. Two steps
# without progress end the batch and leave the task waiting for a person.
AUTONOMY_STALL_LIMIT = 2


def make_embed(description: str, title: str | None = None,
               color: int = EMBED_COLOR) -> discord.Embed:
    """The one shape every message from Aira takes, in the speaker's own colour."""
    embed = discord.Embed(title=title, description=description, color=color)
    embed.timestamp = discord.utils.utcnow()
    return embed


def _load_discord_config() -> dict:
    try:
        value = json.loads(DISCORD_CONFIG.read_text("utf-8"))
        return {"responseChannelId": value.get("responseChannelId") if isinstance(value.get("responseChannelId"), str) else None}
    except (OSError, ValueError):
        return {"responseChannelId": config.response_channel_id or None}


def _save_discord_config(value: dict) -> None:
    DISCORD_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    temp = DISCORD_CONFIG.with_suffix(".tmp")
    temp.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temp.replace(DISCORD_CONFIG)


def get_response_channel_id() -> str | None:
    return _load_discord_config().get("responseChannelId")


def set_response_channel_id(channel_id: str | None) -> None:
    _save_discord_config({"responseChannelId": channel_id})


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:max(0, limit - 1)] + "…"


class ApiKeyModal(discord.ui.Modal, title="Gemini API Key"):
    keys = discord.ui.TextInput(label="API key(s), คั่นด้วย comma", style=discord.TextStyle.paragraph,
                                required=True, max_length=4000, placeholder="AIza...")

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


def batch_incoming(messages: list[dict], media_summary: str, channel) -> dict:
    """What one batch says, as the pipeline reads it.

    Bot-ness travels with the batch: the lines the room's own tooling posts look like
    text, and answering them turns the bot into its own conversation partner.
    """
    speakers = []
    for message in messages:
        speaker = {"user_id": message["user_id"], "user": message["user"]}
        if speaker not in speakers:
            speakers.append(speaker)
    # One speaker needs no name prefix: the prompt already names the sender, and
    # repeating it makes the model read "Yuuta: Yuuta: ..." in its own transcript.
    def line(item: dict) -> str:
        body = item["text"] or "(ไม่มีข้อความแนบมา)"
        return body if len(speakers) == 1 else f"{item['user']}: {body}"

    last = messages[-1]
    return {
        "user_id": last["user_id"], "user": last["user"], "text": "\n".join(
            line(item) for item in messages),
        "timestamp": messages[0]["timestamp"], "file_name": messages[0].get("file_name"),
        "session_key": messages[0]["session_key"], "speakers": speakers,
        "media_summary": media_summary,
        "discord_message_id": str(last["message_id"]),
        "reply_to_message_id": last.get("reply_to_message_id"),
        "assistant_called": bool(last.get("assistant_called")),
        "is_bot": bool(last.get("is_bot")),
        "channel": channel,
    }


# A task in one of these states is still the team's to move.
AUTONOMY_STATES = {"pending", "planning", "assigned", "running", "reviewing"}
# Blocked work is not dead: the reason it stopped may no longer hold, so it gets a few more
# attempts, spaced out, and then stays with a person for good.
TASK_RETRY_LIMIT = 3
TASK_RETRY_COOLDOWN_MINUTES = 10.0


def _task_ready(task: dict, now: datetime | None = None) -> bool:
    """A task the team may work on now: live, or blocked but worth another try."""
    status = str(task.get("status") or "")
    if status not in AUTONOMY_STATES:
        if status != "blocked":
            return False
        if int(task.get("attempts") or 0) >= TASK_RETRY_LIMIT:
            return False
        last = str(task.get("last_attempt_at") or "")
        if last:
            try:
                moment = datetime.fromisoformat(last.replace("Z", "+00:00"))
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=timezone.utc)
                waited = ((now or datetime.now(timezone.utc)) - moment).total_seconds() / 60
                if waited < TASK_RETRY_COOLDOWN_MINUTES:
                    return False
            except ValueError:
                log.warning("Unreadable attempt time on task %s: %s", task.get("id"), last)
    depends = str(task.get("depends_on") or "").strip()
    if not depends:
        return True
    parent = store.get_task(depends)
    return bool(parent) and parent.get("status") in {"completed"}


class CharacterTurn:
    """One message per turn, sent in the assistant's own name and edited as it works.

    The first tool call opens the message with the work log, every later call edits the
    same message, and the answer replaces the log at the end. A turn therefore costs one
    message in the room instead of a log plus a reply under a different name.
    """

    LIMIT = 12
    THINKING = "💭 กำลังคิด…"

    def __init__(self, channel, character, webhook_factory, fallback_text: str = "กำลังทำงาน"):
        self.channel = channel
        self.character = character
        self.webhook_factory = webhook_factory
        self.lines: list[str] = []
        self.message = None
        self.webhook = None
        self._lock = asyncio.Lock()
        self.fallback_text = fallback_text

    async def start(self) -> None:
        """Show that the turn has begun, so a slow answer is not a silent room."""
        async with self._lock:
            if self.message is not None:
                return
            await self._write(make_embed(self.THINKING, color=self.character.color))

    async def note(self, character, call: str) -> None:
        if character.id != self.character.id:
            return
        async with self._lock:
            self.lines.append(f"**{character.name}** ใช้ `{call}`")
            embed = make_embed("\n".join(self.lines[-self.LIMIT:]), title="🔧 กำลังทำงาน",
                               color=self.character.color)
            await self._write(embed)

    async def finish(self, text: str, mood: str = "", color: int | None = None,
                     image: str = "", files: list[str] | None = None) -> discord.WebhookMessage:
        embed = make_embed(text, color=color if color is not None else self.character.color)
        if mood:
            embed.set_footer(text=f"อารมณ์: {mood[:60]}")
        attachments: list[discord.File] = []
        if image:
            path = config.images_dir / self.character.id / Path(image).name
            if path.is_file():
                attachments.append(discord.File(path, filename=path.name))
                embed.set_image(url=f"attachment://{path.name}")
        for item in files or []:
            path = ROOT / item
            if path.is_file():
                attachments.append(discord.File(path, filename=path.name))
        return await self._write(embed, attachments)

    async def discard(self) -> None:
        """Nothing to say after all: take the placeholder back out of the room."""
        if self.message is None:
            return
        try:
            if self.webhook is not None:
                await self.webhook.delete_message(int(self.message.id))
        except discord.HTTPException:
            log.debug("Could not remove the thinking message", exc_info=True)
        finally:
            self.message = None

    async def _write(self, embed: discord.Embed,
                     files: list[discord.File] | None = None) -> discord.WebhookMessage:
        if self.webhook is None:
            self.webhook = await self.webhook_factory(self.channel, self.character)
        if self.message is None:
            send_kwargs = {"username": self.character.name, "wait": True, "embed": embed}
            if isinstance(self.channel, discord.Thread):
                send_kwargs["thread"] = self.channel
            if files:
                send_kwargs["files"] = files
            self.message = await self.webhook.send(**send_kwargs)
            if self.message is None:
                raise RuntimeError(f"Discord did not return the sent message for {self.character.id}")
            return self.message
        edit_kwargs = {"embed": embed}
        if files:
            edit_kwargs["attachments"] = list(files)
        self.message = await self.webhook.edit_message(int(self.message.id), **edit_kwargs)
        return self.message


class ModelModal(discord.ui.Modal, title="Gemini Model Settings"):
    gemini1 = discord.ui.TextInput(label="Gemini 1 Live model", max_length=100)
    gemini2 = discord.ui.TextInput(label="Gemini 2 Live model", max_length=100)
    decision = discord.ui.TextInput(label="Speaker decision model", max_length=100)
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
        settings.update({"gemini1Model": str(self.gemini1.value).strip(),
                         "gemini2Model": str(self.gemini2.value).strip(),
                         "decisionModel": str(self.decision.value).strip(),
                         "embeddingModel": str(self.embedding.value).strip()})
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
    prompt = discord.ui.TextInput(label="บุคลิก / System Prompt (เว้นว่างเพื่อคงค่าเดิม)",
                                  style=discord.TextStyle.paragraph, required=False, max_length=4000)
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
            save_character(character_id, str(self.name.value).strip(),
                           [x.strip() for x in str(self.aliases.value).split(",") if x.strip()],
                           prompt_text, active == "true")
        except (ValueError, OSError) as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.send_message("บันทึกตัวละครแล้ว มีผลกับข้อความถัดไป", ephemeral=True)


class PanelView(discord.ui.View):
    def __init__(self, bot: "AiraBot"):
        super().__init__(timeout=None)
        self.bot_ref = bot

    @discord.ui.button(label="ตั้งค่า Gemini API", style=discord.ButtonStyle.primary, custom_id="aira:api")
    async def api_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.bot_ref.is_owner(interaction.user.id):
            await interaction.response.send_message("แผงควบคุมนี้ใช้ได้เฉพาะเจ้าของบอท", ephemeral=True)
            return
        await interaction.response.send_modal(ApiKeyModal())

    @discord.ui.button(label="ตั้งค่า Model", style=discord.ButtonStyle.secondary, custom_id="aira:models")
    async def models_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.bot_ref.is_owner(interaction.user.id):
            await interaction.response.send_message("แผงควบคุมนี้ใช้ได้เฉพาะเจ้าของบอท", ephemeral=True)
            return
        await interaction.response.send_modal(ModelModal())

    @discord.ui.button(label="เพิ่ม / แก้ตัวละคร", style=discord.ButtonStyle.secondary, custom_id="aira:character")
    async def character_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.bot_ref.is_owner(interaction.user.id):
            await interaction.response.send_message("แผงควบคุมนี้ใช้ได้เฉพาะเจ้าของบอท", ephemeral=True)
            return
        await interaction.response.send_modal(CharacterModal())

    @discord.ui.button(label="รีเฟรช", style=discord.ButtonStyle.success, custom_id="aira:refresh")
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.bot_ref.is_owner(interaction.user.id):
            await interaction.response.send_message("แผงควบคุมนี้ใช้ได้เฉพาะเจ้าของบอท", ephemeral=True)
            return
        await interaction.response.edit_message(embed=self.bot_ref.panel_embed(), view=self)

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.text],
                       placeholder="เลือกห้องที่ให้ Aira ตอบ", min_values=1, max_values=1,
                       custom_id="aira:channel")
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        if not self.bot_ref.is_owner(interaction.user.id):
            await interaction.response.send_message("แผงควบคุมนี้ใช้ได้เฉพาะเจ้าของบอท", ephemeral=True)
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
            set_response_channel_id(str(selected.id))
            await interaction.edit_original_response(embed=self.bot_ref.panel_embed(), view=self)
        except (discord.HTTPException, OSError, ValueError):
            log.exception("Failed to save selected response channel")
            await interaction.followup.send("บันทึกห้องไม่สำเร็จ กรุณาลองใหม่อีกครั้ง", ephemeral=True)


class AiraBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents, help_command=None)
        self.owner_id = int(config.owner_id) if config.owner_id.isdigit() else None
        self.scheduler = MessageScheduler(self._flush, debounce_ms=320, max_wait_ms=1500)
        self.tree.add_command(app_commands.Command(name="aira", description="เปิดแผงควบคุมผู้ดูแล Aira", callback=self.open_admin_panel))
        self.tree.add_command(app_commands.Command(name="task", description="ดูงานที่ทีมกำลังทำและสถานะล่าสุด", callback=self.show_tasks))
        self.in_flight = 0
        self.idle_task: asyncio.Task | None = None
        self.last_turn_at = time.time()
        self._idle_next_at = 0.0
        # One batch is answered at a time, in the order people sent their messages.
        self.batch_lock = asyncio.Lock()
        self.queue_tasks: set[asyncio.Task] = set()
        self.started_at = time.time()
        self.health_server = None
        self._closed = False
        # AiraBot uses commands.Bot (single gateway connection), not AutoShardedBot.
        self.liveness = Liveness(
            lambda: {0: self.is_ready()},
            get_response_channel_id,
        )

    def is_owner(self, user_id: int) -> bool:
        return self.owner_id is not None and user_id == self.owner_id

    async def show_tasks(self, interaction: discord.Interaction):
        """Anyone in the room can see what the team is working on."""
        session_key = group_session_key(str(interaction.channel_id))
        tasks = store.open_tasks(session_key)
        if not tasks:
            await interaction.response.send_message(
                embed=make_embed("ยังไม่มีงานค้างในห้องนี้"), ephemeral=False)
            return
        lines = [f"`{item['id']}` **{item['title']}** — {item['status']}"
                 + (f" · {item['owner_character']}" if item.get("owner_character") else "")
                 + (f" · priority {item['priority']}" if item.get("priority") else "")
                 for item in tasks]
        await interaction.response.send_message(
            embed=make_embed("\n".join(lines), title="งานของทีม"), ephemeral=False)

    async def open_admin_panel(self, interaction: discord.Interaction):
        if not self.is_owner(interaction.user.id):
            await interaction.response.send_message("คำสั่งนี้ใช้ได้เฉพาะเจ้าของบอท", ephemeral=True)
            return
        await interaction.response.send_message(embed=self.panel_embed(), view=PanelView(self), ephemeral=True)

    def panel_embed(self) -> discord.Embed:
        channel_id = get_response_channel_id()
        descriptions = [
            "ตั้งค่าบอทจากแผงควบคุมนี้ได้โดยตรง",
            "",
            f"**ช่องตอบกลับ:** {f'<#{channel_id}>' if channel_id else 'ยังไม่ได้เลือก'}",
            f"**Gemini API:** {'ตั้งค่าแล้ว' if config.gemini_keys else 'ยังไม่ได้ตั้งค่า'}",
            f"**Gemini 1:** {config.gemini1_model}",
            f"**Gemini 2:** {config.gemini2_model}",
            f"**Decision:** {config.decision_model}",
            "",
            "**ทีมผู้ช่วย:** " + ", ".join(f"{x.name} ({x.role})" for x in load_characters()),
            "",
            "เลือกช่องตอบกลับ ตั้งค่า Gemini API/Model หรือจัดการตัวละครจากปุ่มด้านล่าง",
        ]
        embed = discord.Embed(title="Aira • Control Panel", description="\n".join(descriptions), color=0x7C6EE6)
        embed.set_footer(text="การตั้งค่าสำคัญอนุญาตเฉพาะเจ้าของแอป Discord")
        return embed

    async def setup_hook(self):
        from .memory import (
            migrate_character_memory_sessions, migrate_legacy_chroma, migrate_memory_sessions,
            reset_persistent_memory_once,
        )
        reset = reset_persistent_memory_once()
        if reset.get("reset"):
            log.warning("Performed approved one-time fresh-memory reset: %s", reset)
        legacy = migrate_legacy_chroma()
        if legacy.get("migrated"):
            log.info("Imported legacy Chroma memories into SQLite: %s", legacy)
        migration = await migrate_memory_sessions()
        if migration["backfilled"]:
            log.info("SQLite memory sessions backfilled: %s", migration)
        character_memory = migrate_character_memory_sessions()
        if any(character_memory.values()):
            log.info("Legacy room memories assigned to Isla: %s", character_memory)
        self.add_view(PanelView(self))
        log.info("Registered owner-only /aira admin panel command")

    async def on_ready(self):
        log.info("Logged in as %s", self.user)
        log.info("Response channel: %s", get_response_channel_id() or "not set")
        if self.health_server is None:
            self.health_server = await self.start_health_server()
        self.liveness.start()
        channel_id = get_response_channel_id()
        if config.idle_chat and channel_id and self.idle_task is None:
            self.idle_task = asyncio.create_task(self._run_idle_loop(channel_id),
                                                 name="aira-idle")
            log.info("Idle openings enabled: channel=%s", channel_id)

    async def start_health_server(self):
        from aiohttp import web

        async def health(_request):
            state = self.liveness.state()
            state.update({
                "pending": self.scheduler.pending_count(),
                "inFlight": self.in_flight,
                "historyCache": store.history_cache_stats(),
                "geminiTPM": live_token_budget.snapshot(),
                "decisionTPM": decision_token_budget.snapshot(),
                "assistantTPM": assistant_token_budget.snapshot(),
                "usageToday": store.usage_today(),
                "queue": {"answering": self.batch_lock.locked(),
                          "waitingBatches": self.scheduler.pending_count()},
            })
            return web.json_response(state)
        app = web.Application()
        app.router.add_get("/health", health)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", config.health_port)
        try:
            await site.start()
            log.info("Health endpoint listening on http://127.0.0.1:%s/health", config.health_port)
        except OSError as exc:
            log.warning("Health endpoint unavailable: %s", exc)
            await runner.cleanup()
            return None
        return runner

    async def on_message(self, message: discord.Message):
        self.liveness.note("seen")
        if message.author.id == (self.user.id if self.user else None):
            # The bot's own lines, including the work log it posts while running tools,
            # are not input: reading them back would make it answer itself for ever.
            self.liveness.note("ownWebhook")
            return
        if message.author.bot:
            # Another bot or webhook is part of the room and its line is read like
            # anyone else's, but it is never answered (see is_bot below).
            if _is_character_webhook(message):
                self.liveness.note("ownWebhook")
                return
            self.liveness.note("otherBot")
        else:
            self.liveness.note("nonBot")
        text = message.clean_content.strip()
        if text.startswith("!"):
            self.liveness.note("command")
            return
        response_channel = get_response_channel_id()
        if not response_channel or str(message.channel.id) != response_channel:
            self.liveness.note("offChannel")
            return
        called = self._mentions_bot(message)
        attachments = list(message.attachments)
        for sticker in message.stickers:
            sticker_url = str(sticker.url)
            suffix = Path(sticker_url.split("?", 1)[0]).suffix or ".png"
            format_value = int(getattr(getattr(sticker, "format", None), "value", getattr(sticker, "format", 1)))
            content_type = {1: "image/png", 2: "image/png", 3: "application/lottie", 4: "image/gif"}.get(
                format_value, mimetypes.guess_type("sticker" + suffix)[0] or "image/png"
            )
            attachments.append(SimpleNamespace(filename=f"sticker-{sticker.id}{suffix}", url=sticker_url,
                                                content_type=content_type, size=0))
        if not text and not attachments:
            self.liveness.note("dropped")
            return
        session_key = store.session_key_for(str(message.author.id), str(message.channel.id))
        reply_reference = getattr(message, "reference", None)
        scheduled = {
            "user_id": str(message.author.id), "user": message.author.display_name,
            "text": text, "raw_content": message.content, "timestamp": message.created_at.isoformat(),
            "file_name": attachments[0].filename if attachments else None,
            "attachments": attachments, "embeds": list(message.embeds),
            "channel_id": str(message.channel.id), "message_id": str(message.id),
            "discord_message_id": str(message.id),
            "reply_to_message_id": (str(reply_reference.message_id)
                                    if getattr(reply_reference, "message_id", None) else None),
            "session_key": session_key,
            "is_bot": bool(message.author.bot),
            "assistant_called": called,
        }
        self.scheduler.interrupt_other_sessions(session_key)
        self.scheduler.push(scheduled)
        self.liveness.note("queued")
        if not scheduled["is_bot"]:
            self._spawn_queue_note(message.channel, message.id, QUEUE_WAITING, message=message)
        log.info("Message received and queued: message=%s channel=%s user=%s chars=%s attachments=%s",
                 message.id, message.channel.id, message.author.id, len(text), len(attachments))

    def _mentions_bot(self, message: discord.Message) -> bool:
        """Whether the line tags the bot. Who it is aimed at is judged later."""
        return self.user is not None and self.user in message.mentions

    async def _character_webhook(self, channel, character):
        parent = channel.parent if isinstance(channel, discord.Thread) else channel
        if not isinstance(parent, discord.TextChannel):
            raise RuntimeError("Character webhooks require a text channel")
        cache_key = (parent.id, character.id)
        cached = CHARACTER_WEBHOOKS.get(cache_key)
        if cached is not None:
            return cached
        me = parent.guild.me
        permissions = parent.permissions_for(me) if me else None
        if not permissions or not permissions.manage_webhooks:
            raise PermissionError("Aira needs Manage Webhooks permission in the response channel")
        hooks = await parent.webhooks()
        hook_name = f"Aira Character ({character.id})"
        webhook = next((item for item in hooks
                        if item.name == hook_name and item.user and self.user
                        and item.user.id == self.user.id), None)
        if webhook is None:
            webhook = await parent.create_webhook(name=hook_name, reason="Separate Aira character identities")
        if character.avatar_url and cache_key not in CHARACTER_WEBHOOK_AVATARS:
            try:
                timeout = aiohttp.ClientTimeout(total=12, connect=5)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(character.avatar_url, allow_redirects=True) as response:
                        response.raise_for_status()
                        content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
                        if not content_type.startswith("image/"):
                            raise ValueError(f"avatar URL returned {content_type}")
                        avatar_bytes = await response.read()
                if not avatar_bytes or len(avatar_bytes) > 8 * 1024 * 1024:
                    raise ValueError("avatar image is empty or over 8 MiB")
                updated = await webhook.edit(avatar=avatar_bytes,
                                             reason=f"Set {character.id} character avatar")
                if updated is not None:
                    webhook = updated
                CHARACTER_WEBHOOK_AVATARS.add(cache_key)
                log.info("Character webhook avatar updated: channel=%s character=%s bytes=%s",
                         parent.id, character.id, len(avatar_bytes))
            except Exception:
                log.exception("Could not set the webhook avatar: character=%s", character.id)
        CHARACTER_WEBHOOKS[cache_key] = webhook
        return webhook

    def _spawn_queue_note(self, channel, message_id: int, emoji: str,
                          clear: str | None = None, message=None) -> None:
        task = asyncio.create_task(self._queue_note(channel, message_id, emoji, clear, message))
        self.queue_tasks.add(task)
        task.add_done_callback(self.queue_tasks.discard)

    async def _queue_note(self, channel, message_id: int, emoji: str,
                          clear: str | None = None, message=None) -> None:
        """Mark one queued message, never letting a failed reaction stop the queue."""
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return
        try:
            if message is None:
                message = await channel.fetch_message(int(message_id))
            if emoji:
                await message.add_reaction(emoji)
            if clear and self.user is not None:
                await message.remove_reaction(clear, self.user)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            log.debug("Could not mark a queued message: message=%s emoji=%s", message_id, emoji,
                      exc_info=True)

    async def _mark_batch(self, messages: list[dict], emoji: str, clear: str | None = None) -> None:
        for item in messages:
            message_id = item.get("discord_message_id") or item.get("message_id")
            if not message_id or item.get("is_bot"):
                continue
            channel = self.get_channel(int(item["channel_id"]))
            if channel is None:
                continue
            self._spawn_queue_note(channel, int(message_id), emoji, clear)

    async def _run_idle_loop(self, channel_id: str) -> None:
        """Let the room speak on its own, but only when the model says there is a reason."""
        try:
            while not self._closed:
                await asyncio.sleep(60)
                if self.in_flight or self.scheduler.has_pending():
                    continue
                now = datetime.now(ZoneInfo(config.timezone))
                if quiet_hours(now):
                    continue
                quiet_minutes = self._quiet_minutes(str(channel_id))
                if quiet_minutes < idle_target_minutes(now):
                    continue
                if time.time() < self._idle_next_at:
                    continue
                channel = self.get_channel(int(channel_id))
                if not isinstance(channel, (discord.TextChannel, discord.Thread)):
                    continue
                await self._try_opening(channel, quiet_minutes)
                # A decision costs a model call: after one, however quiet it was, the room
                # waits a fresh stretch before being asked again.
                self._idle_next_at = time.time() + idle_target_minutes(now) * 60
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Idle loop failed; it will not continue")
            self.idle_task = None

    def _quiet_minutes(self, channel_id: str) -> float:
        """How long the room has really been quiet.

        The last stored message decides, so a restart does not hand the room a fresh
        silence and an idle opening is not delayed by however long the process has lived.
        """
        newest = store.newest_message_time(group_session_key(channel_id))
        if newest:
            try:
                moment = datetime.fromisoformat(newest.replace("Z", "+00:00"))
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=timezone.utc)
                return (datetime.now(timezone.utc) - moment).total_seconds() / 60
            except ValueError:
                log.warning("Unreadable newest message time: %s", newest)
        return (time.time() - self.last_turn_at) / 60

    async def _try_opening(self, channel, quiet_minutes: float) -> None:
        everyone = load_characters()
        session_key = group_session_key(str(channel.id))
        if await self._autonomy_step(channel, session_key):
            log.info("Idle opening used for pending work instead of a new topic")
            return
        history = self._room_transcript(session_key)
        tasks = store.open_tasks(session_key, limit=5)
        work = "\n".join(
            f"- [{row['status']}] {row['title']}"
            + (f" (ทำโดย {row['owner_character']})" if row.get("owner_character") else "")
            + (f" (ลองแล้ว {row.get('attempts') or 0} ครั้ง)" if row.get("status") == "blocked"
               else "")
            for row in tasks) or "(ไม่มีงานค้าง)"
        shared_input = "\n".join([
            f"ห้อง Discord เงียบมา {int(quiet_minutes)} นาที",
            "งานที่ยังค้างอยู่:",
            work,
            "บทสนทนาล่าสุด:",
            history[-1500:] or "(ยังไม่มี)",
            "หลักการ: งานที่สถานะ reviewing คือยังไม่มีใครตรวจและยังไม่มีผลเทสต์จริง "
            "คนที่ไม่ใช่คนที่ทำต้องเป็นคนตรวจ ถ้ามีงานแบบนี้ถือว่ามีเรื่องต้องพูดเสมอ",
            "งานที่สถานะ blocked คือเคยหยุดเพราะเหตุที่อาจหมดไปแล้ว (เครื่องมือเปลี่ยน) "
            "ถ้ายังมีสิทธิ์ลองซ้ำ ถือว่าควรพูดและลงมือต่อ",
            "ถ้าไม่มีงานค้างและไม่มีเรื่องค้างคาในบทสนทนาจริง ๆ ให้เงียบ",
        ])
        try:
            chosen = await gemini.decide_opening(
                shared_input,
                {item.id: f"{item.name} ({item.role or 'ผู้ช่วย'})" for item in everyone})
        except Exception:
            log.exception("Opening decision failed; the room stays quiet")
            return
        speaker = next((item for item in everyone if item.id == chosen), None)
        if speaker is None:
            log.info("Idle opening skipped: nobody had a reason to speak")
            self.last_turn_at = time.time()
            return
        card = CharacterTurn(channel, speaker, self._character_webhook)
        await card.start()
        message = {
            "user_id": "0", "user": "ห้องแชท", "text": "",
            "timestamp": utc_now(), "session_key": session_key, "speakers": [],
            "character_turn": True, "opening": True, "channel": channel,
        }
        try:
            response = await process_character_reply(message, speaker, None, input_saved=True,
                                                     on_tool=card.note)
        except Exception:
            log.exception("Opening turn failed: character=%s", speaker.id)
            await card.discard()
            self.last_turn_at = time.time()
            return
        if not response.get("text"):
            await card.discard()
            self.last_turn_at = time.time()
            return
        response["character"] = speaker
        sent = await self._deliver_turn(channel, speaker, card, response,
                                        {"channel_id": str(channel.id),
                                         "user_id": "0", "user": "ห้องแชท"},
                                        "idle")
        log.info("Idle opening spoken: character=%s message=%s", speaker.id, sent.id)
        self.last_turn_at = time.time()
        self._idle_next_at = 0.0
        await self._opening_exchange(channel, speaker, response["text"], session_key)

    async def _opening_exchange(self, channel, speaker, spoken: str, session_key: str) -> None:
        """Let the team answer an opening on its own, exactly as it does for a request."""
        conversation = [{"character": speaker, "text": spoken}]
        for _hop in range(MAX_HANDOFF_HOPS):
            nxt = await decide_handoff("ห้องเงียบและมีคนเริ่มหัวข้อใหม่", conversation,
                                       load_characters())
            if nxt is None:
                return
            previous = conversation[-1]
            turn = {
                "user_id": "0", "user": "ห้องแชท", "text": previous["text"],
                "request": "ห้องเงียบและมีคนเริ่มหัวข้อใหม่",
                "speaker": previous["character"].name, "role": nxt.role,
                "handoff": True, "character_turn": True, "timestamp": utc_now(),
                "session_key": session_key, "channel": channel,
            }
            card = CharacterTurn(channel, nxt, self._character_webhook)
            await card.start()
            try:
                response = await process_character_reply(turn, nxt, None, input_saved=True,
                                                         on_tool=card.note)
            except Exception:
                log.exception("Opening exchange failed: character=%s", nxt.id)
                await card.discard()
                return
            if not response.get("text"):
                await card.discard()
                return
            response["character"] = nxt
            await self._deliver_turn(channel, nxt, card, response,
                                     {"channel_id": str(channel.id), "user_id": "0",
                                      "user": "ห้องแชท"}, "idle")
            conversation.append({"character": nxt, "text": response["text"]})

    async def _flush(self, messages: list[dict]):
        if not messages or messages[0]["channel_id"] != get_response_channel_id():
            return
        channel = self.get_channel(int(messages[-1]["channel_id"]))
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return
        async with self.batch_lock:
            # Everything that arrived while this batch waited is answered with it, so
            # five people talking at once still cost one request.
            batch = [*messages, *self.scheduler.take_pending(messages[0]["channel_id"])]
            await self._mark_batch(batch, QUEUE_WORKING, QUEUE_WAITING)
            await self._process_batch(batch)

    @staticmethod
    def _room_transcript(session_key: str) -> str:
        """The room as a member reads it, ended with an instruction-free excerpt."""
        lines = []
        for row in room_history(session_key):
            who = row.get("character_id") or row.get("user_name") or row.get("role")
            text = " ".join(str(row.get("text") or "").split())
            if text:
                lines.append(f"{who}: {text}")
        return "\n".join(lines)

    def _fresh_input(self, channel_id: str) -> str:
        """Whatever people said while the turn was working, as one piece of text."""
        items = self.scheduler.take_pending(channel_id)
        if not items:
            return ""
        for item in items:
            _save_incoming_message(item)
        lines = " ".join(f"{item.get('user_name') or item.get('user_id')}: "
                         f"{' '.join(str(item.get('text') or '').split())}" for item in items)
        return ("มีข้อความใหม่จากคนระหว่างที่คุณกำลังทำงาน:\n" + lines[:1500]
                + "\nทำตามที่เขาบอกต่อจากงานที่กำลังทำอยู่")

    async def _autonomy_step(self, channel, session_key: str, last: dict | None = None) -> str:
        """One step of real work on whatever task is ready. Returns the task id, or "".

        Both the batch loop and a quiet room use this, so the team starts working on its own
        whether a person just spoke or not.
        """
        task = next((item for item in store.open_tasks(session_key) if _task_ready(item)), None)
        if task is None:
            return ""
        owner = await decide_task_owner(task, load_characters())
        if owner is None:
            log.info("Autonomy: nobody took task %s; it waits for a person", task["id"])
            return ""
        store.bump_task_attempt(task["id"])
        log.info("Autonomy step: task=%s status=%s owner=%s", task["id"], task["status"], owner.id)
        if task.get("workspace"):
            from .assistant import set_workspace
            set_workspace(str(task["workspace"]))
        try:
            follow_up = {
                "user_id": "0",
                "user": "ห้องแชท",
                "session_key": session_key,
                "channel_id": str(channel.id),
                "channel": channel,
                "text": (f"งานค้าง [{task['id']}] {task['title']} (สถานะ {task['status']})\n"
                         "ทำขั้นต่อไปให้เสร็จ แล้วอัปเดตสถานะด้วย task_update "
                         "พร้อมหลักฐานผลรันจริง ถ้าติดที่ต้องขอข้อมูลจากคน ให้ตั้งเป็น blocked"),
                "request": f"ทำงานค้าง {task['title']} ต่อ",
                "speaker": "ทีมผู้ช่วย",
                "character_turn": True,
                "autonomy": True,
                "timestamp": utc_now(),
                "discord_message_id": (last or {}).get("message_id"),
            }
            card = CharacterTurn(channel, owner, self._character_webhook)
            await card.start()
            try:
                response = await process_character_reply(follow_up, owner, None,
                                                         input_saved=True, on_tool=card.note)
            except Exception:
                log.exception("Autonomy step failed: task=%s", task["id"])
                await card.discard()
                return ""
            if not response["text"]:
                await card.discard()
                return ""
            response["character"] = owner
            await self._deliver_turn(channel, owner, card, response,
                                     {"channel_id": str(channel.id)}, task["id"])
            log.info("Autonomy step answered: task=%s character=%s", task["id"], owner.id)
            return task["id"]
        finally:
            from .assistant import set_workspace
            set_workspace(None)

    async def _deliver_turn(self, channel, character, turn: CharacterTurn, response: dict,
                            last: dict, batch_id: str):
        """Send the answer, editing the work log the turn already posted when it exists."""
        sent = await turn.finish(response["text"], response.get("mood", ""),
                                 response.get("color"), response.get("image", ""),
                                 response.get("files"))
        if response.get("message_row_id"):
            store.set_discord_message_id(int(response["message_row_id"]), str(sent.id))
        log.info("Discord webhook send succeeded: message=%s channel=%s character=%s sent_message=%s "
                 "webhook_id=%s",
                 batch_id, last["channel_id"], character.id, sent.id,
                 getattr(turn.webhook, "id", None))
        return sent

    async def _process_batch(self, messages: list[dict]):
        if not messages:
            return
        if messages[0]["channel_id"] != get_response_channel_id():
            return
        channel = self.get_channel(int(messages[-1]["channel_id"]))
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return
        self.in_flight += 1
        self.last_turn_at = time.time()
        self._idle_next_at = 0.0
        batch_id = messages[-1].get("message_id", "unknown")
        log.info("Processing batch: last_message=%s channel=%s messages=%s",
                 batch_id, messages[-1].get("channel_id"), len(messages))
        try:
            attachments = [attachment for item in messages for attachment in item.get("attachments", [])]
            raw_content = "\n".join(item.get("raw_content", item.get("text", "")) for item in messages)
            embeds = [embed for item in messages for embed in item.get("embeds", [])]
            inbox = ROOT / ".aira" / "inbox" / str(messages[-1].get("message_id", "batch"))
            prepared = await prepare_attachments(attachments, content=raw_content, embeds=embeds,
                                                 inbox=inbox)
            incoming = batch_incoming(messages, prepared.summary, channel)
            last = messages[-1]
            # Keep one row per Discord message so the transcript shows who said what and
            # which message each one answers, instead of a single row owned by the last user.
            for index, item in enumerate(messages):
                _save_incoming_message({
                    **item,
                    "media_summary": prepared.summary if index == len(messages) - 1 else None,
                })
            # A retry must not answer twice: if another message is already queued for this
            # room, its batch owns the next turn and the stale attempt is dropped.
            def superseded() -> bool:
                return self.scheduler.has_pending_session(incoming["session_key"])

            selected = await select_characters(incoming, prepared, superseded=superseded)
            log.info("Character selection complete: message=%s selected=%s",
                     batch_id, [character.id for character in selected])
            if not selected:
                log.info("No character chose to speak: message=%s channel=%s", batch_id, last["channel_id"])
                return

            outputs = []
            failed = []
            for character in selected:
                try:
                    log.info("Generating character reply: message=%s character=%s", batch_id, character.id)
                    # One assistant answers the whole thing: the team does not talk to itself.
                    turn = CharacterTurn(channel, character, self._character_webhook)
                    await turn.start()
                    response = await process_character_reply(
                        incoming, character, prepared, input_saved=True,
                        superseded=superseded, on_tool=turn.note,
                        next_input=lambda: self._fresh_input(incoming["channel_id"]))
                    if not response["text"]:
                        await turn.discard()
                        log.info("Character chose silence: message=%s character=%s", batch_id, character.id)
                        continue
                    response["character"] = character
                    sent = await self._deliver_turn(channel, character, turn, response, last,
                                                    batch_id)
                    outputs.append({**response, "discord_message_id": str(sent.id)})
                    log.info("Character reply generated: message=%s character=%s chars=%s",
                             batch_id, character.id, len(response["text"]))
                except Exception:
                    failed.append(character.name)
                    log.exception("Character %s failed for %s", character.id, last["user_id"])

            # The team passes the work on by itself: each answer may open a turn for
            # another assistant, and the chain ends when the decision model says so.
            if outputs:
                spoken = [{"character": item["character"], "text": item["text"],
                           "tools": item.get("tools") or []} for item in outputs]
                for _hop in range(MAX_HANDOFF_HOPS):
                    previous = spoken[-1]
                    team = load_characters()
                    nxt = await decide_handoff(incoming["text"], spoken, team,
                                               work_summary(incoming["session_key"]))
                    if nxt is None:
                        break
                    log.info("Handoff: from=%s to=%s hop=%s", previous["character"].id, nxt.id,
                             _hop + 1)
                    handoff_turn = {
                        **incoming,
                        "text": previous["text"],
                        "request": incoming["text"],
                        "speaker": previous["character"].name,
                        "role": nxt.role,
                        "handoff": True,
                        "character_turn": True,
                        "timestamp": utc_now(),
                        "discord_message_id": previous.get("discord_message_id"),
                    }
                    card = CharacterTurn(channel, nxt, self._character_webhook)
                    await card.start()
                    try:
                        response = await process_character_reply(
                            handoff_turn, nxt, prepared, input_saved=True,
                            superseded=superseded, on_tool=card.note,
                            next_input=lambda: self._fresh_input(incoming["channel_id"]))
                    except Exception:
                        log.exception("Handoff turn failed: character=%s", nxt.id)
                        break
                    if not response["text"]:
                        await card.discard()
                        log.info("Handoff stayed silent: character=%s", nxt.id)
                        break
                    response["character"] = nxt
                    sent = await self._deliver_turn(channel, nxt, card, response, last, batch_id)
                    spoken.append({"character": nxt, "text": response["text"],
                                   "tools": response.get("tools") or [],
                                   "discord_message_id": str(sent.id)})

            # Unfinished tasks keep the team working without a new instruction from the
            # person: the open task is handed back with what is still missing.
            stalls = 0
            while stalls < AUTONOMY_STALL_LIMIT:
                before = {row["id"]: row["status"]
                          for row in store.open_tasks(incoming["session_key"])}
                worked = await self._autonomy_step(channel, incoming["session_key"], last)
                if not worked:
                    break
                after = {row["id"]: row["status"]
                         for row in store.open_tasks(incoming["session_key"])}
                stalls = stalls + 1 if before == after else 0
                if stalls >= AUTONOMY_STALL_LIMIT:
                    log.info("Autonomy stopped: task %s made no progress", worked)
                    store.set_task_status(worked, "blocked",
                                          evidence="ไม่มีความคืบหน้าหลังลองต่อเนื่อง")
                    break

            if failed and not outputs and len(failed) == len(selected):
                raise RuntimeError("All selected characters failed: " + ", ".join(failed))
            if not outputs:
                log.info("Batch finished without a reply: message=%s selected=%s failed=%s",
                         batch_id, len(selected), len(failed))
        except Exception as exc:
            log.exception("Message pipeline failed")
            try:
                if isinstance(exc, PermissionError):
                    await channel.send(embed=make_embed(
                        "ต้องมีสิทธิ์ **Manage Webhooks** ในห้องนี้ก่อน บอทจึงจะตอบในชื่อผู้ช่วยแต่ละคนได้"))
                else:
                    await channel.send(embed=make_embed(
                        "ประมวลผลข้อความนี้ไม่สำเร็จ กรุณาลองใหม่อีกครั้ง"))
            except discord.HTTPException:
                log.exception("Could not send failure notice")
        finally:
            self.in_flight = max(0, self.in_flight - 1)

    async def close(self):
        if self._closed:
            return
        self._closed = True
        await self.scheduler.close()
        if self.idle_task is not None and not self.idle_task.done():
            self.idle_task.cancel()
            await asyncio.gather(self.idle_task, return_exceptions=True)
            self.idle_task = None
        if self.queue_tasks:
            await asyncio.gather(*self.queue_tasks, return_exceptions=True)
        self.queue_tasks.clear()
        await shutdown_pipeline()
        await self.liveness.close()
        if self.health_server:
            await self.health_server.cleanup()
        store.close()
        await super().close()


async def run_bot():
    import signal

    if not config.discord_token:
        raise RuntimeError("Discord token is missing; start main.py and enter it in the console")
    if not config.gemini_keys:
        log.warning("Gemini API key is not configured; add it through /aira")
    config.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    from .warmup import warm_network
    await warm_network()
    bot = AiraBot()
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(signum, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    async with bot:
        start_task = asyncio.create_task(bot.start(config.discord_token), name="aira-discord-gateway")
        stop_task = asyncio.create_task(stop.wait(), name="aira-shutdown-signal")
        try:
            done, _ = await asyncio.wait({start_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
            if stop_task in done and not start_task.done():
                log.info("Shutdown signal received; draining pending turns")
                await bot.close()
            await start_task
        finally:
            stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)
