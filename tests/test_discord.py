import asyncio
import tempfile
import time
import unittest
from datetime import datetime
from datetime import datetime, timezone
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
            self.assertEqual([command.name for command in bot.tree.get_commands()],
                             ["aira"])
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


class CharacterTurnTests(unittest.IsolatedAsyncioTestCase):
    """A turn is one message in the assistant's own name, edited as the work goes."""

    def _turn(self, colour="9B7BE8"):
        channel = MagicMock(spec=discord.TextChannel)
        sent = SimpleNamespace(id=555, edit=AsyncMock())
        webhook = SimpleNamespace(send=AsyncMock(return_value=sent), edit_message=AsyncMock(return_value=sent),
                                  delete_message=AsyncMock())
        isla = Character("isla", "Isla", ("Isla",), Path("isla.md"), "UX/UI", int(colour, 16), True, True)
        turn = discord_app.CharacterTurn(channel, isla, AsyncMock(return_value=webhook))
        return turn, isla, channel, webhook, sent

    async def test_the_turn_says_it_is_thinking_before_any_tool(self):
        turn, isla, channel, webhook, sent = self._turn()
        await turn.start()
        first = webhook.send.await_args.kwargs["embed"]
        self.assertEqual(first.description, discord_app.CharacterTurn.TYPING)
        self.assertEqual(first.colour.value, isla.color)
        await turn.start()
        self.assertEqual(webhook.send.await_count, 1)

    async def test_a_silent_turn_takes_the_placeholder_back(self):
        turn, isla, channel, webhook, sent = self._turn()
        await turn.start()
        await turn.discard()
        webhook.delete_message.assert_awaited_once_with(555)

    async def test_the_work_log_opens_one_message_and_is_edited_after(self):
        turn, isla, channel, webhook, sent = self._turn()
        await turn.note(isla, 'bash("ls -A")')
        first = webhook.send.await_args.kwargs["embed"]
        self.assertEqual(first.title, "🔧 กำลังทำงาน")
        self.assertEqual(first.colour.value, isla.color)
        self.assertIn('`bash("ls -A")`', first.description)
        await turn.note(isla, 'read_file("aira/pipeline.py")')
        edited = webhook.edit_message.await_args
        self.assertEqual(edited.args[0], 555)
        self.assertIn("read_file", edited.kwargs["embed"].description)
        self.assertEqual(webhook.send.await_count, 1)

    async def test_the_answer_replaces_the_log_in_the_same_message(self):
        turn, isla, channel, webhook, sent = self._turn()
        await turn.note(isla, 'bash("ls -A")')
        await turn.finish("ทำเสร็จแล้ว")
        embed = webhook.edit_message.await_args.kwargs["embed"]
        self.assertEqual(embed.description, "ทำเสร็จแล้ว")
        self.assertIsNone(embed.title)
        self.assertEqual(embed.colour.value, isla.color)
        self.assertEqual(webhook.send.await_count, 1)

    async def test_a_turn_without_tools_is_a_single_new_message(self):
        turn, isla, channel, webhook, sent = self._turn()
        await turn.finish("ตอบเลย")
        self.assertEqual(webhook.send.await_args.kwargs["embed"].description, "ตอบเลย")
        webhook.edit_message.assert_not_awaited()

    async def test_another_assistants_call_is_ignored(self):
        turn, isla, channel, webhook, sent = self._turn()
        origami = Character("origami", "Origami", ("Origami",), Path("origami.md"), "review",
                            0xBFC7D1, True, True)
        await turn.note(origami, 'bash("rm -rf /")')
        webhook.send.assert_not_awaited()


