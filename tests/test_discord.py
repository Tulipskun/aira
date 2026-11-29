import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord

from aira import discord_app
from aira.discord_app import AiraBot, PanelView
from aira.characters import Character


class WebhookMessageTests(unittest.TestCase):
    def test_another_bot_is_part_of_the_room(self):
        from types import SimpleNamespace
        from aira.discord_app import _is_character_webhook
        other = SimpleNamespace(webhook_id=42, author=SimpleNamespace(name="Mee6"))
        ours = SimpleNamespace(webhook_id=43, author=SimpleNamespace(name="Aira Character (rem)"))
        plain_user = SimpleNamespace(webhook_id=None, author=SimpleNamespace(name="Yuuta"))
        self.assertFalse(_is_character_webhook(other))
        self.assertTrue(_is_character_webhook(ours))
        self.assertFalse(_is_character_webhook(plain_user))


class ChannelSelectInteractionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = AiraBot()
        self.view = PanelView(self.bot)
        self.select = next(item for item in self.view.children if isinstance(item, discord.ui.ChannelSelect))
        self.bot.is_owner = lambda user_id: True
        self.bot.panel_embed = lambda: discord.Embed(title="updated")

    async def asyncTearDown(self):
        await self.bot.close()

    def make_interaction(self, permissions):
        channel = SimpleNamespace(
            id=987654,
            permissions_for=lambda member: permissions,
        )
        selected = SimpleNamespace(id=987654, resolve=lambda: channel)
        response = SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock())
        followup = SimpleNamespace(send=AsyncMock())
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=123),
            guild=SimpleNamespace(me=object()),
            response=response,
            followup=followup,
            edit_original_response=AsyncMock(),
        )
        return interaction, SimpleNamespace(values=[selected])

    async def test_channel_select_defers_before_saving_and_updates_panel(self):
        permissions = SimpleNamespace(view_channel=True, send_messages=True)
        interaction, select = self.make_interaction(permissions)
        self.select._values = select.values
        with patch('aira.discord_app.set_response_channel_id') as save:
            await self.select.callback(interaction)
        interaction.response.defer.assert_awaited_once_with()
        save.assert_called_once_with('987654')
        interaction.edit_original_response.assert_awaited_once()
        interaction.followup.send.assert_not_awaited()

    async def test_channel_select_resolves_app_command_channel_before_permission_check(self):
        permissions = SimpleNamespace(view_channel=True, send_messages=True)
        real_channel = SimpleNamespace(id=987654, permissions_for=lambda member: permissions)
        # This mirrors discord.py AppCommandChannel: it has resolve()/fetch(),
        # but deliberately does not expose permissions_for().
        selected = SimpleNamespace(id=987654, resolve=lambda: real_channel)
        interaction, _ = self.make_interaction(permissions)
        self.select._values = [selected]
        with patch('aira.discord_app.set_response_channel_id') as save:
            await self.select.callback(interaction)
        interaction.response.defer.assert_awaited_once_with()
        save.assert_called_once_with('987654')
        interaction.edit_original_response.assert_awaited_once()

    async def test_channel_select_fetches_channel_when_not_cached(self):
        permissions = SimpleNamespace(view_channel=True, send_messages=True)
        real_channel = SimpleNamespace(id=987654, permissions_for=lambda member: permissions)
        selected = SimpleNamespace(resolve=lambda: None, fetch=AsyncMock(return_value=real_channel), id=987654)
        interaction, _ = self.make_interaction(permissions)
        self.select._values = [selected]
        with patch('aira.discord_app.set_response_channel_id') as save:
            await self.select.callback(interaction)
        selected.fetch.assert_awaited_once()
        save.assert_called_once_with('987654')
        interaction.edit_original_response.assert_awaited_once()

    async def test_channel_select_defers_and_reports_missing_permissions(self):
        permissions = SimpleNamespace(view_channel=True, send_messages=False)
        interaction, select = self.make_interaction(permissions)
        self.select._values = select.values
        with patch('aira.discord_app.set_response_channel_id') as save:
            await self.select.callback(interaction)
        interaction.response.defer.assert_awaited_once_with()
        save.assert_not_called()
        interaction.followup.send.assert_awaited_once()
        interaction.edit_original_response.assert_not_awaited()


