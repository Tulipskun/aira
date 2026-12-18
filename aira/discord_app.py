from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import time
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from .characters import ISLA_ID, load_character
from .config import ROOT, config
from .media import prepare_attachments
from .liveness import Liveness
from .pipeline import (
    _save_incoming_message, process_message, shutdown_pipeline,
)
from .scheduler import MessageScheduler
from .store import group_session_key, store
from .token_budget import assistant_token_budget, live_token_budget

log = logging.getLogger("aira.discord")
# The whole channel is read back; this only stops a runaway channel from paging for ever.
HISTORY_SCAN_LIMIT = 20_000
# The colour of everything the bot posts as itself: a notice reads as the same presence.
EMBED_COLOR = 0x7C6EE6


def _discord_row(message, bot_user_id: int | None) -> dict | None:
    """One Discord message as a history row, or None when it carries no conversation.

    A line posted by this bot is Isla speaking and the words live in the embed
    description. Another bot's line, or a webhook's, is not part of the conversation.
    """
    author = getattr(message, "author", None)
    if author is None or getattr(message, "webhook_id", None):
        return None
    is_isla = bot_user_id is not None and getattr(author, "id", None) == bot_user_id
    if getattr(author, "bot", False) and not is_isla:
        return None
    if is_isla:
        parts = [str(getattr(embed, "description", "") or "").strip()
                 for embed in (getattr(message, "embeds", []) or [])]
        text = "\n".join(part for part in parts if part).strip()
    else:
        text = str(getattr(message, "clean_content", "") or "").strip()
    attachments = list(getattr(message, "attachments", []) or [])
    if not text and not attachments:
        return None
    reference = getattr(message, "reference", None)
    reply_to = getattr(reference, "message_id", None) if reference else None
    return {
        "role": "model" if is_isla else "user",
        "text": text or "(ไม่มีข้อความแนบมา)",
        "timestamp": message.created_at.isoformat(),
        "user_id": None if is_isla else str(author.id),
        "user_name": "Isla" if is_isla else (getattr(author, "display_name", "")
                                              or str(getattr(author, "name", "") or "")),
        "character_id": ISLA_ID if is_isla else None,
        "discord_message_id": str(message.id),
        "reply_to_message_id": str(reply_to) if reply_to else None,
        "file_name": attachments[0].filename if attachments else None,
    }


DISCORD_CONFIG = ROOT / ".aira" / "discord-config.json"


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


from .discord_ui import ApiKeyModal, CharacterModal, ModelModal, PanelView


def batch_incoming(messages: list[dict], media_summary: str, channel) -> dict:
    """What one batch says, as the pipeline reads it."""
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
        "channel": channel,
    }