class BatchPipelineTests(unittest.IsolatedAsyncioTestCase):
    """The whole batch path, so a missing local cannot hide behind a mock."""

    async def test_a_batch_is_answered_and_sent_as_an_embed(self):
        class FakeChannel:
            def __init__(self):
                self.sent = []
                self.send = AsyncMock()

        bot = AiraBot()
        channel = FakeChannel()
        webhook = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=4242)),
                                  edit_message=AsyncMock(return_value=SimpleNamespace(id=4242)), id=1)
        character = Character("isla", "Isla", ("Isla",), Path("isla.md"), "UX/UI", 0xC7A8E8, True, True)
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
             patch.object(bot, "_continue_character_exchange", new=AsyncMock()) as exchange, \
             patch.object(bot, "_character_webhook", new=AsyncMock(return_value=webhook)), \
             patch.object(discord_app.store, "set_discord_message_id"), \
             patch.object(bot, "_mark_batch", new=AsyncMock()):
            await bot._process_batch(batch)
        webhook.send.assert_awaited_once()
        self.assertEqual(webhook.send.await_args.kwargs["embed"].description,
                         discord_app.CharacterTurn.TYPING)
        embed = webhook.edit_message.await_args.kwargs["embed"]
        self.assertEqual(embed.description, "ได้เลย")
        self.assertEqual(embed.colour.value, character.color)
        channel.send.assert_not_awaited()
        await bot.close()

    async def test_a_turn_reads_new_messages_from_its_own_channel(self):
        """The batch dict need not carry a channel id; the channel the turn speaks in does."""

        class FakeChannel:
            def __init__(self):
                self.id = 9
                self.send = AsyncMock()

        bot = AiraBot()
        channel = FakeChannel()
        webhook = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=7)),
                                  edit_message=AsyncMock(), delete_message=AsyncMock(),
                                  id=1)
        character = Character("isla", "Isla", ("Isla",), Path("isla.md"), "UX/UI", 0xC7A8E8, True, True)
        # The batch rows carry a channel id, but the incoming dict built from them does not —
        # and that dict was the one the turn read from. This is the shape that lost a turn.
        batch = [{"channel_id": "9", "session_key": "group:9", "text": "ช่วยดูหน่อย",
                  "message_id": "30", "discord_message_id": "30", "timestamp": "2026-01-01T00:00:00Z",
                  "user_id": "1", "user": "Alice", "is_bot": False, "attachments": []}]
        seen: list[str] = []

        async def reply(_incoming, _character, _prepared, **_kwargs):
            # No channel id in the incoming dict: reading it used to raise KeyError.
            self.assertNotIn("channel_id", _incoming)
            seen.append(_kwargs["next_input"]())
            return {"character": character, "text": "ได้เลย", "message_row_id": None}

        with patch.object(discord_app, "get_response_channel_id", return_value="9"), \
             patch.object(bot, "get_channel", return_value=channel), \
             patch.object(discord_app.discord, "TextChannel", FakeChannel), \
             patch.object(discord_app.discord, "Thread", type(None)), \
             patch.object(discord_app, "prepare_attachments",
                          new=AsyncMock(return_value=SimpleNamespace(summary=""))), \
             patch.object(discord_app, "_save_incoming_message"), \
             patch.object(discord_app, "select_characters",
                          new=AsyncMock(return_value=[character])), \
             patch.object(discord_app, "process_character_reply", new=reply), \
             patch.object(bot, "_fresh_input", return_value=""), \
             patch.object(bot, "_continue_character_exchange", new=AsyncMock()), \
             patch.object(bot, "_character_webhook", new=AsyncMock(return_value=webhook)), \
             patch.object(discord_app.store, "set_discord_message_id"), \
             patch.object(bot, "_mark_batch", new=AsyncMock()):
            await bot._process_batch(batch)
        self.assertEqual(seen, [""])
        await bot.close()

    async def test_a_failed_turn_takes_its_placeholder_out_of_the_room(self):
        """A turn that dies must not leave "กำลังพิมพ์" hanging under the conversation."""

        class FakeChannel:
            def __init__(self):
                self.send = AsyncMock()

        bot = AiraBot()
        channel = FakeChannel()
        webhook = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=7)),
                                  edit_message=AsyncMock(), delete_message=AsyncMock(),
                                  id=1)
        character = Character("isla", "Isla", ("Isla",), Path("isla.md"), "UX/UI", 0xC7A8E8, True, True)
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
                          new=AsyncMock(side_effect=RuntimeError("the model went away"))), \
             patch.object(bot, "_character_webhook", new=AsyncMock(return_value=webhook)), \
             patch.object(discord_app.store, "set_discord_message_id"), \
             patch.object(bot, "_mark_batch", new=AsyncMock()):
            await bot._process_batch(batch)
        self.assertIn("ไม่สำเร็จ", channel.send.await_args.kwargs["embed"].description)
        webhook.send.assert_awaited_once()
        self.assertEqual(webhook.send.await_args.kwargs["embed"].description,
                         discord_app.CharacterTurn.TYPING)
        webhook.delete_message.assert_awaited_once_with(7)
        await bot.close()


