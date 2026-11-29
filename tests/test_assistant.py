import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aira import assistant
from aira.store import Store, utc_now


class AssistantHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "assistant.db")
        self.patches = [
            patch.object(assistant, "store", self.store),
            patch.object(assistant, "load_characters", return_value=[
                SimpleNamespace(id="isla", name="Isla"),
                SimpleNamespace(id="gemini-chan", name="Gemini-chan"),
            ]),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.store.close()
        self.temp.cleanup()

    def make_channel(self, messages, calls):
        class FakeChannel:
            id = 424242
            guild = SimpleNamespace(me=SimpleNamespace(id=999))

            def history(self, **kwargs):
                calls.append(kwargs)

                async def generator():
                    for message in messages:
                        yield message

                return generator()

        return FakeChannel()

    def make_message(self, message_id, text, author_id="1", name="Yuuta"):
        return SimpleNamespace(
            id=int(message_id),
            clean_content=text,
            created_at=__import__("datetime").datetime.fromisoformat(
                utc_now().replace("Z", "+00:00")),
            author=SimpleNamespace(id=int(author_id), display_name=name),
        )

    async def test_history_is_read_from_discord_and_kept_once(self):
        session = "group:other"
        self.store.save_message("user", "ข้อความเก่าในฐาน", utc_now(), session, "1", "Yuuta",
                                None, None, None, discord_message_id="1")
        calls = []
        channel = self.make_channel([
            self.make_message("2", "ข้อความใหม่จาก Discord"),
            self.make_message("3", "ตอบกลับจากตัวละคร", author_id="555", name="Rem"),
            self.make_message("4", "ข้อความของบอทเอง", author_id="999", name="Aira"),
        ], calls)

        result = await assistant.run_tool("recent_messages", {"limit": 10}, session, channel)

        self.assertEqual(len(calls), 1)
        self.assertIn("after", calls[0], "only what storage is missing should be fetched")
        self.assertIn("ข้อความใหม่จาก Discord", " ".join(result["messages"]))
        self.assertTrue(self.store.has_message(session, "3"),
                        "a character line from a webhook is kept as context")
        self.assertFalse(self.store.has_message(session, "4"),
                         "the bot's own line is not stored again")

        await assistant.run_tool("recent_messages", {"limit": 10}, session, channel)
        self.assertEqual(self.store.get_history(20, session)[-1]["text"], "ตอบกลับจากตัวละคร")
        self.assertEqual(len(calls), 2, "the second read asks Discord again, storage is unchanged")

    async def test_without_a_channel_she_reads_only_storage(self):
        session = "group:stored"
        self.store.save_message("user", "อยู่ในฐานแล้ว", utc_now(), session, "1", "Yuuta")
        result = await assistant.run_tool("recent_messages", {"limit": 5}, session)
        self.assertEqual(result["messages"], ["Yuuta: อยู่ในฐานแล้ว"])

    async def test_a_channel_that_cannot_be_read_falls_back_to_storage(self):
        session = "group:denied"
        self.store.save_message("user", "ข้อความในฐาน", utc_now(), session, "1", "Yuuta")

        class Forbidden(Exception):
            pass

        class FakeChannel:
            id = 1
            guild = SimpleNamespace(me=SimpleNamespace(id=999))

            def history(self, **kwargs):
                raise Forbidden("missing permission")

        result = await assistant.run_tool("recent_messages", {"limit": 5}, session, FakeChannel())
        self.assertEqual(result["messages"], ["Yuuta: ข้อความในฐาน"])


if __name__ == "__main__":
    unittest.main()
