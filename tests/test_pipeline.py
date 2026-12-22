import json
import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aira import memory, pipeline
from aira.characters import Character, load_character
from aira.store import Store, utc_now


class FakeResponder:
    """Stands in for the live tool session: it records the call and returns the model's object.

    The pipeline sends the room context as the message and Lily's rules as the system
    instruction, so the recorded call keeps prompt, context in that order for the tests.
    """

    def __init__(self):
        self.return_value = {
            "reply": "สวัสดี", "summary": "", "memory": "",
            "relationship": "เราเริ่มคุ้นเคยและคุยกันได้อย่างสบายใจ",
            "mood": "ดีใจ", "color": "#123456", "image": "", "rps": None,
        }
        self.await_args = None
        self.await_count = 0
        self.files: list[str] = []

    async def __call__(self, question, *args, **kwargs):
        self.await_count += 1
        self.await_args = SimpleNamespace(
            args=(kwargs.get("system_instruction", ""), question), kwargs=kwargs)
        if self.files:
            kwargs["files"].extend(self.files)
        return json.dumps(self.return_value, ensure_ascii=False)


class PipelineTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "pipeline.db")
        self.generate = FakeResponder()
        self.patches = [
            patch.object(pipeline, "store", self.store),
            patch.object(memory, "store", self.store),
            patch("aira.assistant.respond", new=self.generate),
            patch.object(pipeline, "load_character_prompt", return_value="prompt"),
            patch.object(pipeline, "embed", new=AsyncMock(return_value=[0.1] * 8)),
            patch.object(pipeline, "search_memories_by_vector", return_value=[]),
            patch.object(pipeline, "recall_episodes", new=AsyncMock(return_value=[])),
            patch.object(pipeline, "ingest_memory_background", new=AsyncMock()),
            patch.object(pipeline, "persist_episode_background", new=AsyncMock()),
        ]
        for item in self.patches:
            item.start()

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.store.close()
        self.temp.cleanup()


