import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord

from aira import discord_app
from aira.characters import Character
from aira.discord_app import AiraBot, PanelView

LILY = Character("lily", "Lily", Path("lily.md"), 0xC7A8E8)


class FakeChannel:
    """A channel that records what was posted and whether typing was shown."""

    def __init__(self, channel_id: int = 9):
        self.id = channel_id
        self.sent: list[dict] = []
        self.active_typing = 0
        self.typing_calls = 0
        self.send = AsyncMock(side_effect=self._send)

    async def _send(self, **kwargs):
        message = SimpleNamespace(id=4242 + len(self.sent),
                                  edit=AsyncMock(), delete=AsyncMock(), **kwargs)
        self.sent.append(kwargs)
        return message

    def typing(self):
        self.typing_calls += 1
        channel = self

        class Typing:
            async def __aenter__(self):
                channel.active_typing += 1
                return self

            async def __aexit__(self, *exc):
                channel.active_typing -= 1
                return False

        return Typing()


class DiscordRowTests(unittest.TestCase):
    """One Discord message becomes one history row, and only when it says something."""

    def _message(self, **overrides):
        author = SimpleNamespace(id=7, bot=False, name="alice", display_name="Alice")
        values = {
            "id": 100, "author": author, "webhook_id": None, "clean_content": "สวัสดี",
            "embeds": [], "attachments": [], "reference": None,
            "created_at": datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc),
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_a_person_is_a_user_row_with_their_discord_id(self):
        row = discord_app._discord_row(self._message(), bot_user_id=1)
        self.assertEqual(row["role"], "user")
        self.assertEqual(row["user_id"], "7")
        self.assertEqual(row["user_name"], "Alice")
        self.assertIsNone(row["character_id"])
        self.assertEqual(row["text"], "สวัสดี")
        self.assertEqual(row["discord_message_id"], "100")

    def test_the_bots_own_message_is_lily_speaking(self):
        message = self._message(
            author=SimpleNamespace(id=1, bot=True, name="Aira", display_name="Aira"),
            clean_content="ได้เลยค่ะ",
        )
        row = discord_app._discord_row(message, bot_user_id=1)
        self.assertEqual(row["role"], "model")
        self.assertIsNone(row["user_id"])
        self.assertEqual(row["user_name"], "Lily")
        self.assertEqual(row["character_id"], "lily")
        self.assertEqual(row["text"], "ได้เลยค่ะ")

    def test_a_leftover_tool_status_line_is_not_lily_speaking(self):
        message = self._message(
            author=SimpleNamespace(id=1, bot=True, name="Aira", display_name="Aira"),
            clean_content='-# 🔧 ลิลลี่กำลังใช้ `web_search("ราคาทองวันนี้")`',
        )
        self.assertIsNone(discord_app._discord_row(message, bot_user_id=1))

    def test_another_bot_or_a_webhook_is_not_part_of_the_room(self):
        other_bot = self._message(author=SimpleNamespace(id=2, bot=True, name="Mee6", display_name="Mee6"))
        webhook = self._message(webhook_id=500)
        self.assertIsNone(discord_app._discord_row(other_bot, bot_user_id=1))
        self.assertIsNone(discord_app._discord_row(webhook, bot_user_id=1))

    def test_a_message_with_nothing_in_it_is_not_a_row(self):
        empty = self._message(clean_content="   ")
        self.assertIsNone(discord_app._discord_row(empty, bot_user_id=1))

    def test_an_attachment_only_message_keeps_its_file_name(self):
        attachment = SimpleNamespace(filename="รูป.png")
        message = self._message(clean_content="", attachments=[attachment])
        row = discord_app._discord_row(message, bot_user_id=1)
        self.assertEqual(row["text"], "(ไม่มีข้อความแนบมา)")
        self.assertEqual(row["file_name"], "รูป.png")

    def test_a_reply_keeps_the_message_it_answers(self):
        message = self._message(reference=SimpleNamespace(message_id=55))
        row = discord_app._discord_row(message, bot_user_id=1)
        self.assertEqual(row["reply_to_message_id"], "55")


class ChannelSelectInteractionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = AiraBot()
        self.view = PanelView(self.bot)
        self.select = next(item for item in self.view.children if isinstance(item, discord.ui.ChannelSelect))
        self.bot.is_owner = lambda user_id: True
        self.bot.panel_content = lambda: "updated"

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


class PanelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = AiraBot()

    async def asyncTearDown(self):
        await self.bot.close()

    def test_the_panel_shows_the_channel_the_key_and_lily(self):
        with patch.object(discord_app, "get_response_channel_id", return_value="9"), \
             patch.object(discord_app, "load_character", return_value=LILY), \
             patch.object(discord_app.config, "gemini_keys", ["key"]), \
             patch.object(discord_app.config, "gemini1_model", "gemini-test"):
            content = self.bot.panel_content()
        self.assertIn("Aira • Control Panel", content)
        self.assertIn("<#9>", content)
        self.assertIn("ตั้งค่าแล้ว", content)
        self.assertIn("gemini-test", content)
        self.assertIn("Lily", content)

    async def test_only_the_owner_opens_the_panel(self):
        self.bot.owner_id = 10
        denied = SimpleNamespace(user=SimpleNamespace(id=11),
                                 response=SimpleNamespace(send_message=AsyncMock()))
        await self.bot.open_admin_panel(denied)
        self.assertIn("เจ้าของ", denied.response.send_message.await_args.args[0])
        self.assertTrue(denied.response.send_message.await_args.kwargs["ephemeral"])

        allowed = SimpleNamespace(user=SimpleNamespace(id=10),
                                  response=SimpleNamespace(send_message=AsyncMock()))
        await self.bot.open_admin_panel(allowed)
        kwargs = allowed.response.send_message.await_args.kwargs
        self.assertIn("Aira • Control Panel", kwargs["content"])
        self.assertNotIn("embed", kwargs)
        self.assertIsInstance(kwargs["view"], PanelView)
        self.assertTrue(kwargs["ephemeral"])


class BatchingTests(unittest.IsolatedAsyncioTestCase):
    """Messages that pile up are answered together, one batch at a time."""

    def _item(self, text, message_id="1", channel_id="9"):
        return {"channel_id": channel_id, "session_key": f"group:{channel_id}", "text": text,
                "message_id": message_id, "discord_message_id": message_id,
                "user_id": "1", "user": "Alice", "attachments": [], "embeds": []}

    async def asyncSetUp(self):
        self.bot = AiraBot()
        self.channel = MagicMock(spec=discord.TextChannel)

    async def asyncTearDown(self):
        await self.bot.close()

    async def test_one_batch_is_answered_at_a_time_in_arrival_order(self):
        order: list[str] = []

        async def work(messages):
            order.append("start" + messages[0]["text"])
            await asyncio.sleep(0.02)
            order.append("end" + messages[0]["text"])

        with patch.object(discord_app, "get_response_channel_id", return_value="9"), \
             patch.object(self.bot, "get_channel", return_value=self.channel), \
             patch.object(self.bot, "_process_batch", new=work):
            await asyncio.gather(self.bot._flush([self._item("first", "1")]),
                                 self.bot._flush([self._item("second", "2")]))
        self.assertEqual(order, ["startfirst", "endfirst", "startsecond", "endsecond"])

    async def test_waiting_messages_ride_along_with_the_one_in_flight(self):
        seen: list[list[str]] = []

        async def work(messages):
            seen.append([item["text"] for item in messages])

        with patch.object(discord_app, "get_response_channel_id", return_value="9"), \
             patch.object(self.bot, "get_channel", return_value=self.channel), \
             patch.object(self.bot, "_process_batch", new=work):
            self.bot.scheduler.push(self._item("two", "2"))
            self.bot.scheduler.push(self._item("three", "3"))
            await self.bot._flush([self._item("one", "1")])
        self.assertEqual(seen, [["one", "two", "three"]])
        self.assertEqual(self.bot.scheduler.pending_count(), 0)

    async def test_messages_for_another_channel_are_left_waiting(self):
        seen: list[list[str]] = []

        async def work(messages):
            seen.append([item["text"] for item in messages])

        with patch.object(discord_app, "get_response_channel_id", return_value="9"), \
             patch.object(self.bot, "get_channel", return_value=self.channel), \
             patch.object(self.bot, "_process_batch", new=work):
            self.bot.scheduler.push(self._item("elsewhere", "2", channel_id="10"))
            await self.bot._flush([self._item("here", "1")])
        self.assertEqual(seen, [["here"]])
        self.assertEqual(self.bot.scheduler.pending_count(), 1)

    async def test_messages_from_another_channel_are_not_processed(self):
        with patch.object(discord_app, "get_response_channel_id", return_value="9"), \
             patch.object(self.bot, "_process_batch", new=AsyncMock()) as work:
            await self.bot._flush([self._item("elsewhere", "2", channel_id="10")])
        work.assert_not_awaited()