class HistoryRebuildTests(unittest.IsolatedAsyncioTestCase):
    """A new database still knows the room: history is read back from Discord itself."""

    def _message(self, number, text, character=None, bot_own=False):
        author = SimpleNamespace(id=900 + number, name=f"human{number}", display_name=f"Human{number}")
        webhook_id = None
        embeds = []
        if character:
            author = SimpleNamespace(id=1, name=character, display_name=character)
            webhook_id = 500
            embeds = [SimpleNamespace(description=text, title=None)]
        return SimpleNamespace(
            id=1000 + number, author=author, webhook_id=webhook_id, embeds=embeds,
            clean_content="" if character else text, attachments=[], reference=None,
            created_at=datetime(2026, 12, 2, 10, number, tzinfo=timezone.utc),
        )

    class FakeChannel:
        def __init__(self, messages):
            self.id = 42
            self._messages = messages

        def history(self, limit=None):
            messages = self._messages

            async def generator():
                for item in messages:
                    yield item

            return generator()

    async def test_the_room_is_read_back_newest_first_and_stored_in_order(self):
        bot = AiraBot()
        isla = Character("isla", "Isla", ("Isla",), Path("isla.md"))
        channel = self.FakeChannel([
            self._message(3, "แล้วเจอกันนะคะ", character="isla"),
            self._message(2, "ไปด้วยกันไหม", character=None),
            self._message(1, "วันนี้วุ่นวายจัง", character=None),
        ])
        with patch.object(discord_app, "load_characters", return_value=[isla]), \
             patch.object(discord_app.store, "save_message") as saved, \
             patch.object(discord_app.store, "db") as db:
            db.execute.return_value.fetchall.return_value = []
            count = await bot._backfill_room_history(channel)
        self.assertEqual(count, 3)
        texts = [call.args[1] for call in saved.call_args_list]
        self.assertEqual(texts, ["วันนี้วุ่นวายจัง", "ไปด้วยกันไหม", "แล้วเจอกันนะคะ"])
        first = saved.call_args_list[0].args
        self.assertEqual(first[0], "user")
        last = saved.call_args_list[-1].args
        self.assertEqual(last[0], "model")
        self.assertEqual(last[5], "isla")
        await bot.close()

    async def test_the_work_log_and_the_typing_notice_are_not_history(self):
        bot = AiraBot()
        isla = Character("isla", "Isla", ("Isla",), Path("isla.md"))
        typing_notice = self._message(2, discord_app.CharacterTurn.TYPING, character="isla")
        working = self._message(1, "**Isla** ใช้ `read_file`", character="isla")
        working.embeds = [SimpleNamespace(description="**Isla** ใช้ `read_file`", title="🔧 กำลังทำงาน")]
        channel = self.FakeChannel([self._message(3, "จริงเหรอ", character="isla"),
                                    working, typing_notice])
        with patch.object(discord_app, "load_characters", return_value=[isla]), \
             patch.object(discord_app.store, "save_message") as saved, \
             patch.object(discord_app.store, "db") as db:
            db.execute.return_value.fetchall.return_value = []
            count = await bot._backfill_room_history(channel)
        self.assertEqual(count, 1)
        self.assertEqual(saved.call_args.args[1], "จริงเหรอ")
        await bot.close()

    async def test_messages_already_stored_are_not_written_twice(self):
        bot = AiraBot()
        isla = Character("isla", "Isla", ("Isla",), Path("isla.md"))
        channel = self.FakeChannel([self._message(2, "ข้อความใหม่", character=None),
                                    self._message(1, "ข้อความเก่า", character=None)])
        with patch.object(discord_app, "load_characters", return_value=[isla]), \
             patch.object(discord_app.store, "save_message") as saved, \
             patch.object(discord_app.store, "db") as db:
            db.execute.return_value.fetchall.return_value = [{"discord_message_id": "1001"}]
            count = await bot._backfill_room_history(channel)
        self.assertEqual(count, 1)
        self.assertEqual(saved.call_args.args[1], "ข้อความใหม่")
        await bot.close()