class DiscordTests(unittest.TestCase):
    def test_bot_registers_expected_slash_commands(self):
        bot = AiraBot()
        try:
            self.assertEqual([command.name for command in bot.tree.get_commands()], ["aira"])
            self.assertEqual(len(PanelView(bot).children), 5)
            self.assertEqual(bot.liveness.state()["shards"], {0: False})
            self.assertFalse(bot.liveness.state()["ok"])
            with patch.object(bot, "is_ready", return_value=True):
                self.assertEqual(bot.liveness.state()["shards"], {0: True})
                self.assertTrue(bot.liveness.state()["ok"])
        finally:
            asyncio.run(bot.close())



class QueueReactionTests(unittest.IsolatedAsyncioTestCase):
    """A person can see whether their message is waiting or being worked on."""

    async def test_a_queued_message_shows_the_clock_and_then_the_tick(self):
        bot = AiraBot()
        me = SimpleNamespace(id=11)
        message = SimpleNamespace(
            id=77, add_reaction=AsyncMock(), remove_reaction=AsyncMock(),
            channel=MagicMock(spec=discord.TextChannel),
        )
        with patch.object(discord_app, "log"), \
             patch.object(AiraBot, "user", new_callable=PropertyMock, return_value=me):
            await bot._queue_note(message.channel, 77, discord_app.QUEUE_WAITING, message=message)
            await bot._queue_note(message.channel, 77, discord_app.QUEUE_WORKING,
                                  discord_app.QUEUE_WAITING, message=message)
        self.assertEqual(message.add_reaction.await_args_list[0].args, ("⏳",))
        self.assertEqual(message.add_reaction.await_args_list[1].args, ("✅",))
        self.assertEqual(message.remove_reaction.await_args_list[0].args, ("⏳", me))
        await bot.close()

    async def test_a_message_that_vanished_never_stops_the_queue(self):
        bot = AiraBot()
        channel = MagicMock(spec=discord.TextChannel)
        channel.fetch_message = AsyncMock(side_effect=discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "gone"))
        with patch.object(discord_app, "log"):
            await bot._queue_note(channel, 5, discord_app.QUEUE_WAITING)
        channel.fetch_message.assert_awaited_once()
        await bot.close()

    async def test_one_batch_is_answered_at_a_time_in_arrival_order(self):
        bot = AiraBot()
        order: list[str] = []

        async def work(messages):
            order.append("start" + messages[0]["text"])
            await asyncio.sleep(0.02)
            order.append("end" + messages[0]["text"])

        channel = MagicMock(spec=discord.TextChannel)
        first = {"channel_id": "9", "session_key": "group:9", "text": "first",
                 "discord_message_id": "1", "is_bot": False}
        second = {"channel_id": "9", "session_key": "group:9", "text": "second",
                  "discord_message_id": "2", "is_bot": False}
        with patch.object(discord_app, "get_response_channel_id", return_value="9"), \
             patch.object(bot, "get_channel", return_value=channel), \
             patch.object(discord_app.discord, "TextChannel", type(channel)), \
             patch.object(bot, "_process_batch", new=work), \
             patch.object(bot, "_mark_batch", new=AsyncMock()):
            await asyncio.gather(bot._flush([first]), bot._flush([second]))
        self.assertEqual(order, ["startfirst", "endfirst", "startsecond", "endsecond"])
        await bot.close()

    async def test_the_batch_is_marked_before_the_work_starts(self):
        bot = AiraBot()
        seen: list[str] = []

        async def mark(messages, emoji, clear=None):
            seen.append(emoji)

        async def work(messages):
            seen.append("work")

        channel = MagicMock(spec=discord.TextChannel)
        batch = [{"channel_id": "9", "session_key": "group:9", "text": "hi",
                  "discord_message_id": "3", "is_bot": False}]
        with patch.object(discord_app, "get_response_channel_id", return_value="9"), \
             patch.object(bot, "get_channel", return_value=channel), \
             patch.object(discord_app.discord, "TextChannel", type(channel)), \
             patch.object(bot, "_mark_batch", new=mark), \
             patch.object(bot, "_process_batch", new=work):
            await bot._flush(batch)
        self.assertEqual(seen, ["✅", "work"])
        await bot.close()


