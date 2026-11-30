import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aira import pipeline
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


if __name__ == "__main__":
    unittest.main()


class HandoffTests(unittest.IsolatedAsyncioTestCase):
    """The team decides by itself whether the work continues."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "handoff.db")
        self.patches = [
            patch.object(pipeline, "store", self.store),
            patch.object(pipeline, "room_history", return_value=[]),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.store.close()
        self.temp.cleanup()

    async def test_a_teammate_gets_the_work_when_the_model_says_so(self):
        spoken = [{"character": team()[0], "text": "เขียนเสร็จแล้ว"}]
        with patch.object(pipeline, "decide_speakers",
                          new=AsyncMock(return_value={"isla": 0.1, "origami": 0.9})):
            nxt = await pipeline.decide_handoff("ทำฟีเจอร์นี้", spoken, team())
        self.assertEqual(nxt.id, "origami")

    async def test_the_chain_ends_when_nobody_is_wanted(self):
        spoken = [{"character": team()[0], "text": "จบแล้ว"}]
        with patch.object(pipeline, "decide_speakers",
                          new=AsyncMock(return_value={"isla": 0.1, "origami": 0.2})):
            self.assertIsNone(await pipeline.decide_handoff("ทำฟีเจอร์นี้", spoken, team()))

    async def test_the_one_who_just_spoke_is_not_asked_again(self):
        spoken = [{"character": team()[1], "text": "ตอบแล้ว"}]
        captured = {}

        async def fake(shared, questions):
            captured.update(questions)
            return {"gemini-chan": 0.0, "origami": 0.0}

        with patch.object(pipeline, "decide_speakers", new=fake):
            await pipeline.decide_handoff("ขอ", spoken, team())
        self.assertNotIn("isla", captured)

    async def test_a_failing_decision_ends_the_chain(self):
        spoken = [{"character": team()[0], "text": "ตอบแล้ว"}]
        with patch.object(pipeline, "decide_speakers", new=AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIsNone(await pipeline.decide_handoff("ขอ", spoken, team()))

    def test_a_handoff_question_carries_the_request_and_the_answer(self):
        question = pipeline.build_handoff_question({
            "text": "เขียนฟังก์ชันแล้ว", "request": "เพิ่มฟังก์ชัน", "speaker": "Gemini-chan",
            "role": "รีวิวโค้ด",
        })
        self.assertIn("เพิ่มฟังก์ชัน", question)
        self.assertIn("เขียนฟังก์ชันแล้ว", question)
        self.assertIn("รีวิวโค้ด", question)

    async def test_a_handoff_turn_is_answered_but_a_plain_character_turn_is_not(self):
        with patch("aira.assistant.respond", new=AsyncMock(return_value="รีวิวแล้ว")) as responder:
            answered = await pipeline.process_assistant_turn(
                {"text": "เขียนฟังก์ชันแล้ว", "request": "เพิ่มฟังก์ชัน", "speaker": "Gemini-chan",
                 "role": "รีวิวโค้ด", "handoff": True, "character_turn": True,
                 "session_key": "group:1", "user_id": "1", "user": "Alice"}, team()[2])
            refused = await pipeline.process_assistant_turn(
                {"text": "ต่อเลย", "character_turn": True,
                 "session_key": "group:1", "user_id": "1", "user": "Alice"}, team()[2])
        self.assertEqual(answered["text"], "รีวิวแล้ว")
        self.assertIn("เพิ่มฟังก์ชัน", responder.await_args.args[0])
        self.assertEqual(refused["text"], "")


class HandoffInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_handoff_question_carries_no_room_chatter(self):
        captured = {}

        async def fake(shared, questions):
            captured["shared"] = shared
            return {"isla": 0.0, "origami": 0.0}

        spoken = [{"character": team()[0], "text": "เขียน endpoint เสร็จแล้ว"}]
        with patch.object(pipeline, "decide_speakers", new=fake), \
             patch.object(pipeline, "room_history",
                          side_effect=AssertionError("the room is not needed here")):
            await pipeline.decide_handoff("เพิ่ม endpoint /ping", spoken, team())
        self.assertIn("เพิ่ม endpoint /ping", captured["shared"])
        self.assertIn("เขียน endpoint เสร็จแล้ว", captured["shared"])
        self.assertNotIn("ห้องคุยกันล่าสุด", captured["shared"])


class EmotionTests(unittest.IsolatedAsyncioTestCase):
    """The reply's mood and frame come from the reply itself."""

    async def test_a_reply_is_read_for_its_mood_and_frame(self):
        from aira import gemini
        answer = '{"mood":"ตื่นเต้น","color":"#9B7BE8","image":"gemini-chan_02.png"}'

        class FakeModels:
            async def generate_content(self, **_kwargs):
                return SimpleNamespace(text=answer)

        client = SimpleNamespace(aio=SimpleNamespace(models=FakeModels()))
        with patch.object(gemini, "_live_client", return_value=client), \
             patch.object(gemini, "_image_names",
                          return_value=["gemini-chan_01.png", "gemini-chan_02.png"]):
            emotion = await gemini.describe_emotion("เจอแล้ว!", "gemini-chan")
        self.assertEqual(emotion["mood"], "ตื่นเต้น")
        self.assertEqual(emotion["color"], 0x9B7BE8)
        self.assertEqual(emotion["image"], "gemini-chan_02.png")

    async def test_a_frame_outside_the_catalogue_becomes_the_least_used_one(self):
        from aira import gemini

        class FakeModels:
            async def generate_content(self, **_kwargs):
                return SimpleNamespace(text='{"mood":"เฉย","color":"#ffffff","image":"nope.png"}')

        client = SimpleNamespace(aio=SimpleNamespace(models=FakeModels()))
        with patch.object(gemini, "_live_client", return_value=client), \
             patch.object(gemini, "_image_names", return_value=["x.png"]):
            emotion = await gemini.describe_emotion("ok", "isla")
        self.assertEqual(emotion["image"], "x.png")


