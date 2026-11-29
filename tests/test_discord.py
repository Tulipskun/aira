import asyncio
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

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


class QuietHoursTests(unittest.IsolatedAsyncioTestCase):
    """The small hours stop the openings only; answering a person is untouched."""

    async def asyncSetUp(self):
        self.bot = AiraBot()

    async def asyncTearDown(self):
        await self.bot.close()

    def at(self, hour: int):
        return datetime(2026, 1, 1, hour, 30, tzinfo=ZoneInfo(discord_app.config.timezone))

    async def test_the_opener_is_held_back_between_two_and_five(self):
        with patch.object(discord_app.config, "idle_chat", True):
            for hour in (2, 3, 4):
                self.assertFalse(self.bot._may_open("group:1", self.at(hour)), hour)
            for hour in (1, 5, 9, 14, 23):
                self.assertTrue(self.bot._may_open("group:1", self.at(hour)), hour)

    async def test_a_turn_in_flight_or_a_queued_message_also_holds_it_back(self):
        self.bot.in_flight = 1
        with patch.object(discord_app.config, "idle_chat", True):
            self.assertFalse(self.bot._may_open("group:1", self.at(14)))
        self.bot.in_flight = 0
        with patch.object(discord_app.config, "idle_chat", True), \
             patch.object(self.bot.scheduler, "has_pending_session", return_value=True):
            self.assertFalse(self.bot._may_open("group:1", self.at(14)))

    async def test_answering_a_person_never_consults_the_small_hours(self):
        source = Path(discord_app.__file__).read_text()
        # One call site, inside the opener gate: the reply path cannot reach it.
        self.assertEqual(source.count("quiet_hours("), 1)
        gate = source[source.index("def _may_open"):source.index("def _idle_deadline")]
        self.assertIn("quiet_hours(now)", gate)
        reply = source[source.index("async def _process_batch"):]
        self.assertNotIn("quiet_hours", reply)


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

    def test_character_replies_wait_for_their_ten_second_beat(self):
        async def run_test():
            import time
            import aira.discord_app as app
            from aira.store import Store

            class Beat(Exception):
                pass

            class FakeChannel:
                pass

            with tempfile.TemporaryDirectory() as directory:
                test_store = Store(Path(directory) / "chat-beat.db")
                bot = AiraBot()
                test_store.save_autonomous_continuation("group:9", "9", {
                    "created_at": time.time(), "batch_id": "batch-1", "hops": 1,
                    "incoming": {"user_id": "1", "user": "Alice", "text": "คุยกัน",
                                 "timestamp": "2026-01-01T00:00:00Z", "session_key": "group:9",
                                 "speakers": [{"user_id": "1", "user": "Alice"}]},
                    "last": {"user_id": "1", "user": "Alice", "channel_id": "9",
                             "message_id": "10", "session_key": "group:9"},
                    "previous": {"character_id": "isla", "character_name": "Isla",
                                 "text": "Isla ตอบ", "next_speaker_id": "rem"},
                    "pending_send": None,
                })
                generated = AsyncMock(return_value={
                    "character": None, "text": "Rem ตอบต่อ", "mood": "", "color": None,
                    "image": "", "rps": None, "next_speaker_id": "",
                })
                send = AsyncMock()
                observed = AsyncMock(side_effect=Beat)
                try:
                    bot.last_ai_turn_at["9"] = time.time()
                    with patch.object(app, "store", test_store), \
                         patch.object(app, "process_character_reply", new=generated), \
                         patch.object(bot, "get_channel", return_value=FakeChannel()), \
                         patch.object(app.discord, "TextChannel", FakeChannel), \
                         patch.object(app.discord, "Thread", FakeChannel), \
                         patch.object(app.live_token_budget, "turn_interval_seconds", return_value=10.0), \
                         patch.object(app.asyncio, "sleep", new=observed):
                        with self.assertRaises(Beat):
                            await bot._run_autonomous_continuation("group:9")
                    observed.assert_awaited()
                    generated.assert_not_awaited()
                    self.assertEqual(test_store.autonomous_continuation_count(), 1)

                    bot.last_ai_turn_at.clear()
                    with patch.object(app, "store", test_store), \
                         patch.object(app, "process_character_reply", new=generated), \
                         patch.object(bot, "get_channel", return_value=FakeChannel()), \
                         patch.object(app.discord, "TextChannel", FakeChannel), \
                         patch.object(app.discord, "Thread", FakeChannel), \
                         patch.object(app.live_token_budget, "turn_interval_seconds", return_value=0.0), \
                         patch.object(app.live_token_budget, "remaining_turns", return_value=6), \
                         patch.object(bot, "_send_character_output", new=send), \
                         patch.object(bot, "_resolve_next_speaker", new=AsyncMock(return_value=None)), \
                         patch.object(app.asyncio, "sleep", new=AsyncMock()):
                        await bot._run_autonomous_continuation("group:9")
                    generated.assert_awaited_once()
                    send.assert_awaited_once()
                    self.assertEqual(test_store.autonomous_continuation_count(), 0)
                finally:
                    await bot.close()
                    test_store.close()

        asyncio.run(run_test())