class ReplyQuoteTests(unittest.IsolatedAsyncioTestCase):
    """A person using Discord's reply arrow is understood even when the target is old."""

    def _message(self, reference):
        author = SimpleNamespace(id=7, bot=False, name="alice", display_name="Alice")
        return SimpleNamespace(
            id=555, author=author, webhook_id=None, content="แล้วอันนั้นล่ะ",
            clean_content="แล้วอันนั้นล่ะ", attachments=[], stickers=[], embeds=[],
            created_at=datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc),
            channel=SimpleNamespace(id=9, fetch_message=AsyncMock()),
            reference=reference,
        )

    async def _capture(self, bot, message):
        pushed: list[dict] = []
        with patch.object(discord_app, "get_response_channel_id", return_value="9"), \
             patch.object(AiraBot, "user", new_callable=PropertyMock,
                          return_value=SimpleNamespace(id=1)), \
             patch.object(bot.scheduler, "push", side_effect=pushed.append):
            await bot.on_message(message)
        return pushed[0]

    async def test_a_resolved_reply_target_travels_with_the_scheduled_message(self):
        bot = AiraBot()
        target = SimpleNamespace(
            author=SimpleNamespace(id=42, bot=False, display_name="Bob", name="bob"),
            clean_content="ข้อความที่ถูกตอบกลับ", attachments=[])
        reference = SimpleNamespace(message_id=900, resolved=target)
        scheduled = await self._capture(bot, self._message(reference))
        self.assertEqual(scheduled["reply_to_message_id"], "900")
        self.assertEqual(scheduled["reply_quote"],
                         {"message_id": "900", "author": "Bob", "text": "ข้อความที่ถูกตอบกลับ"})
        await bot.close()

    async def test_an_uncached_reply_target_is_fetched_and_read(self):
        bot = AiraBot()
        target = SimpleNamespace(
            author=SimpleNamespace(id=1, bot=True, display_name="Project aira", name="Aira"),
            clean_content="คำตอบเก่าของลิลลี่", attachments=[])
        message = self._message(SimpleNamespace(message_id=901, resolved=None))
        message.channel.fetch_message = AsyncMock(return_value=target)
        scheduled = await self._capture(bot, message)
        message.channel.fetch_message.assert_awaited_once_with(901)
        self.assertEqual(scheduled["reply_quote"]["author"], "Lily")
        self.assertEqual(scheduled["reply_quote"]["text"], "คำตอบเก่าของลิลลี่")
        await bot.close()

    def test_batch_keeps_the_reply_quote_of_the_message_being_answered(self):
        messages = [{"user_id": "1", "user": "Alice", "text": "ต่อ", "timestamp": "t",
                     "session_key": "group:9", "message_id": "30",
                     "reply_to_message_id": "900",
                     "reply_quote": {"author": "Bob", "text": "เก่า"}}]
        batch = discord_app.batch_incoming(messages, "", SimpleNamespace(id=9))
        self.assertEqual(batch["reply_to_message_id"], "900")
        self.assertEqual(batch["reply_quote"], {"author": "Bob", "text": "เก่า"})