class PhaseTests(unittest.IsolatedAsyncioTestCase):
    """The pieces the platform plan asks for, each on its own."""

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

    def test_a_task_keeps_its_state_until_it_is_closed(self):
        self.store.add_task("t1", "group:1", "host the game", "", utc_now())
        self.assertTrue(self.store.set_task_status("t1", "running", owner="gemini-chan"))
        tasks = self.store.open_tasks("group:1")
        self.assertEqual(tasks[0]["status"], "running")
        self.store.set_task_status("t1", "completed", evidence="tests pass")
        self.assertEqual(self.store.open_tasks("group:1"), [])
        self.assertEqual(self.store.get_task("t1")["evidence"], "tests pass")

    def test_an_unknown_state_is_refused(self):
        self.store.add_task("t2", "group:1", "x", "", utc_now())
        self.assertFalse(self.store.set_task_status("t2", "banana"))

    def test_a_task_and_a_project_note_travel_with_the_request(self):
        self.store.add_task("t3", "group:1", "เพิ่มเทสต์ให้ endpoint", "", utc_now())
        self.store.add_project_note("n1", "aira", "รันเทสต์ด้วย .venv/bin/python", utc_now())
        question = pipeline.build_question({
            "text": "ต่อเลย", "user": "Alice",
            "open_tasks": self.store.open_tasks("group:1"),
            "project_notes": self.store.project_notes("aira"),
        })
        self.assertIn("เพิ่มเทสต์ให้ endpoint", question)
        self.assertIn("รันเทสต์ด้วย .venv/bin/python", question)


class PermissionTests(unittest.TestCase):
    def test_a_command_costs_the_level_it_needs(self):
        from aira import permissions
        from aira.config import config
        with patch.object(config, "permission_level", 3):
            self.assertEqual(permissions.allowed("bash", {"command": "ls"}), "")
            self.assertIn("ระดับ 4", permissions.allowed("bash", {"command": "git push origin main"}))
            self.assertIn("ระดับ 5", permissions.allowed("bash", {"command": "pkill -f main.py"}))
        with patch.object(config, "permission_level", 5):
            self.assertEqual(permissions.allowed("bash", {"command": "git push origin main"}), "")