class RoomWindowTests(PipelineTestCase):
    def test_the_room_is_read_back_to_a_token_window(self):
        for index in range(40):
            self.store.save_message("user", f"ข้อความยาว {index} " * 40, utc_now(),
                                    "group:9", "1", "Alice")
        window = pipeline.room_history("group:9", token_budget=1500)
        self.assertLess(len(window), 40)
        self.assertEqual(window[-1]["text"], "ข้อความยาว 39 " * 40)
        self.assertEqual(len(pipeline.room_history("group:9", token_budget=None)), 40)

    def test_the_window_does_not_count_or_cache_the_whole_room(self):
        for index in range(600):
            self.store.save_message("user", f"สั้น {index}", utc_now(), "group:bounded", "1", "Alice")
        with patch.object(self.store, "count_messages",
                          side_effect=AssertionError("counted the whole room")):
            window = pipeline.room_history("group:bounded", token_budget=1500)
        self.assertLessEqual(len(window), 1500 // pipeline.MIN_ROW_TOKENS)
        self.assertEqual(window[-1]["text"], "สั้น 599")
        self.assertEqual(self.store.history_cache_stats()["sessions"], 0)

    async def test_a_memory_that_echoes_the_current_room_is_not_injected(self):
        session = "group:echo-memory"
        self.store.save_message("model", "ฉันอยู่ตรงนี้ มีธุระอะไรกับหน่วย AST หรือเปล่าคะ",
                                utc_now(), session, None, "Lily", None, None, "lily")
        with patch.object(pipeline, "has_memories", return_value=True), \
             patch.object(pipeline, "search_memories_by_vector", return_value=[
                {"text": "ฉันอยู่ตรงนี้ มีธุระอะไรกับหน่วย AST หรือเปล่าคะ", "timestamp": utc_now()},
                {"text": "คุณยูตะชอบชาเขียว", "timestamp": utc_now()}]):
            await pipeline.process_message(
                {"user_id": "1", "user": "Yuuta", "text": "ว่าไง", "session_key": session,
                 "timestamp": utc_now()}, input_saved=True,
            )
        context = self.generate.await_args.args[1]
        memory_section = context.split("สิ่งที่คุณจำได้เองเกี่ยวกับเรื่องนี้", 1)[-1]
        self.assertNotIn("มีธุระอะไรกับหน่วย AST", memory_section)
        self.assertIn("คุณยูตะชอบชาเขียว", memory_section)

    async def test_a_room_without_memories_skips_the_query_embedding(self):
        embed_mock = AsyncMock(return_value=[0.1] * 8)
        with patch.object(pipeline, "embed", new=embed_mock):
            await pipeline.process_message(
                {"user_id": "1", "user": "Yuuta", "text": "สวัสดี",
                 "session_key": "group:no-memories", "timestamp": utc_now()},
                input_saved=True,
            )
        embed_mock.assert_not_awaited()
        context = self.generate.await_args.args[1]
        self.assertIn("คุณยังไม่มีอะไรที่จำได้เกี่ยวกับเรื่องนี้", context)

    async def test_a_file_the_turn_attaches_travels_with_the_reply(self):
        session = "group:files"
        self.generate.files = ["report.html"]
        message = {"user_id": "1", "user": "Yuuta", "text": "ช่วยสร้างไฟล์ให้หน่อย",
                   "session_key": session, "timestamp": utc_now()}
        with patch.object(pipeline, "_frame_for", new=AsyncMock(return_value="")):
            result = await pipeline.process_message(message, input_saved=True)
        # The path is relative to the project root, which is where the sender resolves it.
        self.assertEqual(len(result["files"]), 1)
        self.assertTrue(result["files"][0].endswith("workspace/report.html"))

    async def test_reply_note_shows_which_message_a_reply_answers(self):
        rows = [
            {"role": "model", "character_id": "lily", "user_name": "Lily", "text": "กำลังชงชาค่ะ",
             "discord_message_id": "card-1"},
            {"role": "user", "user_name": "Yuuta", "user_id": "1", "text": "งั้นขอถ้วยนึง",
             "discord_message_id": "msg-2", "reply_to_message_id": "card-1"},
        ]
        index = pipeline._quote_index(rows)
        note = pipeline._reply_note(rows[1], index, lambda row: row["user_name"])
        self.assertEqual(note, ' (ตอบกลับ Lily: "กำลังชงชาค่ะ")')

    async def test_history_carries_the_reply_arrow(self):
        session = "group:9"
        stamp = utc_now()
        self.store.save_message("model", "ชาอุ่น ๆ ค่ะ", utc_now(), session, None, "Lily",
                                None, None, "lily", discord_message_id="card-1")
        self.store.save_message("user", "ขอบใจนะ", stamp, session, "1", "Yuuta", None, None,
                                reply_to_message_id="card-1", media_summary="ภาพถ้วยชา")
        message = {"user_id": "1", "user": "Yuuta", "text": "ขอบใจนะ", "session_key": session,
                   "timestamp": stamp}
        await pipeline.process_message(message)
        context = self.generate.await_args.args[1]
        self.assertIn('Yuuta [Discord User ID: 1] (ตอบกลับ Lily: "ชาอุ่น ๆ ค่ะ"): ขอบใจนะ', context)
        self.assertIn("ภาพถ้วยชา", context)

    async def test_lily_answers_people_and_keeps_her_own_relationship_and_memory_namespace(self):
        with patch.object(pipeline, "has_memories", return_value=True):
            result = await pipeline.process_message({
                "user_id": "alice", "user": "Alice", "text": "Hi Lily",
                "timestamp": utc_now(), "session_key": "group:99",
            }, SimpleNamespace(parts=[], summary="", file_names=[]))
        self.assertEqual(result["text"], "สวัสดี")
        self.assertEqual(result["mood"], "ดีใจ")
        self.assertEqual(result["color"], 0x123456)
        # A frame the catalogue does not contain is never shown: the reply carries either a
        # real frame from the library or no picture at all.
        folder = pipeline.config.images_dir / "lily"
        library = {path.name for path in folder.iterdir() if path.is_file()}
        self.assertTrue(result["image"] == "" or result["image"] in library)
        self.assertEqual(self.generate.await_count, 1)
        prompt, context = self.generate.await_args.args[:2]
        self.assertIn("ไม่มีคะแนน XP", prompt)
        self.assertIn("mood", prompt)
        # The face is not picked while speaking; it is read off the finished words.
        self.assertNotIn("select_image", prompt)
        self.assertIn("current_time", context)
        self.assertIn("เวลาของข้อความต้นทาง", context)
        self.assertEqual(pipeline.search_memories_by_vector.call_args.args[1],
                         "group:99:character:lily")
        self.assertEqual(pipeline.search_memories_by_vector.call_args.kwargs["user_id"], "alice")
        saved = self.store.get_history(10, "group:99")[-1]
        self.assertEqual(saved["character_id"], "lily")
        self.assertEqual(self.store.get_character_relationship("lily", "alice"),
                         "เราเริ่มคุ้นเคยและคุยกันได้อย่างสบายใจ")
        self.assertNotIn("xp", self.store.get_character_relationship("lily", "alice").lower())

    async def test_group_turn_does_not_merge_distinct_user_profiles(self):
        result = await pipeline.process_message({
            "user_id": "bob", "user": "Bob", "text": "Alice: สวัสดี\nBob: ขอถามหน่อย",
            "timestamp": utc_now(), "session_key": "group:99",
            "speakers": [
                {"user_id": "alice", "user": "Alice"},
                {"user_id": "bob", "user": "Bob"},
            ],
        }, SimpleNamespace(parts=[], summary="", file_names=[]))
        self.assertEqual(result["text"], "สวัสดี")
        self.assertEqual(self.store.get_character_relationship("lily", "alice"),
                         "ยังไม่เคยสร้างความสัมพันธ์")
        self.assertEqual(self.store.get_character_relationship("lily", "bob"),
                         "เราเริ่มคุ้นเคยและคุยกันได้อย่างสบายใจ")
        messages = self.store.get_history(10, "group:99")
        self.assertEqual([row["role"] for row in messages], ["user", "model"])
        self.assertEqual(result["session_key"], "group:99")

    async def test_user_facts_are_available_without_exposing_legacy_relationship_scores(self):
        self.store.upsert_profile("alice", user_name="Alice", nickname=["ชาเขียว"],
                                  facts=[{"text": "Alice ชอบชา", "timestamp": utc_now(), "status": "confirmed"}])
        await pipeline.process_message({
            "user_id": "alice", "user": "Alice", "text": "สวัสดี",
            "session_key": "group:99",
        }, SimpleNamespace(parts=[], summary="", file_names=[]))
        context = self.generate.await_args.args[1]
        prompt = self.generate.await_args.args[0]
        self.assertIn("ชาเขียว", context)
        self.assertIn("Alice ชอบชา", context)
        self.assertIn("ไม่มีคะแนน XP", prompt)
        self.assertNotIn("flirt_count", prompt)

    async def test_user_facts_and_accepted_nicknames_are_preserved_without_relationship_scores(self):
        self.generate.return_value = {
            "reply": "สวัสดี", "summary": "", "memory": "", "relationship": "",
            "mood": "สงบ", "color": "#123456", "image": "", "rps": None,
            "facts": [{"text": "Alice ชอบชาเขียว", "owner_user_id": "alice",
                       "confirmed_by_owner": True, "replaces_fact": ""}],
            "nicknames": ["คนรักชา"],
        }
        await pipeline.process_message({
            "user_id": "alice", "user": "Alice", "text": "ฉันชอบชาเขียว",
            "timestamp": utc_now(), "session_key": "group:99",
        }, SimpleNamespace(parts=[], summary="", file_names=[]))
        profile = self.store.get_profile("alice")
        self.assertEqual(profile["facts"][0]["text"], "Alice ชอบชาเขียว")
        self.assertEqual(profile["nickname"], ["คนรักชา"])

    async def test_private_turn_persists_in_private_session(self):
        result = await pipeline.process_message({
            "user_id": "alice", "user": "Alice", "text": "Hi",
            "timestamp": utc_now(), "session_key": "user:alice",
        }, SimpleNamespace(parts=[], summary="", file_names=[]))
        self.assertEqual(result["session_key"], "user:alice")
        self.assertEqual(self.store.count_messages(session_key="user:alice"), 2)

    def test_a_reply_shows_which_line_it_answers(self):
        row = self.store.save_message("user", "เป็นไงบ้าง", utc_now(), "group:9", "1", "Alice",
                                      discord_message_id="m1")
        self.store.save_message("model", "เรียบร้อย", utc_now(), "group:9", None, "Lily",
                                None, None, "lily", reply_to_message_id="m1")
        rows = self.store.get_history(10, "group:9")
        index = pipeline._quote_index(rows)
        note = pipeline._reply_note(rows[-1], index, lambda target: target.get("user_name") or "ผู้ใช้")
        self.assertIn("ตอบกลับ Alice", note)
        self.assertTrue(row > 0)

    def test_a_reply_to_an_older_line_is_found_through_the_lookup(self):
        row = {"reply_to_message_id": "old-1"}
        lookup = lambda ident: {"role": "user", "user_name": "Alice",
                                "text": "ข้อความเก่ามาก"} if ident == "old-1" else None
        note = pipeline._reply_note(row, {}, lambda target: target.get("user_name") or "ผู้ใช้", lookup)
        self.assertIn('ตอบกลับ Alice: "ข้อความเก่ามาก"', note)

    async def test_the_turn_points_to_older_messages_beyond_the_visible_window(self):
        session = "group:hint"
        for index, hour in enumerate(("00", "01", "02")):
            self.store.save_message("user", f"ข้อความชั่วโมง {hour}",
                                    f"2026-12-22T{hour}:00:00Z", session, "1", "Alice",
                                    discord_message_id=f"h{index}")
        visible = self.store.get_recent_history(1, session)
        with patch.object(pipeline, "room_history", return_value=visible):
            await pipeline.process_message({
                "user_id": "1", "user": "Alice", "text": "ว่าไง",
                "timestamp": "2026-12-22T03:00:00Z", "session_key": session,
                "discord_message_id": "m-now",
            }, input_saved=True)
        context = self.generate.await_args.args[1]
        self.assertIn("read_history", context)
        self.assertIn("ยังมีข้อความเก่ากว่านั้นในบันทึกอีก 2 ข้อความ", context)
        self.assertIn("2026-12-22T09:00:00+07:00", context)
        prompt = self.generate.await_args.args[0]
        self.assertIn("read_history", prompt)

    async def test_a_reply_quote_outside_the_window_is_shown_in_context(self):
        self.store.save_message("model", "ข้อความของลิลลี่", utc_now(), "group:quote", None, "Lily",
                                None, None, "lily", discord_message_id="card-7")
        await pipeline.process_message({
            "user_id": "1", "user": "Yuuta", "text": "อันนี้หมายถึงอะไร",
            "timestamp": utc_now(), "session_key": "group:quote",
            "discord_message_id": "msg-8", "reply_to_message_id": "old-999",
            "reply_quote": {"author": "Alice", "text": "ข้อความที่อยู่นอกหน้าต่างประวัติ"},
        }, input_saved=True)
        context = self.generate.await_args.args[1]
        self.assertIn('(ตอบกลับ Alice: "ข้อความที่อยู่นอกหน้าต่างประวัติ")', context)
        self.assertIn("[id:msg-8]", context)
        self.assertIn("[id:card-7]", context)

    async def test_the_reply_targets_the_triggering_message_unless_another_is_chosen(self):
        session = "group:targets"
        self.store.save_message("user", "ข้อความก่อนหน้า", utc_now(), session, "2", "Bob",
                                discord_message_id="m-old")
        message = {"user_id": "1", "user": "Yuuta", "text": "ว่าไง",
                   "timestamp": utc_now(), "session_key": session,
                   "discord_message_id": "m-now"}
        result = await pipeline.process_message(message, input_saved=True)
        self.assertEqual(result["reply_to_message_id"], "m-now")
        self.assertEqual(
            self.store.get_history(10, session)[-1]["reply_to_message_id"], "m-now")

        self.generate.return_value = {**self.generate.return_value, "reply_to": "m-old"}
        result = await pipeline.process_message(message, input_saved=True)
        self.assertEqual(result["reply_to_message_id"], "m-old")
        self.assertEqual(
            self.store.get_history(10, session)[-1]["reply_to_message_id"], "m-old")

        self.generate.return_value = {**self.generate.return_value, "reply_to": "u-fake"}
        result = await pipeline.process_message(message, input_saved=True)
        self.assertEqual(result["reply_to_message_id"], "m-now")

    async def test_a_turn_may_choose_silence_without_saving_anything(self):
        session = "group:silent"
        self.generate.return_value = {
            "reply": "", "summary": "สรุป", "memory": "ความจำใหม่",
            "relationship": "ความสัมพันธ์ใหม่", "mood": "", "color": "",
            "image": "", "rps": None,
        }
        with patch.object(pipeline, "_frame_for", new=AsyncMock()) as frame:
            result = await pipeline.process_message({
                "user_id": "1", "user": "Yuuta", "text": "คุยกันเองนะ",
                "timestamp": utc_now(), "session_key": session,
            }, input_saved=True)
        self.assertEqual(result["text"], "")
        self.assertEqual(self.store.count_messages(session_key=session), 0)
        self.assertEqual(self.store.get_character_relationship("lily", "1"),
                         "ยังไม่เคยสร้างความสัมพันธ์")
        pipeline.ingest_memory_background.assert_not_called()
        pipeline.persist_episode_background.assert_not_called()
        frame.assert_not_awaited()
        context = self.generate.await_args.args[1]
        prompt = self.generate.await_args.args[0]
        self.assertIn('reply เป็น ', prompt)
        self.assertIn("reply_to", prompt)


class HumanLikeTurnTests(PipelineTestCase):
    """The turn is told the way a person tells one: varied, bounded and never repeated."""

    def test_a_turn_is_not_always_the_same_length(self):
        rng = random.Random(7)
        budgets = [pipeline.reply_budget(rng) for _ in range(200)]
        self.assertGreaterEqual(min(budgets), pipeline.REPLY_LENGTHS[0][1])
        self.assertLessEqual(max(budgets), pipeline.REPLY_LENGTHS[-1][2])
        self.assertGreater(len(set(budgets)), 50)

    def test_the_delivery_is_drawn_fresh_and_varies(self):
        rng = random.Random(3)
        drawn = {pipeline.draw_manner(rng) for _ in range(60)}
        self.assertEqual(drawn, set(pipeline.MANNERS))

    def test_the_opening_is_measured_in_characters(self):
        self.assertEqual(pipeline.opening_of("สวัสดีค่ะ วันนี้เป็นยังไงบ้าง"), "สวัสดีค่ะ วันน")

    async def test_the_context_carries_this_turns_length_manner_and_used_openings(self):
        session = "group:human"
        await pipeline.process_message({
            "user_id": "alice", "user": "Alice", "text": "เป็นยังไงบ้าง",
            "timestamp": utc_now(), "session_key": session,
        }, input_saved=True)
        first_context = self.generate.await_args.args[1]
        self.assertIn("ความยาวของเทิร์นนี้", first_context)
        self.assertIn("วิธีเล่าเทิร์นนี้", first_context)

        self.generate.return_value = {**self.generate.return_value, "reply": "สวัสดีค่ะ ยินดีที่ได้รู้จัก"}
        await pipeline.process_message({
            "user_id": "alice", "user": "Alice", "text": "ทักทายหน่อย",
            "timestamp": utc_now(), "session_key": session,
        }, input_saved=True)
        second_context = self.generate.await_args.args[1]
        self.assertIn("ห้ามใช้ขึ้นต้นซ้ำ", second_context)
        self.assertIn("สวัสดี", second_context)

    async def test_a_turn_is_not_told_to_pick_a_face_or_a_next_speaker(self):
        await pipeline.process_message({
            "user_id": "alice", "user": "Alice", "text": "สวัสดี",
            "timestamp": utc_now(), "session_key": "group:single",
        }, SimpleNamespace(parts=[], summary="", file_names=[]))
        prompt = self.generate.await_args.args[0]
        self.assertNotIn("character_relationships", prompt)
        self.assertNotIn("Orchestrator", prompt)
        self.assertIn("คุณเป็นสมาชิกของกลุ่มแชทนี้ ไม่ใช่ผู้ช่วย", prompt)


class EmotionTests(unittest.IsolatedAsyncioTestCase):
    """The reply's mood and frame come from the reply itself."""

    async def test_a_reply_is_read_for_its_mood_and_frame(self):
        from aira import gemini
        answer = '{"mood":"ตื่นเต้น","color":"#9B7BE8","image":"lily_02.png"}'

        class FakeModels:
            async def generate_content(self, **_kwargs):
                return SimpleNamespace(text=answer)

        client = SimpleNamespace(aio=SimpleNamespace(models=FakeModels()))
        with patch.object(gemini, "_live_client", return_value=client), \
             patch.object(gemini.config, "emotion_model", "test-model"), \
             patch.object(gemini, "_image_names",
                          return_value=["lily_01.png", "lily_02.png"]):
            emotion = await gemini.describe_emotion("เจอแล้ว!", "lily")
        self.assertEqual(emotion["mood"], "ตื่นเต้น")
        self.assertEqual(emotion["color"], 0x9B7BE8)
        self.assertEqual(emotion["image"], "lily_02.png")

    async def test_a_frame_outside_the_catalogue_is_not_used_at_all(self):
        from aira import gemini

        class FakeModels:
            async def generate_content(self, **_kwargs):
                return SimpleNamespace(text='{"mood":"เฉย","color":"#ffffff","image":"nope.png"}')

        client = SimpleNamespace(aio=SimpleNamespace(models=FakeModels()))
        with patch.object(gemini, "_live_client", return_value=client), \
             patch.object(gemini.config, "emotion_model", "test-model"), \
             patch.object(gemini, "_image_names", return_value=["x.png"]):
            emotion = await gemini.describe_emotion("ok", "lily")
        # A picture that is not in the catalogue is not a face she can make.
        self.assertEqual(emotion["image"], "")

    async def test_no_frames_means_no_emotion_call_at_all(self):
        from aira import gemini
        with patch.object(gemini, "_live_client", side_effect=AssertionError("must not be called")), \
             patch.object(gemini, "_image_names", return_value=[]):
            emotion = await gemini.describe_emotion("สวัสดีค่ะ", "lily")
        self.assertEqual(emotion, {"mood": "", "color": None, "image": ""})


class PermissionTests(unittest.TestCase):
    def test_only_writing_costs_more_than_reading(self):
        from aira import permissions
        self.assertEqual(permissions.level_of_tool("read_file", {}), permissions.READ)
        self.assertEqual(permissions.level_of_tool("write_file", {}), permissions.WRITE)
        self.assertEqual(permissions.level_of_tool("send_file", {}), permissions.READ)


class ImageVarietyTests(unittest.IsolatedAsyncioTestCase):
    """The catalogue says what each frame shows, so a face is chosen by what it is."""

    async def test_the_catalogue_carries_the_description(self):
        import tempfile
        from pathlib import Path
        from aira import gemini
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "lily"
            folder.mkdir()
            (folder / "lily_calm_01.jpg").write_bytes(b"x")
            (folder / "lily_angry_02.jpg").write_bytes(b"x")
            (folder / "manifest.json").write_text(
                '{"lily_calm_01.jpg": "ยิ้มสงบ", "lily_angry_02.jpg": "โกรธ"}', "utf-8")
            with patch.object(gemini, "_character_image_dir", return_value=folder):
                text = gemini._image_catalog_prompt("lily")
        self.assertIn("ยิ้มสงบ", text)
        self.assertIn("โกรธ", text)


if __name__ == "__main__":
    unittest.main()