class CharacterTurnTests(unittest.IsolatedAsyncioTestCase):
    """Lily answers like a person: typing while she thinks, then one message in her colour."""

    def _turn(self):
        channel = FakeChannel()
        turn = discord_app.CharacterTurn(channel, LILY)
        return turn, channel

    async def test_she_shows_typing_without_posting_anything(self):
        turn, channel = self._turn()
        turn.TYPING_REFRESH_SECONDS = 0.05
        await turn.start()
        await asyncio.sleep(0.01)
        self.assertEqual(channel.typing_calls, 1)
        self.assertEqual(channel.active_typing, 1)
        channel.send.assert_not_awaited()
        await turn.finish("ได้เลยค่ะ")
        self.assertEqual(channel.active_typing, 0)
        channel.send.assert_awaited_once()
        self.assertEqual(channel.send.await_args.kwargs["content"], "ได้เลยค่ะ")

    async def test_the_answer_is_a_plain_text_message(self):
        turn, channel = self._turn()
        await turn.finish("สวัสดีค่ะ")
        kwargs = channel.send.await_args.kwargs
        self.assertEqual(kwargs["content"], "สวัสดีค่ะ")
        self.assertNotIn("embed", kwargs)
        self.assertNotIn("files", kwargs)
        self.assertNotIn("reference", kwargs)

    async def test_a_reply_points_at_the_message_it_answers(self):
        turn, channel = self._turn()
        await turn.finish("สวัสดีค่ะ", reply_to="12345")
        reference = channel.send.await_args.kwargs["reference"]
        self.assertIsInstance(reference, discord.MessageReference)
        self.assertEqual(reference.message_id, 12345)
        self.assertEqual(reference.channel_id, 9)
        self.assertFalse(reference.fail_if_not_exists)

    async def test_the_answer_lands_immediately_no_typing_pause(self):
        import time
        turn, channel = self._turn()
        started = time.monotonic()
        await turn.finish("ก" * 500)
        self.assertLess(time.monotonic() - started, 1.0)
        channel.send.assert_awaited_once()

    async def test_a_frame_image_is_attached_from_her_folder(self):
        turn, channel = self._turn()
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "lily"
            folder.mkdir()
            (folder / "frame.png").write_bytes(b"png-bytes")
            with patch.object(discord_app.config, "images_dir", Path(directory)):
                await turn.finish("ดูนี่ค่ะ", image="images/lily/frame.png")
        kwargs = channel.send.await_args.kwargs
        self.assertEqual(len(kwargs["files"]), 1)
        self.assertEqual(kwargs["content"], "ดูนี่ค่ะ")
        self.assertNotIn("embed", kwargs)

    async def test_a_workspace_file_is_attached(self):
        turn, channel = self._turn()
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "workspace"
            folder.mkdir()
            (folder / "report.html").write_text("<p>hi</p>", encoding="utf-8")
            with patch.object(discord_app, "ROOT", Path(directory)):
                await turn.finish("เสร็จแล้วค่ะ", files=["workspace/report.html"])
        kwargs = channel.send.await_args.kwargs
        self.assertEqual(len(kwargs["files"]), 1)

    async def test_a_missing_image_is_not_attached(self):
        turn, channel = self._turn()
        with patch.object(discord_app.config, "images_dir", Path("/nonexistent")):
            await turn.finish("ดูนี่ค่ะ", image="images/lily/missing.png")
        self.assertNotIn("files", channel.send.await_args.kwargs)

    async def test_a_rate_limited_send_is_retried_and_the_answer_lands(self):
        turn, channel = self._turn()
        refused = discord.HTTPException(
            SimpleNamespace(status=429, reason="Too Many Requests"), "rate limited")
        refused.retry_after = 0
        channel.send.side_effect = [refused, SimpleNamespace(id=77)]
        sent = await turn.finish("ตอบแล้วค่ะ")
        self.assertGreaterEqual(channel.send.await_count, 2)
        self.assertEqual(sent.id, 77)
        self.assertEqual(turn.message.id, 77)

    async def test_a_forbidden_send_is_not_retried(self):
        turn, channel = self._turn()
        refused = discord.HTTPException(
            SimpleNamespace(status=403, reason="Forbidden"), "no permission")
        channel.send.side_effect = refused
        with self.assertRaises(discord.HTTPException):
            await turn.finish("ตอบแล้วค่ะ")
        self.assertEqual(channel.send.await_count, 1)

    async def test_a_silent_turn_leaves_the_room_as_it_was(self):
        turn, channel = self._turn()
        await turn.start()
        await asyncio.sleep(0.01)
        await turn.discard()
        self.assertEqual(channel.active_typing, 0)
        channel.send.assert_not_awaited()

    async def test_a_tool_call_posts_one_small_status_line(self):
        turn, channel = self._turn()
        await turn.note(LILY, 'web_search("ราคาทองวันนี้")')
        channel.send.assert_awaited_once()
        kwargs = channel.send.await_args.kwargs
        self.assertEqual(kwargs["content"],
                         '-# 🔧 ลิลลี่กำลังใช้ `web_search("ราคาทองวันนี้")`')
        # Tool arguments are untrusted text; they must never ping the room.
        self.assertEqual(kwargs["allowed_mentions"].everyone, False)
        self.assertEqual(kwargs["allowed_mentions"].users, False)
        self.assertIsNotNone(turn.status_message)

    async def test_more_tools_edit_the_same_status_line(self):
        turn, channel = self._turn()
        await turn.note(LILY, 'web_search("ราคาทองวันนี้")')
        status = turn.status_message
        await turn.note(LILY, 'curl("https://example.com")')
        channel.send.assert_awaited_once()
        status.edit.assert_awaited_once()
        self.assertEqual(
            status.edit.await_args.kwargs["content"],
            '-# 🔧 ลิลลี่กำลังใช้ `web_search("ราคาทองวันนี้")` · `curl("https://example.com")`')
        self.assertIs(turn.status_message, status)

    async def test_finish_deletes_the_status_line_after_the_answer(self):
        turn, channel = self._turn()
        await turn.note(LILY, 'web_search("ราคาทองวันนี้")')
        status = turn.status_message
        sent = await turn.finish("ทองแท่งขายออก 58,500 ค่ะ")
        status.delete.assert_awaited_once()
        self.assertIsNone(turn.status_message)
        self.assertEqual(sent.content, "ทองแท่งขายออก 58,500 ค่ะ")
        await turn.note(LILY, 'bash("ls")')
        self.assertEqual(turn.lines, ['web_search("ราคาทองวันนี้")'])

    async def test_discard_deletes_the_status_line(self):
        turn, channel = self._turn()
        await turn.note(LILY, 'read_file("aira/pipeline.py")')
        status = turn.status_message
        await turn.discard()
        status.delete.assert_awaited_once()
        self.assertIsNone(turn.status_message)
        channel.send.assert_awaited_once()

    async def test_a_failed_status_post_never_breaks_the_turn(self):
        turn, channel = self._turn()
        refused = discord.HTTPException(
            SimpleNamespace(status=403, reason="Forbidden"), "no permission")
        channel.send.side_effect = [refused, SimpleNamespace(id=99, edit=AsyncMock(),
                                                              delete=AsyncMock())]
        await turn.note(LILY, 'web_search("ราคาทองวันนี้")')
        self.assertIsNone(turn.status_message)
        sent = await turn.finish("ได้เลยค่ะ")
        self.assertEqual(sent.id, 99)

    async def test_a_failed_status_edit_or_delete_never_breaks_the_turn(self):
        turn, channel = self._turn()
        await turn.note(LILY, 'web_search("ราคาทองวันนี้")')
        refused = discord.HTTPException(
            SimpleNamespace(status=500, reason="Server Error"), "boom")
        turn.status_message.edit.side_effect = refused
        turn.status_message.delete.side_effect = refused
        await turn.note(LILY, 'curl("https://example.com")')
        sent = await turn.finish("ได้เลยค่ะ")
        self.assertEqual(sent.content, "ได้เลยค่ะ")

    async def test_another_characters_call_is_ignored(self):
        turn, channel = self._turn()
        other = Character("other", "Other", Path("other.md"))
        await turn.note(other, 'bash("rm -rf /")')
        self.assertEqual(turn.lines, [])