class TypingAnimationTests(unittest.IsolatedAsyncioTestCase):
    """The notice moves while the answer is being written."""

    def _turn(self):
        webhook = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(id=11)),
                                  edit_message=AsyncMock(return_value=SimpleNamespace(id=11)),
                                  delete_message=AsyncMock(), id=3)
        character = Character("isla", "Isla", ("Isla",), Path("isla.md"), "UX/UI", 0xC7A8E8, True, True)

        async def factory(_channel, _character):
            return webhook

        turn = discord_app.CharacterTurn(SimpleNamespace(id=1), character, factory)
        return turn, webhook

    async def test_the_notice_walks_through_its_frames(self):
        turn, webhook = self._turn()
        turn.TYPING_SECONDS = 0.01
        await turn.start()
        for _ in range(60):
            if webhook.edit_message.await_count >= 3:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(webhook.send.await_args.kwargs["embed"].description,
                         discord_app.CharacterTurn.TYPING_FRAMES[0])
        frames = [call.kwargs["embed"].description
                  for call in webhook.edit_message.await_args_list]
        self.assertTrue(all(frame.startswith("💬 กำลังพิมพ์") for frame in frames))
        self.assertIn(discord_app.CharacterTurn.TYPING_FRAMES[-1], frames)
        await turn.finish("ตอบแล้ว")
        frames_after_finish = webhook.edit_message.await_count
        await asyncio.sleep(0.05)
        self.assertEqual(webhook.edit_message.await_count, frames_after_finish)

    async def test_a_rate_limited_edit_is_retried_and_the_answer_lands(self):
        turn, webhook = self._turn()
        refused = discord.HTTPException(
            SimpleNamespace(status=429, reason="Too Many Requests"), "rate limited")
        refused.retry_after = 0
        webhook.edit_message.side_effect = [refused, SimpleNamespace(id=11)]
        await turn.start()
        await turn.finish("ตอบแล้ว")
        self.assertGreaterEqual(webhook.edit_message.await_count, 2)
        self.assertEqual(webhook.edit_message.await_args.kwargs["embed"].description, "ตอบแล้ว")

    async def test_a_placeholder_that_is_gone_is_replaced_by_a_new_message(self):
        turn, webhook = self._turn()
        gone = discord.HTTPException(
            SimpleNamespace(status=404, reason="Unknown Message"), "no such message")
        await turn.start()
        webhook.edit_message.side_effect = gone
        webhook.send.return_value = SimpleNamespace(id=12)
        sent = await turn.finish("ตอบแล้ว")
        # The words are not lost: they arrive as their own message and become the turn's.
        self.assertEqual(webhook.send.await_args.kwargs["embed"].description, "ตอบแล้ว")
        self.assertEqual(sent.id, 12)
        self.assertEqual(turn.message.id, 12)

    async def test_a_finished_turn_cannot_be_written_over_by_a_tool_log(self):
        turn, webhook = self._turn()
        await turn.start()
        await turn.finish("ตอบแล้ว")
        edits = webhook.edit_message.await_count
        await turn.note(turn.character, "read_file")
        self.assertEqual(webhook.edit_message.await_count, edits)

    async def test_a_tool_call_stops_the_animation_and_the_log_takes_over(self):
        turn, webhook = self._turn()
        turn.TYPING_SECONDS = 0.01
        await turn.start()
        await turn.note(turn.character, "read_file")
        await asyncio.sleep(0.05)
        count = webhook.edit_message.await_count
        await asyncio.sleep(0.05)
        self.assertEqual(webhook.edit_message.await_count, count)
        self.assertIn("read_file", webhook.edit_message.await_args.kwargs["embed"].description)
        await turn.finish("ตอบแล้ว")