class TaskGateTests(unittest.IsolatedAsyncioTestCase):
    """Closing a task needs proof, and the workspace follows the task."""

    async def asyncSetUp(self):
        from aira import assistant
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "gate.db")
        self.patches = [patch.object(pipeline, "store", self.store),
                        patch.object(assistant, "store", self.store)]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in self.patches:
            item.stop()
        self.store.close()
        self.temp.cleanup()

    def test_a_task_cannot_be_closed_without_evidence(self):
        from aira import assistant
        character = team()[0]
        created = assistant._task_create("แก้บั๊ก", "", "group:1", character)
        refused = assistant._task_update(created["task_id"], "completed", "", character)
        self.assertIn("error", refused)
        accepted = assistant._task_update(created["task_id"], "completed",
                                          "python -m unittest: 164 OK", character)
        self.assertEqual(accepted["status"], "completed")

    def test_priority_orders_the_queue_and_dependencies_hold_a_task(self):
        self.store.add_task("slow", "group:1", "ช้า", "", utc_now(), priority=5)
        self.store.add_task("fast", "group:1", "ด่วน", "", utc_now(), priority=1,
                            depends_on="slow")
        self.assertEqual([row["id"] for row in self.store.open_tasks("group:1")], ["fast", "slow"])
        self.assertEqual(self.store.get_task("fast")["depends_on"], "slow")

    def test_a_workspace_can_be_chosen_and_left(self):
        from aira import assistant
        from aira.config import config
        with patch.object(config, "workspace_root", Path(self.temp.name) / "ws"):
            chosen = assistant._use_workspace("game")
            self.assertEqual(chosen["workspace"], "game")
            self.assertTrue((Path(self.temp.name) / "ws/game").is_dir())
            assistant.set_workspace(None)
            self.assertEqual(assistant.active_root(), assistant.ROOT)


class DiscussionTests(unittest.IsolatedAsyncioTestCase):
    """A plan can become a discussion, and that is the model's call."""

    async def test_a_plan_invites_the_others_to_speak(self):
        spoken = [{"character": team()[0], "text": "ต้องมีเว็บเซิร์ฟเวอร์กับ tunnel"}]
        scores = {"isla": 0.1, "origami": 0.2, "discuss": 0.9}
        with patch.object(pipeline, "decide_speakers", new=AsyncMock(return_value=scores)):
            nxt = await pipeline.decide_handoff("ช่วยกันวางแผนโฮสต์เกม", spoken, team())
        self.assertIsNotNone(nxt)

    async def test_work_that_is_done_still_ends_quietly(self):
        spoken = [{"character": team()[0], "text": "แก้แล้ว เทสต์ผ่าน"}]
        scores = {"isla": 0.1, "origami": 0.2, "discuss": 0.1}
        with patch.object(pipeline, "decide_speakers", new=AsyncMock(return_value=scores)):
            self.assertIsNone(await pipeline.decide_handoff("แก้บั๊ก", spoken, team()))


class WorkRecordTests(unittest.IsolatedAsyncioTestCase):
    """A turn that used a tool leaves a task for a teammate to review."""

    async def asyncSetUp(self):
        from aira import pipeline as pipeline_module
        self.pipeline = pipeline_module
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "work.db")
        self.patches = [patch.object(pipeline, "store", self.store),
                        patch.object(pipeline.gemini, "describe_emotion",
                                     new=AsyncMock(return_value={}))]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in self.patches:
            item.stop()
        self.store.close()
        self.temp.cleanup()

    async def test_finished_work_waits_for_a_reviewer(self):
        character = team()[0]

        async def answer(question, session_key, who, channel, on_tool, next_input=None):
            await on_tool("Gemini-chan", "bash(command='ls')")
            return "อ่านโค้ดแล้วค่ะ"

        message = {"session_key": "group:1", "request": "ช่วยทำให้เกมโฮสต์ออนไลน์",
                   "speaker": "Alice", "timestamp": "2026-01-01T00:00:00+00:00"}
        with patch("aira.assistant.respond", new=AsyncMock(side_effect=answer)):
            await self.pipeline.process_assistant_turn(message, character)
        tasks = self.store.open_tasks("group:1")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["status"], "reviewing")
        self.assertEqual(tasks[0]["owner_character"], character.id)

    async def test_the_same_request_is_not_recorded_twice(self):
        character = team()[0]

        async def answer(question, session_key, who, channel, on_tool, next_input=None):
            await on_tool("Gemini-chan", "read_file(path='a.py')")
            return "ทำต่อค่ะ"

        message = {"session_key": "group:2", "request": "แก้บั๊กในไฟล์ a",
                   "speaker": "Alice", "timestamp": "2026-01-01T00:00:00+00:00"}
        with patch("aira.assistant.respond", new=AsyncMock(side_effect=answer)):
            await self.pipeline.process_assistant_turn(message, character)
            await self.pipeline.process_assistant_turn(message, character)
        self.assertEqual(len(self.store.open_tasks("group:2")), 1)