class BatchPipelineTests(unittest.IsolatedAsyncioTestCase):
    """The whole batch path, so a missing local cannot hide behind a mock."""

    def _batch(self):
        return [{"channel_id": "9", "session_key": "group:9", "text": "ช่วยดูหน่อย",
                 "raw_content": "ช่วยดูหน่อย", "message_id": "30", "discord_message_id": "30",
                 "timestamp": "2026-01-01T00:00:00Z", "user_id": "1", "user": "Alice",
                 "attachments": [], "embeds": []}]

    def _patches(self, bot, channel, process, set_id):
        return [
            patch.object(discord_app, "get_response_channel_id", return_value="9"),
            patch.object(bot, "get_channel", return_value=channel),
            patch.object(discord_app.discord, "TextChannel", FakeChannel),
            patch.object(discord_app.discord, "Thread", type(None)),
            patch.object(discord_app, "prepare_attachments",
                         new=AsyncMock(return_value=SimpleNamespace(summary="รูปหนึ่งรูป"))),
            patch.object(discord_app, "_save_incoming_message"),
            patch.object(discord_app, "load_character", return_value=LILY),
            patch.object(discord_app, "process_message", new=process),
            patch.object(discord_app.store, "set_discord_message_id", new=set_id),
        ]

    async def test_a_batch_is_answered_as_one_embed(self):
        bot = AiraBot()
        channel = FakeChannel()
        process = AsyncMock(return_value={
            "text": "ได้เลยค่ะ", "image": "", "files": None, "message_row_id": 77,
        })
        set_id = MagicMock()
        with contextlib_patches(self._patches(bot, channel, process, set_id)):
            await bot._process_batch(self._batch())
        channel.send.assert_awaited_once()
        kwargs = channel.send.await_args.kwargs
        self.assertEqual(kwargs["content"], "ได้เลยค่ะ")
        self.assertNotIn("embed", kwargs)
        self.assertEqual(channel.active_typing, 0)
        set_id.assert_called_once_with(77, "4242")
        await bot.close()

    async def test_a_turn_reads_new_messages_from_its_own_channel(self):
        bot = AiraBot()
        channel = FakeChannel()
        seen: list[str] = []

        async def process(incoming, prepared, **kwargs):
            self.assertNotIn("channel_id", incoming)
            seen.append(kwargs["next_input"]())
            return {"text": "ได้เลยค่ะ", "message_row_id": None}

        patches = self._patches(bot, channel, process, MagicMock()) + [
            patch.object(bot, "_fresh_input", return_value="มีข้อความใหม่"),
        ]
        with contextlib_patches(patches):
            await bot._process_batch(self._batch())
        self.assertEqual(seen, ["มีข้อความใหม่"])
        await bot.close()

    async def test_an_empty_answer_posts_nothing(self):
        bot = AiraBot()
        channel = FakeChannel()
        process = AsyncMock(return_value={"text": "", "message_row_id": None})
        with contextlib_patches(self._patches(bot, channel, process, MagicMock())):
            await bot._process_batch(self._batch())
        channel.send.assert_not_awaited()
        self.assertEqual(channel.active_typing, 0)
        await bot.close()

    async def test_a_delivered_answer_replies_to_the_chosen_message(self):
        bot = AiraBot()
        channel = FakeChannel()
        process = AsyncMock(return_value={
            "text": "ได้เลยค่ะ", "image": "", "files": None, "message_row_id": None,
            "reply_to_message_id": "30",
        })
        with contextlib_patches(self._patches(bot, channel, process, MagicMock())):
            await bot._process_batch(self._batch())
        reference = channel.send.await_args.kwargs["reference"]
        self.assertEqual(reference.message_id, 30)
        self.assertEqual(reference.channel_id, 9)
        await bot.close()

    async def test_a_failed_turn_stops_typing_and_reports_failure(self):
        bot = AiraBot()
        channel = FakeChannel()
        process = AsyncMock(side_effect=RuntimeError("the model went away"))
        with contextlib_patches(self._patches(bot, channel, process, MagicMock())):
            await bot._process_batch(self._batch())
        self.assertEqual(channel.active_typing, 0)
        channel.send.assert_awaited_once()
        self.assertIn("ไม่สำเร็จ", channel.send.await_args.kwargs["content"])
        await bot.close()

    async def test_fresh_input_saves_and_returns_what_arrived_mid_turn(self):
        bot = AiraBot()
        item = {"channel_id": "9", "session_key": "group:9", "text": "ทำไมรันไม่ได้?",
                "user_id": "2", "user": "Bob", "attachments": [], "embeds": [],
                "message_id": "31", "discord_message_id": "31"}
        with patch.object(discord_app, "_save_incoming_message") as save:
            bot.scheduler.push(item)
            text = bot._fresh_input("9")
        save.assert_called_once()
        self.assertIn("Bob", text)
        self.assertIn("ทำไมรันไม่ได้?", text)
        self.assertEqual(bot.scheduler.pending_count(), 0)
        await bot.close()