class ExchangeRepeatTests(unittest.IsolatedAsyncioTestCase):
    """An exchange that has nothing new to say stops instead of praising itself."""

    async def test_the_exchange_stops_when_turns_repeat_each_other(self):
        bot = AiraBot()
        channel = MagicMock(spec=discord.TextChannel)
        cast = [Character(value, value.title(), (value.title(),), Path(f"{value}.md"))
                for value in ("isla", "rem", "origami")]
        same = "ยินดีต้อนรับเสมอค่ะ ฉันจะตั้งใจชงชาให้อย่างดีที่สุด"

        class FakeTurn:
            def __init__(self, *_args, **_kwargs): pass
            async def start(self): pass
            async def note(self, *_args, **_kwargs): pass
            async def discard(self): pass

        async def generate(*_args, **_kwargs):
            return {"text": same}

        decisions = [{"speaker": cast[1], "reason": "คุยต่อ"},
                     {"speaker": cast[2], "reason": "คุยต่อ"},
                     {"speaker": cast[1], "reason": "คุยต่อ"},
                     {"speaker": cast[2], "reason": "คุยต่อ"}]
        with patch.object(discord_app, "load_characters", return_value=cast), \
             patch.object(discord_app, "_orchestrator_history", return_value=[]), \
             patch.object(discord_app, "orchestrate_speaker",
                          new=AsyncMock(side_effect=decisions)) as orchestrate, \
             patch.object(discord_app, "CharacterTurn", FakeTurn), \
             patch.object(discord_app, "process_character_reply", new=AsyncMock(side_effect=generate)), \
             patch.object(bot, "_deliver_turn", new=AsyncMock()) as deliver:
            await bot._continue_character_exchange(
                channel, cast[0], {"text": same}, "group:9")
        self.assertLessEqual(deliver.await_count, 2)
        self.assertLess(orchestrate.await_count, 4)
        await bot.close()