class AutonomyGateTests(unittest.TestCase):
    """A blocked task is waiting for a person, so the team must not spin on it."""

    def test_live_work_is_taken_and_finished_work_is_left_alone(self):
        from aira.discord_app import _task_ready
        self.assertTrue(_task_ready({"status": "reviewing"}))
        self.assertTrue(_task_ready({"status": "running"}))
        self.assertFalse(_task_ready({"status": "completed"}))
        self.assertFalse(_task_ready({"status": "cancelled"}))

    def test_blocked_work_gets_a_few_spaced_retries(self):
        from datetime import datetime, timedelta, timezone
        from aira.discord_app import TASK_RETRY_LIMIT, _task_ready
        now = datetime.now(timezone.utc)
        old = (now - timedelta(minutes=30)).isoformat()
        recent = (now - timedelta(minutes=1)).isoformat()
        self.assertTrue(_task_ready({"status": "blocked", "attempts": 1,
                                     "last_attempt_at": old}, now))
        self.assertFalse(_task_ready({"status": "blocked", "attempts": 1,
                                      "last_attempt_at": recent}, now))
        self.assertFalse(_task_ready({"status": "blocked", "attempts": TASK_RETRY_LIMIT,
                                      "last_attempt_at": old}, now))

    def test_an_attempt_is_counted_on_the_task(self):
        from aira.store import Store
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "attempts.db")
            store.add_task("a1", "group:1", "งาน", "", utc_now())
            self.assertEqual(store.bump_task_attempt("a1"), 1)
            self.assertEqual(store.bump_task_attempt("a1"), 2)
            store.close()


