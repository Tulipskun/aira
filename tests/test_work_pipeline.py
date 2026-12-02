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
        self.assertEqual(calls[0][1], "origami")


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