class OpeningSceneTests(unittest.IsolatedAsyncioTestCase):
    """A quiet room is restarted by a scene the playwright invents, not by a judge."""

    async def test_the_playwright_writes_a_scene_and_the_character_plays_it(self):
        bot = AiraBot()
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 9
        isla = Character("isla", "Isla", ("Isla",), Path("isla.md"))
        scene = {"topic": "ใครทำกาต้มน้ำเสีย", "tone": "ขบขัน",
                 "beats": ["ไอส์ลาถือกาต้มน้ำที่ไม่มีน้ำ"]}

        class FakeTurn:
            def __init__(self, *_args, **_kwargs): pass
            async def start(self): pass
            async def note(self, *_args, **_kwargs): pass
            async def discard(self): pass

        delivered = {}

        async def deliver(_channel, character, _turn, response, _last, _batch):
            delivered["character"] = character.id
            delivered["text"] = response["text"]
            return SimpleNamespace(id=77)

        async def reply(message, character, *_args, **_kwargs):
            delivered["scene"] = message.get("scene")
            return {"text": "กาต้มน้ำไม่มีน้ำแล้วค่ะ"}

        with patch.object(discord_app, "load_characters", return_value=[isla]), \
             patch.object(discord_app, "room_history", return_value=[]), \
             patch.object(discord_app.store, "scenes_today", return_value=[]), \
             patch.object(discord_app.store, "save_scene"), \
             patch.object(discord_app, "orchestrate_scene", new=AsyncMock(
                 return_value={"speaker": isla, "scene": scene})) as playwright, \
             patch.object(discord_app, "CharacterTurn", FakeTurn), \
             patch.object(discord_app, "process_character_reply", new=AsyncMock(side_effect=reply)), \
             patch.object(bot, "_deliver_turn", new=AsyncMock(side_effect=deliver)), \
             patch.object(bot, "_opening_exchange", new=AsyncMock()) as exchange:
            await bot._try_opening(channel, quiet_minutes=17.0)

        playwright.assert_awaited_once()
        self.assertEqual(delivered["scene"], scene)
        self.assertEqual(delivered["character"], "isla")
        exchange.assert_awaited_once()
        await bot.close()

    async def test_no_scene_means_no_opening(self):
        bot = AiraBot()
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 9
        isla = Character("isla", "Isla", ("Isla",), Path("isla.md"))

        class FakeTurn:
            def __init__(self, *_args, **_kwargs): pass
            async def start(self): pass
            async def note(self, *_args, **_kwargs): pass
            async def discard(self): pass

        with patch.object(discord_app, "load_characters", return_value=[isla]), \
             patch.object(discord_app, "room_history", return_value=[]), \
             patch.object(discord_app, "orchestrate_scene",
                          new=AsyncMock(side_effect=RuntimeError("the playwright went away"))), \
             patch.object(discord_app, "CharacterTurn", FakeTurn), \
             patch.object(discord_app, "process_character_reply", new=AsyncMock()) as reply:
            await bot._try_opening(channel, quiet_minutes=17.0)
        reply.assert_not_awaited()
        await bot.close()