class TaskOwnerTests(unittest.IsolatedAsyncioTestCase):
    """A task moves to whoever the model says, not always to whoever started it."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "owner.db")
        self.patch = patch.object(pipeline, "store", self.store)
        self.patch.start()

    async def asyncTearDown(self):
        self.patch.stop()
        self.store.close()
        self.temp.cleanup()

    async def test_the_open_work_is_written_for_the_handoff(self):
        self.store.add_task("t1", "group:1", "ทำให้เกมโฮสต์ได้", "", utc_now())
        self.store.set_task_status("t1", "reviewing", owner="gemini-chan")
        text = pipeline.work_summary("group:1")
        self.assertIn("reviewing", text)
        self.assertIn("gemini-chan", text)
        self.assertEqual(pipeline.work_summary("group:2"), "")

    async def test_the_reviewer_is_who_the_model_names(self):
        task = {"title": "ทำให้เกมโฮสต์ได้", "status": "reviewing",
                "owner_character": "gemini-chan", "evidence": "ยังไม่มีผลเทสต์"}
        with patch.object(pipeline, "decide_speaker", new=AsyncMock(return_value="origami")):
            owner = await pipeline.decide_task_owner(task, team())
        self.assertEqual(owner.id, "origami")


class IdleWorkTests(unittest.IsolatedAsyncioTestCase):
    """A quiet room works on pending work instead of asking whether to chat."""

    async def test_a_ready_task_is_handed_to_the_model_picked_owner(self):
        import tempfile
        from pathlib import Path
        from aira.store import Store
        from aira import discord_app
        from aira.discord_app import AiraBot

        with tempfile.TemporaryDirectory() as directory:
            test_store = Store(Path(directory) / "idle.db")
            test_store.add_task("t1", "group:1", "ทำเกมให้โฮสต์ได้", "", utc_now())
            bot = AiraBot()
            calls = []

            async def fake_reply(turn, character, prepared=None, input_saved=False, on_tool=None):
                calls.append((turn.get("autonomy"), character.id, turn.get("text", "")[:30]))
                return {"text": "ทำงานต่อแล้วค่ะ", "character": character}

            async def no_deliver(*args, **kwargs):
                calls.append(("delivered",))

            channel = type("Channel", (), {"id": 1, "send": None})()
            with patch.object(discord_app, "store", test_store), \
                 patch.object(discord_app, "decide_task_owner",
                              new=AsyncMock(return_value=team()[2])), \
                 patch.object(discord_app, "process_character_reply", new=fake_reply), \
                 patch.object(AiraBot, "_deliver_turn", new=no_deliver), \
                 patch.object(discord_app, "CharacterTurn") as card:
                card.return_value.start = AsyncMock()
                card.return_value.note = AsyncMock()
                worked = await bot._autonomy_step(channel, "group:1")
            test_store.close()
            await bot.close()
        self.assertEqual(worked, "t1")
        self.assertEqual(calls[0][0], True)                 # delivered as an autonomy turn
        self.assertEqual(calls[0][1], "origami")            # the model's pick, not the doer


class NoSelfFeedingTests(unittest.IsolatedAsyncioTestCase):
    """A turn the team started for itself must not create a new task to work on."""

    async def test_an_autonomy_turn_records_no_task(self):
        import tempfile
        from pathlib import Path
        from aira.store import Store

        with tempfile.TemporaryDirectory() as directory:
            test_store = Store(Path(directory) / "feed.db")

            async def answer(question, session_key, who, channel, on_tool, next_input=None):
                await on_tool("Gemini-chan", "bash(command='ls')")
                return "ทำต่อแล้วค่ะ"

            message = {"session_key": "group:9", "request": "งานค้าง x", "speaker": "ทีมผู้ช่วย",
                       "autonomy": True, "character_turn": True,
                       "timestamp": "2026-01-01T00:00:00+00:00"}
            with patch.object(pipeline, "store", test_store), \
                 patch.object(pipeline.gemini, "describe_emotion",
                              new=AsyncMock(return_value={})), \
                 patch("aira.assistant.respond", new=AsyncMock(side_effect=answer)):
                await pipeline.process_assistant_turn(message, team()[0])
            self.assertEqual(test_store.open_tasks("group:9"), [])
            test_store.close()


class ImageVarietyTests(unittest.IsolatedAsyncioTestCase):
    """The catalogue says what each frame shows, and a face does not repeat immediately."""

    async def test_the_catalogue_carries_the_description(self):
        import tempfile
        from pathlib import Path
        from aira import gemini
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "isla"
            folder.mkdir()
            (folder / "isla_calm_01.jpg").write_bytes(b"x")
            (folder / "isla_angry_02.jpg").write_bytes(b"x")
            (folder / "manifest.json").write_text(
                '{"isla_calm_01.jpg": "ยิ้มสงบ", "isla_angry_02.jpg": "โกรธ"}', "utf-8")
            with patch.object(gemini, "_character_image_dir", return_value=folder):
                text = gemini._image_catalog_prompt("isla")
        self.assertIn("ยิ้มสงบ", text)
        self.assertIn("โกรธ", text)

    async def test_recent_frames_are_left_out_of_the_catalogue(self):
        import tempfile
        from pathlib import Path
        from aira import gemini
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "isla"
            folder.mkdir()
            for name in ("a.jpg", "b.jpg", "c.jpg"):
                (folder / name).write_bytes(b"x")
            with patch.object(gemini, "_character_image_dir", return_value=folder):
                text = gemini._image_catalog_prompt("isla", ("a.jpg", "b.jpg"))
        self.assertIn("c.jpg", text)
        self.assertNotIn("a.jpg", text)
