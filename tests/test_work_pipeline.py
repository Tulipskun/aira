import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aira import assistant_pipeline as pipeline
from aira.characters import Character
from aira.store import Store, utc_now


def team():
    return [
        Character("gemini-chan", "Gemini-chan", ("Gemini-chan",), Path("gemini-chan.md"),
                  "เขียนโค้ดหลักของโปรเจกต์", 0x9B7BE8, True, True),
        Character("isla", "Isla", ("Isla",), Path("isla.md"),
                  "ดูแล UX/UI และสิ่งที่ผู้ใช้เห็น", 0xC7A8E8, True, True),
        Character("origami", "Origami", ("Origami",), Path("origami.md"),
                  "รีวิวโค้ดและตรวจความปลอดภัย", 0xBFC7D1, True, True),
    ]





class AssistantTurnTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "turns.db")
        self.patches = [patch.object(pipeline, "store", self.store),
                        patch.object(pipeline.gemini, "describe_emotion",
                                     new=AsyncMock(return_value={"mood": "", "color": None, "image": ""}))]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.store.close()
        self.temp.cleanup()

    async def test_an_answer_is_stored_in_the_room(self):
        character = team()[0]
        with patch("aira.assistant.respond", new=AsyncMock(return_value="เทสต์ผ่านแล้ว 185 ตัว")):
            response = await pipeline.process_assistant_turn(
                {"text": "รันเทสต์ให้หน่อย", "session_key": "group:1",
                 "user_id": "1", "user": "Alice"}, character)
        self.assertEqual(response["text"], "เทสต์ผ่านแล้ว 185 ตัว")
        rows = self.store.get_history(10, "group:1")
        self.assertEqual(rows[-1]["text"], "เทสต์ผ่านแล้ว 185 ตัว")
        self.assertEqual(rows[-1]["character_id"], "gemini-chan")

    async def test_the_answer_carries_the_mood_the_emotion_model_read(self):
        with patch("aira.assistant.respond", new=AsyncMock(return_value="ok")), \
             patch.object(pipeline.gemini, "describe_emotion",
                          new=AsyncMock(return_value={"mood": "พอใจ", "color": 0x9B7BE8,
                                                      "image": "gemini-chan_02.png"})):
            response = await pipeline.process_assistant_turn(
                {"text": "hi", "session_key": "group:1", "user_id": "1", "user": "Alice"}, team()[2])
        self.assertEqual(response["text"], "ok")
        self.assertEqual(response["mood"], "พอใจ")
        self.assertEqual(response["color"], 0x9B7BE8)
        self.assertEqual(response["image"], "gemini-chan_02.png")

    async def test_only_a_short_tail_reaches_the_assistant(self):
        character = team()[0]
        for index in range(16):
            self.store.save_message("user", f"เรื่องเก่า {index}", utc_now(), "group:1", "2", "Bob")
        with patch("aira.assistant.respond", new=AsyncMock(return_value="ทำแล้ว")) as responder:
            await pipeline.process_assistant_turn(
                {"text": "รันเทสต์ให้หน่อย", "session_key": "group:1",
                 "user_id": "1", "user": "Alice"}, character)
        question = responder.await_args.args[0]
        self.assertIn("รันเทสต์ให้หน่อย", question)
        self.assertIn("เรื่องเก่า 5", question)
        self.assertNotIn("เรื่องเก่า 0", question)

    async def test_a_failing_answer_leaves_the_room_silent(self):
        with patch("aira.assistant.respond", new=AsyncMock(side_effect=RuntimeError("live down"))):
            response = await pipeline.process_assistant_turn(
                {"text": "hi", "session_key": "group:1", "user_id": "1", "user": "Alice"}, team()[1])
        self.assertEqual(response["text"], "")


class QuestionTests(unittest.TestCase):
    """The assistant is asked for the work, not handed the whole room to read."""

    def test_the_question_is_the_request(self):
        question = pipeline.build_question({"text": "แก้บั๊กคิวข้อความให้หน่อย", "user": "Alice"})
        self.assertIn("คำขอจาก Alice", question)
        self.assertIn("แก้บั๊กคิวข้อความให้หน่อย", question)
        self.assertNotIn("บทสนทนาที่คนในห้องพิมพ์ไว้", question)

    def test_a_request_that_answers_a_line_carries_that_line(self):
        question = pipeline.build_question({
            "text": "อันนี้หมายถึงอะไร", "user": "Alice",
            "reply_target": {"user_name": "Bob", "text": "ลบ idle ออก"},
        })
        self.assertIn('"ลบ idle ออก"', question)
        self.assertIn("Bob", question)

    def test_a_batch_from_several_people_names_them(self):
        question = pipeline.build_question({
            "text": "ช่วยดูหน่อย", "user": "Alice",
            "speakers": [{"user": "Alice"}, {"user": "Bob"}],
        })
        self.assertIn("Alice", question)
        self.assertIn("Bob", question)

    def test_a_short_tail_of_the_room_rides_along(self):
        question = pipeline.build_question({
            "text": "ต่อจากเมื่อกี้", "user": "Alice",
            "recent_lines": ["Isla: ตั้งค่าเสร็จแล้ว", "Bob: โอเค"],
        })
        self.assertIn("Isla: ตั้งค่าเสร็จแล้ว", question)
        self.assertIn("Bob: โอเค", question)

    def test_no_tail_no_section(self):
        question = pipeline.build_question({"text": "เริ่มใหม่", "user": "Alice"})
        self.assertNotIn("บทสนทนาก่อนหน้า", question)

    def test_an_attached_file_is_named(self):
        question = pipeline.build_question({
            "text": "อ่านไฟล์นี้", "user": "Alice", "media_summary": "notes.txt [text]",
        })
        self.assertIn("notes.txt", question)


class PhaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "phase.db")
        self.patches = [patch.object(pipeline, "store", self.store)]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in self.patches:
            item.stop()
        self.store.close()
        self.temp.cleanup()

    def test_project_notes_are_available_as_context(self):
        self.store.add_project_note("n1", "aira", "รันเทสต์ด้วย .venv/bin/python", utc_now())
        question = pipeline.build_question({
            "text": "ต่อเลย", "user": "Alice",
            "project_notes": self.store.project_notes("aira"),
        })
        self.assertIn("รันเทสต์ด้วย .venv/bin/python", question)