class CharacterExchangeTests(unittest.IsolatedAsyncioTestCase):
    """The AI orchestrator controls every continuation, without a fixed turn ceiling."""

    async def test_orchestrator_controls_more_than_four_consecutive_turns(self):
        bot = AiraBot()
        channel = MagicMock(spec=discord.TextChannel)
        cast = [
            Character(value, value.title(), (value.title(),), Path(f"{value}.md"))
            for value in ("isla", "rem", "origami", "bocchi", "nova", "hitori", "gemini-chan")
        ]
        decisions = [
            {"speaker": item, "reason": "ยังมีประเด็นให้ตอบ"}
            for item in cast[1:]
        ] + [{"speaker": None, "reason": "บทสนทนาจบแล้ว"}]

        class FakeTurn:
            def __init__(self, *_args, **_kwargs): pass
            async def start(self): pass
            async def note(self, *_args, **_kwargs): pass
            async def discard(self): pass

        lines = iter(["หนึ่ง", "สอง", "สาม", "สี่", "ห้า", "หก"])

        async def generate(*_args, **_kwargs):
            # Each turn says something new: a repeated line would end the exchange by design.
            return {"text": next(lines, "จบ")}

        with patch.object(discord_app, "load_characters", return_value=cast), \
             patch.object(discord_app, "_orchestrator_history", return_value=[]), \
             patch.object(discord_app, "orchestrate_speaker",
                          new=AsyncMock(side_effect=decisions)) as orchestrate, \
             patch.object(discord_app, "CharacterTurn", FakeTurn), \
             patch.object(discord_app, "BURST_TURNS", (7,)), \
             patch.object(discord_app, "process_character_reply",
                          new=AsyncMock(side_effect=generate)) as process, \
             patch.object(bot, "_deliver_turn", new=AsyncMock()) as deliver:
            result = await bot._continue_character_exchange(
                channel, cast[0], {"text": "ข้อความเริ่มต้น"}, "group:9", batch_id="m1")

        self.assertIsNone(result)
        self.assertEqual(orchestrate.await_count, 7)
        self.assertEqual(process.await_count, 6)
        self.assertEqual(deliver.await_count, 6)
        self.assertEqual(
            [call.kwargs["previous_speaker_id"] for call in orchestrate.await_args_list],
            [item.id for item in cast],
        )
        await bot.close()

    async def test_a_burst_stops_when_its_drawn_length_is_spent(self):
        """The cast talks among themselves for a moment, then the room waits for a person."""
        bot = AiraBot()
        channel = MagicMock(spec=discord.TextChannel)
        isla = Character("isla", "Isla", ("Isla",), Path("isla.md"))
        rem = Character("rem", "Rem", ("Rem",), Path("rem.md"))

        class FakeTurn:
            def __init__(self, *_args, **_kwargs): pass
            async def start(self): pass
            async def note(self, *_args, **_kwargs): pass
            async def discard(self): pass

        async def generate(*_args, **_kwargs):
            return {"text": f"บทพูดที่ {time.monotonic_ns()}"}

        with patch.object(discord_app, "load_characters", return_value=[isla, rem]), \
             patch.object(discord_app, "_orchestrator_history", return_value=[]), \
             patch.object(discord_app, "orchestrate_speaker",
                          new=AsyncMock(return_value={"speaker": rem, "reason": "คุยต่อ"})), \
             patch.object(discord_app, "CharacterTurn", FakeTurn), \
             patch.object(discord_app, "BURST_TURNS", (2,)), \
             patch.object(discord_app, "process_character_reply",
                          new=AsyncMock(side_effect=generate)) as process, \
             patch.object(bot, "_deliver_turn", new=AsyncMock()) as deliver:
            await bot._continue_character_exchange(
                channel, isla, {"text": "เริ่ม"}, "group:9", batch_id="m1")
        self.assertEqual(process.await_count, 2)
        self.assertEqual(deliver.await_count, 2)
        await bot.close()

    async def test_orchestrator_can_end_a_conversation_without_character_handoff_fields(self):
        bot = AiraBot()
        channel = MagicMock(spec=discord.TextChannel)
        isla = Character("isla", "Isla", ("Isla",), Path("isla.md"))
        with patch.object(discord_app, "load_characters", return_value=[isla]), \
             patch.object(discord_app, "_orchestrator_history", return_value=[]), \
             patch.object(discord_app, "orchestrate_speaker", new=AsyncMock(
                 return_value={"speaker": None, "reason": "ไม่มีอะไรต้องพูดต่อ",
                               "unused_placeholder": ""})) as orchestrate, \
             patch.object(discord_app, "process_character_reply", new=AsyncMock()) as process:
            await bot._continue_character_exchange(
                channel, isla, {"text": "จบบทสนทนา"}, "group:9")
        orchestrate.assert_awaited_once()
        process.assert_not_awaited()
        await bot.close()

    async def test_new_human_activity_during_orchestration_prevents_the_selected_turn(self):
        bot = AiraBot()
        channel = MagicMock(spec=discord.TextChannel)
        isla = Character("isla", "Isla", ("Isla",), Path("isla.md"))
        pending = False

        async def decide(*_args, **_kwargs):
            nonlocal pending
            pending = True
            return {"speaker": isla, "reason": "picked"}

        with patch.object(discord_app, "load_characters", return_value=[isla]), \
             patch.object(discord_app, "_orchestrator_history", return_value=[]), \
             patch.object(discord_app, "orchestrate_speaker", new=AsyncMock(side_effect=decide)), \
             patch.object(discord_app, "process_character_reply", new=AsyncMock()) as process:
            await bot._continue_character_exchange(
                channel, isla, {"text": "ก่อนมีข้อความใหม่"}, "group:9",
                should_stop=lambda: pending)
        process.assert_not_awaited()
        await bot.close()
    async def test_new_human_activity_interrupts_before_another_orchestration_call(self):
        bot = AiraBot()
        channel = MagicMock(spec=discord.TextChannel)
        isla = Character("isla", "Isla", ("Isla",), Path("isla.md"))
        with patch.object(discord_app, "load_characters", return_value=[isla]), \
             patch.object(discord_app, "orchestrate_speaker", new=AsyncMock()) as orchestrate:
            await bot._continue_character_exchange(
                channel, isla, {"text": "มีข้อความใหม่"}, "group:9",
                should_stop=lambda: True)
        orchestrate.assert_not_awaited()
        await bot.close()