class BatchingTests(unittest.IsolatedAsyncioTestCase):
    """Messages that pile up are answered together, not one request each."""

    async def test_waiting_batches_ride_along_with_the_one_in_flight(self):
        bot = AiraBot()
        channel = MagicMock(spec=discord.TextChannel)
        seen: list[list[str]] = []

        async def work(messages):
            seen.append([item["text"] for item in messages])

        first = {"channel_id": "9", "session_key": "group:9", "text": "one",
                 "discord_message_id": "1", "is_bot": False}
        second = {"channel_id": "9", "session_key": "group:9", "text": "two",
                  "discord_message_id": "2", "is_bot": False}
        third = {"channel_id": "9", "session_key": "group:9", "text": "three",
                 "discord_message_id": "3", "is_bot": False}
        with patch.object(discord_app, "get_response_channel_id", return_value="9"), \
             patch.object(bot, "get_channel", return_value=channel), \
             patch.object(discord_app.discord, "TextChannel", type(channel)), \
             patch.object(bot, "_mark_batch", new=AsyncMock()), \
             patch.object(bot, "_process_batch", new=work):
            bot.scheduler.push(second)
            bot.scheduler.push(third)
            await bot._flush([first])
        self.assertEqual(seen, [["one", "two", "three"]])
        self.assertEqual(bot.scheduler.pending_count(), 0)
        await bot.close()

    async def test_messages_for_another_channel_are_left_waiting(self):
        bot = AiraBot()
        channel = MagicMock(spec=discord.TextChannel)
        seen: list[list[str]] = []

        async def work(messages):
            seen.append([item["text"] for item in messages])

        mine = {"channel_id": "9", "session_key": "group:9", "text": "here",
                "discord_message_id": "1", "is_bot": False}
        other = {"channel_id": "10", "session_key": "group:10", "text": "elsewhere",
                 "discord_message_id": "2", "is_bot": False}
        with patch.object(discord_app, "get_response_channel_id", return_value="9"), \
             patch.object(bot, "get_channel", return_value=channel), \
             patch.object(discord_app.discord, "TextChannel", type(channel)), \
             patch.object(bot, "_mark_batch", new=AsyncMock()), \
             patch.object(bot, "_process_batch", new=work):
            bot.scheduler.push(other)
            await bot._flush([mine])
        self.assertEqual(seen, [["here"]])
        self.assertEqual(bot.scheduler.pending_count(), 1)
        await bot.close()


class ToolNarratorTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_room_shows_who_runs_which_tool(self):
        channel = MagicMock(spec=discord.TextChannel)
        channel.send = AsyncMock(return_value=SimpleNamespace(edit=AsyncMock()))
        narrator = discord_app.ToolNarrator(channel)
        isla = Character("isla", "Isla", ("Isla",), Path("isla.md"), "UX/UI", True, True)
        bot = AiraBot()
        await narrator.note(isla, 'bash("ls -A")')
        first = channel.send.await_args.kwargs["embed"]
        self.assertEqual(first.title, "🔧 กำลังทำงาน")
        self.assertIn("**Isla**", first.description)
        self.assertIn('`bash("ls -A")`', first.description)
        await narrator.note(isla, 'read_file("aira/pipeline.py")')
        channel.send.return_value.edit.assert_awaited()
        edited = channel.send.return_value.edit.await_args.kwargs["embed"]
        self.assertIn("read_file", edited.description)
        self.assertIn("bash", edited.description)
        await bot.close()


class EmbedStyleTests(unittest.TestCase):
    def test_every_message_uses_the_same_embed(self):
        embed = discord_app.make_embed("ตอบแล้ว")
        self.assertEqual(embed.colour.value, discord_app.EMBED_COLOR)
        self.assertEqual(embed.description, "ตอบแล้ว")
        self.assertIsNotNone(embed.timestamp)

    def test_a_work_log_is_an_embed_with_a_title(self):
        embed = discord_app.make_embed("**Isla** ใช้ `bash(\"ls -A\")`", title="🔧 กำลังทำงาน")
        self.assertEqual(embed.title, "🔧 กำลังทำงาน")
        self.assertEqual(embed.colour.value, discord_app.EMBED_COLOR)