class CharacterTurn:
    """Isla's turn in the room, told the way a person tells one.

    Nothing is posted while she thinks: the room sees Discord's own typing indicator, the
    way it sees a person writing. The answer then lands as one message in her colour, after
    a pause as long as those words would take to type. Tool calls are logged, never posted.
    """

    # A person does not answer a paragraph in the instant they finish reading it: the pause
    # before the words arrive grows with how much there is to say, inside a range that
    # still feels alive rather than scripted.
    TYPING_SECONDS_PER_CHAR = 0.055
    MIN_TYPING_SECONDS = 0.8
    MAX_TYPING_SECONDS = 9.0
    # The indicator is renewed while the model is still working.
    TYPING_REFRESH_SECONDS = 5.0
    # A refused send is retried a few times before the turn gives up on that message.
    RETRY_ATTEMPTS = 3

    def __init__(self, channel, character):
        self.channel = channel
        self.character = character
        self.lines: list[str] = []
        self.message = None
        self._typing_task: asyncio.Task | None = None
        self._closed = False

    def typing_seconds(self, text: str) -> float:
        """How long these words would take a person to write."""
        return max(self.MIN_TYPING_SECONDS,
                   min(self.MAX_TYPING_SECONDS, len(text) * self.TYPING_SECONDS_PER_CHAR))

    async def start(self) -> None:
        """Show that she is writing, so a slow answer is not a silent room."""
        if self._typing_task is not None or self._closed:
            return
        self._typing_task = asyncio.create_task(self._keep_typing())

    async def _keep_typing(self) -> None:
        try:
            while not self._closed:
                async with self.channel.typing():
                    await asyncio.sleep(self.TYPING_REFRESH_SECONDS)
        except asyncio.CancelledError:
            return
        except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError):
            # A missing indicator is cosmetic; the turn itself must keep going.
            log.debug("Typing indicator could not be shown", exc_info=True)

    async def _stop_typing(self) -> None:
        """End the indicator and wait for it, so nothing lands after the answer."""
        task, self._typing_task = self._typing_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def note(self, character, call: str) -> None:
        """A tool ran during this turn: it stays in the log, out of the conversation."""
        if character.id != self.character.id or self._closed:
            return
        self.lines.append(call)
        log.info("Tool call during %s's turn: %s", self.character.id, call)

    async def finish(self, text: str, mood: str = "", color: int | None = None,
                     image: str = "", files: list[str] | None = None) -> discord.Message:
        await self._stop_typing()
        pause = self.typing_seconds(text)
        if pause > 0:
            await self._pause(pause)
        self._closed = True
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
        return await self._send(embed, attachments)

    async def _pause(self, seconds: float) -> None:
        """Keep the typing indicator alive while the words are being written."""
        try:
            async with self.channel.typing():
                await asyncio.sleep(seconds)
        except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError):
            await asyncio.sleep(seconds)

    async def discard(self) -> None:
        """Nothing to say after all: stop typing and leave the room as it was."""
        self._closed = True
        await self._stop_typing()

    async def _attempt(self, action, what: str):
        """Run one Discord call, waiting out a rate limit instead of losing the message."""
        for attempt in range(1, self.RETRY_ATTEMPTS + 1):
            try:
                return await action()
            except discord.HTTPException as error:
                if attempt == self.RETRY_ATTEMPTS or error.status < 500 and error.status != 429:
                    raise
                wait = float(getattr(error, "retry_after", 0) or min(2 ** attempt, 6))
                log.warning("Discord %s failed (%s); retrying in %.1fs", what, error.status, wait)
                await asyncio.sleep(wait)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                if attempt == self.RETRY_ATTEMPTS:
                    raise
                await asyncio.sleep(min(2 ** attempt, 6))

    async def _send(self, embed: discord.Embed,
                    files: list[discord.File] | None = None) -> discord.Message:
        send_kwargs: dict = {"embed": embed}
        if files:
            send_kwargs["files"] = files
        message = await self._attempt(lambda: self.channel.send(**send_kwargs), "send")
        if message is None:
            raise RuntimeError(f"Discord did not return the sent message for {self.character.id}")
        self.message = message
        return message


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
        self.in_flight = 0
        self._history_rebuilt = False
        # One batch is answered at a time, in the order people sent their messages.
        self.batch_lock = asyncio.Lock()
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

    async def open_admin_panel(self, interaction: discord.Interaction):
        if not self.is_owner(interaction.user.id):
            await interaction.response.send_message("คำสั่งนี้ใช้ได้เฉพาะเจ้าของบอท", ephemeral=True)
            return
        await interaction.response.send_message(embed=self.panel_embed(), view=PanelView(self), ephemeral=True)

    def panel_embed(self) -> discord.Embed:
        channel_id = get_response_channel_id()
        character = load_character()
        descriptions = [
            "ตั้งค่าบอทจากแผงควบคุมนี้ได้โดยตรง",
            "",
            f"**ช่องตอบกลับ:** {f'<#{channel_id}>' if channel_id else 'ยังไม่ได้เลือก'}",
            f"**Gemini API:** {'ตั้งค่าแล้ว' if config.gemini_keys else 'ยังไม่ได้ตั้งค่า'}",
            f"**Model:** {config.gemini1_model}",
            "",
            f"**ตัวละคร:** {character.name}",
            "",
            "เลือกช่องตอบกลับ ตั้งค่า Gemini API/Model หรือแก้ไขตัวละครจากปุ่มด้านล่าง",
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
        if channel_id and not self._history_rebuilt:
            channel = self.get_channel(int(channel_id))
            if isinstance(channel, (discord.TextChannel, discord.Thread)):
                try:
                    await self._backfill_room_history(channel)
                    self._history_rebuilt = True
                except discord.Forbidden:
                    log.warning("Cannot read the channel history: Missing Read Message History")
                except Exception:
                    log.exception("Could not rebuild the room history from Discord")

    async def _backfill_room_history(self, channel) -> int:
        """Read the room back from Discord, as far as the context window reaches.

        An empty database is not an empty room: everything said in the channel is still
        there, so history is rebuilt from Discord instead of starting from nothing.
        """
        session_key = group_session_key(str(channel.id))
        known = {
            str(row["discord_message_id"])
            for row in store.db.execute(
                "SELECT discord_message_id FROM messages WHERE session_key=? "
                "AND discord_message_id IS NOT NULL", (session_key,)).fetchall()
        }
        collected: list[dict] = []
        bot_user_id = self.user.id if self.user else None
        async for message in channel.history(limit=HISTORY_SCAN_LIMIT):
            row = _discord_row(message, bot_user_id)
            if row is None:
                continue
            if str(message.id) in known:
                continue
            collected.append(row)
        for row in reversed(collected):
            store.save_message(
                row["role"], row["text"], row["timestamp"], session_key,
                row["user_id"], row["user_name"], row["file_name"], None,
                row["character_id"], discord_message_id=row["discord_message_id"],
                reply_to_message_id=row["reply_to_message_id"],
            )
        log.info("Room history rebuilt from Discord: channel=%s messages=%s",
                 channel.id, len(collected))
        return len(collected)

    async def start_health_server(self):
        from aiohttp import web

        async def health(_request):
            state = self.liveness.state()
            state.update({
                "pending": self.scheduler.pending_count(),
                "inFlight": self.in_flight,
                "historyCache": store.history_cache_stats(),
                "geminiTPM": live_token_budget.snapshot(),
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
            # The bot's own lines are not input: reading them back would make it answer
            # itself for ever.
            self.liveness.note("ownWebhook")
            return
        if message.author.bot:
            # Another bot or a webhook is never answered: Isla talks with people.
            self.liveness.note("otherBot")
            return
        self.liveness.note("nonBot")
        text = message.clean_content.strip()
        if text.startswith("!"):
            self.liveness.note("command")
            return
        response_channel = get_response_channel_id()
        if not response_channel or str(message.channel.id) != response_channel:
            self.liveness.note("offChannel")
            return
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
        }
        self.scheduler.interrupt_other_sessions(session_key)
        self.scheduler.push(scheduled)
        self.liveness.note("queued")
        log.info("Message received and queued: message=%s channel=%s user=%s chars=%s attachments=%s",
                 message.id, message.channel.id, message.author.id, len(text), len(attachments))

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
            await self._process_batch(batch)

    def _fresh_input(self, channel_id: str) -> str:
        """Whatever people said while the turn was working, as one piece of text."""
        items = self.scheduler.take_pending(channel_id)
        if not items:
            return ""
        for item in items:
            _save_incoming_message(item)
        lines = " ".join(f"{item.get('user') or item.get('user_name') or item.get('user_id')}: "
                         f"{' '.join(str(item.get('text') or '').split())}" for item in items)
        return ("มีข้อความใหม่จากคนระหว่างที่คุณกำลังทำงาน:\n" + lines[:1500]
                + "\nทำตามที่เขาบอกต่อจากงานที่กำลังทำอยู่")

    async def _deliver_turn(self, channel, character, turn: CharacterTurn, response: dict,
                            last: dict, batch_id: str):
        """Send the answer once it exists, then link the stored row to what was sent."""
        sent = await turn.finish(response["text"], response.get("mood", ""),
                                 response.get("color"), response.get("image", ""),
                                 response.get("files"))
        if response.get("message_row_id"):
            store.set_discord_message_id(int(response["message_row_id"]), str(sent.id))
        log.info("Discord send succeeded: message=%s channel=%s character=%s sent_message=%s",
                 batch_id, last["channel_id"], character.id, sent.id)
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
            character = load_character()
            turn = CharacterTurn(channel, character)
            try:
                await turn.start()
                response = await process_message(
                    incoming, prepared, input_saved=True, on_tool=turn.note,
                    # The channel is already in hand; the batch dict is not guaranteed
                    # to carry its id, and a KeyError here lost the whole turn.
                    next_input=lambda: self._fresh_input(str(channel.id)))
                if not response["text"]:
                    await turn.discard()
                    log.info("Isla had nothing to say: message=%s", batch_id)
                    return
                response["character"] = character
                await self._deliver_turn(channel, character, turn, response, last, batch_id)
                log.info("Isla reply generated: message=%s chars=%s",
                         batch_id, len(response["text"]))
            except Exception:
                await turn.discard()
                raise
        except Exception:
            log.exception("Message pipeline failed")
            try:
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