class AvatarTests(unittest.IsolatedAsyncioTestCase):
    """Each character shows its own face on its webhook."""

    async def test_the_webhook_takes_the_character_avatar(self):
        bot = AiraBot()
        parent = MagicMock(spec=discord.TextChannel)
        parent.id = 5
        parent.guild.me = SimpleNamespace(id=1)
        parent.permissions_for = MagicMock(return_value=SimpleNamespace(manage_webhooks=True))
        webhook = SimpleNamespace(id=9, send=AsyncMock(), edit_message=AsyncMock(),
                                  edit=AsyncMock(return_value=SimpleNamespace(id=9)))
        parent.webhooks = AsyncMock(return_value=[])
        parent.create_webhook = AsyncMock(return_value=webhook)
        character = Character("isla", "Isla", ("Isla",), Path("isla.md"), "UX", 0xC7A8E8,
                              "https://example.test/isla/isla_calm_03.jpg", True, True)
        response = SimpleNamespace(status=200, headers={"Content-Type": "image/jpeg"},
                                   read=AsyncMock(return_value=b"jpeg-bytes"),
                                   raise_for_status=MagicMock())

        class ResponseContext:
            async def __aenter__(self_inner):
                return response

            async def __aexit__(self_inner, *_exc):
                return False

        session = SimpleNamespace(get=MagicMock(return_value=ResponseContext()))
        class SessionContext:
            async def __aenter__(self_inner):
                return session

            async def __aexit__(self_inner, *_exc):
                return False

        session_context = SessionContext()
        with patch.object(discord_app.aiohttp, "ClientSession",
                          MagicMock(return_value=session_context)), \
             patch.object(discord_app, "CHARACTER_WEBHOOKS", {}), \
             patch.object(discord_app, "CHARACTER_WEBHOOK_AVATARS", set()), \
             patch.object(AiraBot, "user", new_callable=PropertyMock,
                          return_value=SimpleNamespace(id=1)):
            result = await bot._character_webhook(parent, character)
        webhook.edit.assert_awaited_once()
        self.assertEqual(webhook.edit.await_args.kwargs["avatar"], b"jpeg-bytes")
        self.assertEqual(result.id, 9)
        await bot.close()


class QuietMeasureTests(unittest.IsolatedAsyncioTestCase):
    """Silence is measured from the room, not from when the process started."""

    async def test_a_restart_does_not_reset_the_silence(self):
        import tempfile
        import time
        from datetime import timedelta, timezone
        from pathlib import Path
        from aira.store import Store

        bot = AiraBot()
        bot.last_turn_at = time.time()          # just booted
        with tempfile.TemporaryDirectory() as directory:
            test_store = Store(Path(directory) / "quiet.db")
            old = (datetime.now(timezone.utc) - timedelta(minutes=28)).isoformat()
            test_store.save_message("user", "ข้อความล่าสุด", old, "group:123", "1", "Alice")
            with patch.object(discord_app, "store", test_store):
                minutes = bot._quiet_minutes("123")
        self.assertGreaterEqual(minutes, 27)
        test_store.close()
        await bot.close()

    async def test_an_empty_room_falls_back_to_the_process_clock(self):
        import tempfile
        import time
        from pathlib import Path
        from aira.store import Store

        bot = AiraBot()
        bot.last_turn_at = time.time() - 15 * 60
        with tempfile.TemporaryDirectory() as directory:
            test_store = Store(Path(directory) / "quiet2.db")
            with patch.object(discord_app, "store", test_store):
                minutes = bot._quiet_minutes("123")
        self.assertGreaterEqual(minutes, 14)
        test_store.close()
        await bot.close()