class HistoryRebuildTests(unittest.IsolatedAsyncioTestCase):
    """A new database still knows the room: history is read back from Discord itself."""

    def _message(self, number, text, bot_own=False, reference=None):
        if bot_own:
            author = SimpleNamespace(id=1, bot=True, name="Aira", display_name="Aira")
            embeds = []
            clean = text
        else:
            author = SimpleNamespace(id=900 + number, bot=False,
                                     name=f"human{number}", display_name=f"Human{number}")
            embeds = []
            clean = text
        return SimpleNamespace(
            id=1000 + number, author=author, webhook_id=None, embeds=embeds,
            clean_content=clean, attachments=[], reference=reference,
            created_at=datetime(2026, 12, 2, 10, number, tzinfo=timezone.utc),
        )

    class FakeHistoryChannel:
        def __init__(self, messages):
            self.id = 42
            self._messages = messages

        def history(self, limit=None):
            messages = self._messages

            async def generator():
                for item in messages:
                    yield item

            return generator()

    async def _run(self, bot, channel, floor=None):
        with patch.object(AiraBot, "user", new_callable=PropertyMock,
                          return_value=SimpleNamespace(id=1)), \
             patch.object(discord_app, "history_floor", return_value=floor), \
             patch.object(discord_app.store, "save_message") as saved, \
             patch.object(discord_app.store, "db") as db:
            db.execute.return_value.fetchall.return_value = []
            count = await bot._backfill_room_history(channel)
        return count, saved

    async def test_the_room_is_read_back_newest_first_and_stored_in_order(self):
        bot = AiraBot()
        channel = self.FakeHistoryChannel([
            self._message(3, "แล้วเจอกันนะคะ", bot_own=True),
            self._message(2, "ไปด้วยกันไหม"),
            self._message(1, "วันนี้วุ่นวายจัง"),
        ])
        count, saved = await self._run(bot, channel)
        self.assertEqual(count, 3)
        texts = [call.args[1] for call in saved.call_args_list]
        self.assertEqual(texts, ["วันนี้วุ่นวายจัง", "ไปด้วยกันไหม", "แล้วเจอกันนะคะ"])
        first = saved.call_args_list[0].args
        self.assertEqual(first[0], "user")
        last = saved.call_args_list[-1].args
        self.assertEqual(last[0], "model")
        self.assertEqual(last[5], "Lily")
        self.assertEqual(last[8], "lily")
        self.assertEqual(saved.call_args_list[-1].kwargs["discord_message_id"], "1003")
        await bot.close()

    async def test_other_bots_and_empty_messages_are_not_history(self):
        bot = AiraBot()
        other_bot = self._message(2, "hello")
        other_bot.author = SimpleNamespace(id=2, bot=True, name="Mee6", display_name="Mee6")
        channel = self.FakeHistoryChannel([
            self._message(3, "จริงเหรอ"),
            self._message(2, "", bot_own=True),
            other_bot,
        ])
        count, saved = await self._run(bot, channel)
        self.assertEqual(count, 1)
        self.assertEqual(saved.call_args.args[1], "จริงเหรอ")
        await bot.close()

    async def test_messages_already_stored_are_not_written_twice(self):
        bot = AiraBot()
        channel = self.FakeHistoryChannel([
            self._message(2, "ข้อความใหม่"),
            self._message(1, "ข้อความเก่า"),
        ])
        with patch.object(AiraBot, "user", new_callable=PropertyMock,
                          return_value=SimpleNamespace(id=1)), \
             patch.object(discord_app, "history_floor", return_value=None), \
             patch.object(discord_app.store, "save_message") as saved, \
             patch.object(discord_app.store, "db") as db:
            db.execute.return_value.fetchall.return_value = [{"discord_message_id": "1001"}]
            count = await bot._backfill_room_history(channel)
        self.assertEqual(count, 1)
        self.assertEqual(saved.call_args.args[1], "ข้อความใหม่")
        await bot.close()

    async def test_a_reply_keeps_the_message_it_answers(self):
        bot = AiraBot()
        channel = self.FakeHistoryChannel([
            self._message(2, "ตอบอันนี้", reference=SimpleNamespace(message_id=777)),
        ])
        count, saved = await self._run(bot, channel)
        self.assertEqual(count, 1)
        self.assertEqual(saved.call_args.kwargs["reply_to_message_id"], "777")
        await bot.close()

    async def test_lines_older_than_the_reset_floor_are_not_brought_back(self):
        bot = AiraBot()
        channel = self.FakeHistoryChannel([
            self._message(4, "หลังรีเซ็ต", bot_own=False),
            self._message(3, "ก่อนรีเซ็ต"),
            self._message(2, "เก่ากว่านั้น"),
        ])
        floor = datetime(2026, 12, 2, 10, 3, 30, tzinfo=timezone.utc)
        count, saved = await self._run(bot, channel, floor=floor)
        self.assertEqual(count, 1)
        self.assertEqual([call.args[1] for call in saved.call_args_list], ["หลังรีเซ็ต"])
        await bot.close()


class contextlib_patches:
    """Start several patches at once and always stop them in reverse order."""

    def __init__(self, patches):
        self.patches = patches

    def __enter__(self):
        for item in self.patches:
            item.start()
        return self

    def __exit__(self, *exc):
        for item in reversed(self.patches):
            item.stop()
        return False
