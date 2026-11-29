import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aira import pipeline
from aira.characters import Character
from aira.store import Store, utc_now


def team():
    return [
        Character("gemini-chan", "Gemini-chan", ("Gemini-chan",), Path("gemini-chan.md"),
                  "เขียนโค้ดหลักของโปรเจกต์", True, True),
        Character("isla", "Isla", ("Isla",), Path("isla.md"),
                  "ดูแล UX/UI และสิ่งที่ผู้ใช้เห็น", True, True),
        Character("origami", "Origami", ("Origami",), Path("origami.md"),
                  "รีวิวโค้ดและตรวจความปลอดภัย", True, True),
    ]


class SelectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "pipeline.db")
        self.patches = [
            patch.object(pipeline, "store", self.store),
            patch.object(pipeline, "load_characters", return_value=team()),
            patch.object(pipeline, "room_history", return_value=[]),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.store.close()
        self.temp.cleanup()

    async def test_a_line_that_names_one_assistant_reaches_that_one(self):
        with patch.object(pipeline, "decide_addressed", new=AsyncMock(return_value="isla")) as picker:
            selected = await pipeline.select_characters({
                "text": "ปุ่มนี้ควรอยู่ตรงไหน", "session_key": "group:1",
                "user_id": "alice", "user": "Alice",
            })
        self.assertEqual([item.id for item in selected], ["isla"])
        self.assertIn("isla", picker.await_args.args[1])

    async def test_a_general_request_is_routed_by_the_role_each_one_carries(self):
        with patch.object(pipeline, "decide_addressed", new=AsyncMock(return_value="none")), \
             patch.object(pipeline, "decide_speaker", new=AsyncMock(return_value="origami")) as chooser:
            selected = await pipeline.select_characters({
                "text": "ช่วยรีวิว diff นี้หน่อย", "session_key": "group:1",
                "user_id": "alice", "user": "Alice",
            })
        self.assertEqual([item.id for item in selected], ["origami"])
        profiles = chooser.await_args.args[1]
        self.assertIn("รีวิว", profiles["origami"])

    async def test_nobody_is_left_unanswered_when_the_choice_returns_nothing(self):
        with patch.object(pipeline, "decide_addressed", new=AsyncMock(return_value="none")), \
             patch.object(pipeline, "decide_speaker", new=AsyncMock(return_value="")):
            selected = await pipeline.select_characters({
                "text": "หืม", "session_key": "group:1", "user_id": "alice", "user": "Alice",
            })
        self.assertEqual(len(selected), 1)

    async def test_a_choice_that_names_an_unknown_id_still_answers_somebody(self):
        with patch.object(pipeline, "decide_addressed", new=AsyncMock(return_value="none")), \
             patch.object(pipeline, "decide_speaker", new=AsyncMock(return_value="rem")):
            selected = await pipeline.select_characters({
                "text": "ทำอะไรอยู่", "session_key": "group:1", "user_id": "alice", "user": "Alice",
            })
        self.assertEqual([item.id for item in selected], ["gemini-chan"])

    async def test_another_bots_message_is_not_answered(self):
        selected = await pipeline.select_characters({
            "text": "มีใครอยู่ไหม", "session_key": "group:1", "user_id": "bot", "user": "Bot",
            "is_bot": True,
        })
        self.assertEqual(selected, [])

    async def test_a_failing_addressed_decision_falls_back_to_the_role_choice(self):
        with patch.object(pipeline, "decide_addressed", new=AsyncMock(side_effect=RuntimeError("x"))), \
             patch.object(pipeline, "decide_speaker", new=AsyncMock(return_value="gemini-chan")):
            selected = await pipeline.select_characters({
                "text": "เขียนเทสต์ให้หน่อย", "session_key": "group:1",
                "user_id": "alice", "user": "Alice",
            })
        self.assertEqual([item.id for item in selected], ["gemini-chan"])


class HandoffTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.patches = [
            patch.object(pipeline, "load_characters", return_value=team()),
            patch.object(pipeline, "room_history", return_value=[]),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()

    async def test_work_passes_to_another_role_when_the_model_says_so(self):
        scores = {"isla": 0.1, "origami": 0.9}
        with patch.object(pipeline, "decide_speakers", new=AsyncMock(return_value=scores)):
            nxt = await pipeline.decide_next_speaker(team()[0], "เขียนเสร็จแล้ว", "group:1")
        self.assertEqual(nxt.id, "origami")

    async def test_the_exchange_ends_when_no_role_is_wanted(self):
        with patch.object(pipeline, "decide_speakers", new=AsyncMock(return_value={"isla": 0.1, "origami": 0.2})):
            nxt = await pipeline.decide_next_speaker(team()[0], "เสร็จแล้ว", "group:1")
        self.assertIsNone(nxt)

    async def test_a_turn_from_another_assistant_is_not_answered(self):
        character = team()[0]
        response = await pipeline.process_assistant_turn(
            {"text": "ต่อเลย", "session_key": "group:1", "user_id": "1",
             "character_turn": True}, character)
        self.assertEqual(response["text"], "")

    async def test_an_idle_opener_is_not_answered(self):
        response = await pipeline.process_assistant_turn(
            {"text": "ห้องเงียบจัง", "session_key": "group:1", "user_id": "1",
             "ambient": True}, team()[1])
        self.assertEqual(response["text"], "")


class AssistantTurnTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "turns.db")
        self.patches = [patch.object(pipeline, "store", self.store)]
        for item in self.patches:
            item.start()

    async def tearDown(self):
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

    async def test_the_answer_says_nothing_about_mood_or_pictures(self):
        with patch("aira.assistant.respond", new=AsyncMock(return_value="ok")):
            response = await pipeline.process_assistant_turn(
                {"text": "hi", "session_key": "group:1", "user_id": "1", "user": "Alice"}, team()[2])
        self.assertEqual(response["text"], "ok")
        for key in ("mood", "color", "image", "rps"):
            self.assertNotIn(key, response)

    async def test_a_failing_answer_leaves_the_room_silent(self):
        with patch("aira.assistant.respond", new=AsyncMock(side_effect=RuntimeError("live down"))):
            response = await pipeline.process_assistant_turn(
                {"text": "hi", "session_key": "group:1", "user_id": "1", "user": "Alice"}, team()[1])
        self.assertEqual(response["text"], "")


class RoomWindowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "window.db")
        self.patch = patch.object(pipeline, "store", self.store)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.store.close()
        self.temp.cleanup()

    def test_the_room_is_read_back_to_a_token_window(self):
        for index in range(40):
            self.store.save_message("user", f"ข้อความยาว {index} " * 40, utc_now(),
                                    "group:9", "1", "Alice")
        window = pipeline.room_history("group:9", token_budget=1500)
        self.assertLess(len(window), 40)
        self.assertEqual(window[-1]["text"], "ข้อความยาว 39 " * 40)
        self.assertEqual(len(pipeline.room_history("group:9", token_budget=None)), 40)

    def test_the_transcript_marks_a_line_nobody_answered(self):
        self.store.save_message("user", "ช่วยดูหน่อย", utc_now(), "group:9", "1", "Alice")
        lines, unanswered, _ = pipeline._transcript_with_replies(
            self.store.get_history(10, "group:9"), {"gemini-chan": "Gemini-chan"})
        self.assertTrue(any("ยังไม่มีใครตอบ" in line for line in lines))
        self.assertEqual(unanswered, 1)

    def test_a_reply_shows_which_line_it_answers(self):
        row = self.store.save_message("user", "เป็นไงบ้าง", utc_now(), "group:9", "1", "Alice",
                                      discord_message_id="m1")
        self.store.save_message("model", "เรียบร้อย", utc_now(), "group:9", None, "Isla",
                                "isla", reply_to_message_id="m1")
        lines, _, _ = pipeline._transcript_with_replies(
            self.store.get_history(10, "group:9"), {"isla": "Isla"})
        self.assertTrue(any("ตอบกลับ Alice" in line for line in lines), lines)
        self.assertTrue(row > 0)

    def test_an_assistant_never_starts_a_room_alone(self):
        for index in range(3):
            self.store.save_message("model", f"line {index}", utc_now(), "group:9", None,
                                    "Isla", "isla")
        with patch.object(pipeline, "load_characters", return_value=team()):
            self.assertEqual(pipeline.idle_candidate_order("group:9"), [])


if __name__ == "__main__":
    unittest.main()