class OwnLineTests(unittest.IsolatedAsyncioTestCase):
    """The bot never answers its own work log."""

    def _message(self, author_id: int, bot: bool, text: str):
        return SimpleNamespace(
            id=900 + author_id, author=SimpleNamespace(id=author_id, bot=bot),
            webhook_id=None, clean_content=text, mentions=[], attachments=[], stickers=[],
            embeds=[], channel=SimpleNamespace(id=1575139598865014854),
            created_at=None, reference=None,
        )

    async def test_the_bots_own_message_is_not_queued(self):
        bot = AiraBot()
        pushed = MagicMock()
        with patch.object(AiraBot, "user", new_callable=PropertyMock,
                          return_value=SimpleNamespace(id=1538596794991382689)), \
             patch.object(discord_app, "get_response_channel_id",
                          return_value="1575139598865014854"), \
             patch.object(bot.scheduler, "push", new=pushed), \
             patch.object(bot.scheduler, "interrupt_other_sessions"):
            await bot.on_message(self._message(1538596794991382689, True,
                                               "🔧 กำลังทำงาน **Isla** ใช้ recent_messages(10)"))
        pushed.assert_not_called()
        await bot.close()

    def test_a_batch_from_a_bot_stays_marked_as_a_bot(self):
        batch = [{"user_id": "1538596794991382689", "user": "Project aira", "text": "log",
                  "timestamp": "2026-01-01T00:00:00Z", "session_key": "group:1",
                  "message_id": "12", "is_bot": True}]
        incoming = discord_app.batch_incoming(batch, "", None)
        self.assertTrue(incoming["is_bot"])

    def test_a_batch_from_a_person_is_not_a_bot(self):
        batch = [{"user_id": "1", "user": "Alice", "text": "hi",
                  "timestamp": "2026-01-01T00:00:00Z", "session_key": "group:1",
                  "message_id": "13", "is_bot": False}]
        self.assertFalse(discord_app.batch_incoming(batch, "", None)["is_bot"])


class BatchPipelineTests(unittest.IsolatedAsyncioTestCase):
    """The whole batch path, so a missing local cannot hide behind a mock."""

    async def test_a_batch_is_answered_and_sent_as_an_embed(self):
        class FakeChannel:
            def __init__(self):
                self.sent = []
                self.send = AsyncMock()

        bot = AiraBot()
        channel = FakeChannel()
        webhook = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=4242)), id=1)
        character = Character("isla", "Isla", ("Isla",), Path("isla.md"), "UX/UI", True, True)
        batch = [{"channel_id": "9", "session_key": "group:9", "text": "ช่วยดูหน่อย",
                  "message_id": "30", "discord_message_id": "30", "timestamp": "2026-01-01T00:00:00Z",
                  "user_id": "1", "user": "Alice", "is_bot": False, "attachments": []}]
        with patch.object(discord_app, "get_response_channel_id", return_value="9"), \
             patch.object(bot, "get_channel", return_value=channel), \
             patch.object(discord_app.discord, "TextChannel", FakeChannel), \
             patch.object(discord_app.discord, "Thread", type(None)), \
             patch.object(discord_app, "prepare_attachments",
                          new=AsyncMock(return_value=SimpleNamespace(summary=""))), \
             patch.object(discord_app, "_save_incoming_message"), \
             patch.object(discord_app, "select_characters",
                          new=AsyncMock(return_value=[character])), \
             patch.object(discord_app, "process_character_reply",
                          new=AsyncMock(return_value={"character": character, "text": "ได้เลย",
                                                      "message_row_id": None})), \
             patch.object(bot, "_character_webhook", new=AsyncMock(return_value=webhook)), \
             patch.object(bot, "_mark_batch", new=AsyncMock()):
            await bot._process_batch(batch)
        webhook.send.assert_awaited_once()
        embed = webhook.send.await_args.kwargs["embed"]
        self.assertEqual(embed.description, "ได้เลย")
        self.assertEqual(embed.colour.value, discord_app.EMBED_COLOR)
        channel.send.assert_not_awaited()
        await bot.close()
