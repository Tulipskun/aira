import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aira import pipeline
from aira.pipeline import _address_context
from aira.characters import Character, load_characters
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






    async def test_the_orchestrator_selects_one_character_for_a_human_message(self):
        with patch.object(pipeline, "orchestrate_speaker", new=AsyncMock(
                return_value={"speaker": team()[1], "reason": "directly addressed",
                              "unused_placeholder": ""})) as orchestrator:
            selected = await pipeline.select_characters({
                "text": "Isla ช่วยดูรูปนี้หน่อย", "session_key": "group:direct",
                "user_id": "1", "user": "Alice",
            })
        self.assertEqual([item.id for item in selected], ["isla"])
        self.assertEqual(orchestrator.await_args.kwargs["mode"], "human_message")

    async def test_the_orchestrator_alone_can_choose_no_speaker(self):
        with patch.object(pipeline, "orchestrate_speaker", new=AsyncMock(
                return_value={"speaker": None, "reason": "ไม่มีใครควรตอบ",
                              "unused_placeholder": ""})) as orchestrator:
            selected = await pipeline.select_characters({
                "text": "สวัสดี", "session_key": "group:silence",
                "user_id": "1", "user": "Alice",
            })
        self.assertEqual(selected, [])
        orchestrator.assert_awaited_once()

    async def test_orchestrator_failure_does_not_trigger_a_local_fallback(self):
        with patch.object(pipeline, "orchestrate_speaker",
                          new=AsyncMock(side_effect=RuntimeError("offline"))):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                await pipeline.select_characters({
                    "text": "สวัสดี", "session_key": "group:offline",
                    "user_id": "1", "user": "Alice",
                })

    async def test_bot_messages_are_also_submitted_to_the_orchestrator(self):
        with patch.object(pipeline, "orchestrate_speaker", new=AsyncMock(
                return_value={"speaker": None, "reason": "ข้อความจากบอทไม่ต้องตอบ",
                              "unused_placeholder": ""})) as orchestrator:
            selected = await pipeline.select_characters({
                "text": "มีใครอยู่ไหม", "session_key": "group:1",
                "user_id": "bot", "user": "Bot", "is_bot": True,
            })
        self.assertEqual(selected, [])
        self.assertTrue(orchestrator.await_args.kwargs["incoming"]["is_bot"])



class FakeResponder:
    """Stands in for the live tool session: it records the call and returns the model's object.

    The pipeline sends the room context as the message and the character's rules as the system
    instruction, so the recorded call keeps prompt, context in that order for the tests.
    """

    def __init__(self):
        self.return_value = {
            "reply": "สวัสดี", "summary": "", "memory": "",
            "relationship": "เราเริ่มคุ้นเคยและคุยกันได้อย่างสบายใจ",
            "relationships": [], "mood": "ดีใจ",
            "color": "#123456", "image": "", "rps": None,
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


class RoomWindowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "window.db")
        self.generate = FakeResponder()
        self.patches = [
            patch.object(pipeline, "store", self.store),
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


    def test_the_invented_material_is_remembered_so_it_is_not_reused(self):
        session = "group:material"
        self.store.mark_material(session, "ai", "ความรู้แปลก ๆ เรื่องปลาหมึกยักษ์")
        self.store.mark_material(session, "ai", "หนังที่เพิ่งเข้าฉายสัปดาห์นี้")
        recent = self.store.recent_materials(session)
        self.assertEqual(len(recent), 2)
        self.assertIn("ความรู้แปลก ๆ เรื่องปลาหมึกยักษ์", recent)

    async def test_an_opening_scene_is_played_without_being_read_out_as_a_script(self):
        character = Character("origami", "Origami", ("Origami",), Path("origami.md"))
        message = {"user_id": "0", "user": "ห้องแชท", "text": "", "session_key": "group:quiet2",
                   "timestamp": utc_now(), "ambient": True, "idle_minutes": 24.0,
                   "part_of_day": "morning",
                   "scene": {"topic": "ใครลืมรดน้ำต้นไม้ในห้องนั่งเล่น",
                             "tone": "ขบขัน",
                             "beats": ["ออริกามิสังเกตเห็นใบไม้เหี่ยว", "ชวนทุกคนหาคนรับผิด"]}}
        with patch.object(pipeline, "load_characters", return_value=[character]), \
             patch.object(pipeline, "load_character_prompt", return_value="prompt"):
            await pipeline.process_character_reply(message, character, input_saved=True)
        context = self.generate.await_args.args[1]
        self.assertIn("ห้องเงียบมา 24 นาที", context)
        self.assertIn("- เรื่อง: ใครลืมรดน้ำต้นไม้ในห้องนั่งเล่น", context)
        self.assertIn("- อารมณ์ของฉาก: ขบขัน", context)
        self.assertIn("- ออริกามิสังเกตเห็นใบไม้เหี่ยว", context)
        self.assertIn("คุณเป็นคนเปิดฉากนี้ด้วยคำพูดของตัวเอง", context)
        # The scene is structure for the character; it is never handed to her as lines.
        self.assertNotIn("บทพูด:", context)

    async def test_a_character_answering_inside_a_scene_still_plays_the_same_plot(self):
        character = Character("rem", "Rem", ("Rem",), Path("rem.md"))
        message = {"user_id": "0", "user": "Isla", "text": "ใครทำกาต้มน้ำเสียคะ",
                   "session_key": "group:scene", "timestamp": utc_now(),
                   "character_turn": True, "trigger_character": "Isla",
                   "trigger_character_id": "isla",
                   "scene": {"topic": "กาต้มน้ำที่ไม่มีน้ำ", "tone": "ขบขัน",
                             "beats": ["เรมพบว่าไม่มีน้ำในกาต้มน้ำ"]}}
        with patch.object(pipeline, "load_characters", return_value=[character]), \
             patch.object(pipeline, "load_character_prompt", return_value="prompt"):
            await pipeline.process_character_reply(message, character, input_saved=True)
        context = self.generate.await_args.args[1]
        self.assertIn("- เรื่อง: กาต้มน้ำที่ไม่มีน้ำ", context)
        self.assertIn("- เรมพบว่าไม่มีน้ำในกาต้มน้ำ", context)

    async def test_a_selected_character_is_not_silenced_by_local_duplicate_detection(self):
        session = "group:echo"
        repeated = "ฉันอยู่ตรงนี้ มีธุระอะไรกับหน่วย AST หรือเปล่าคะ"
        self.store.save_message("model", repeated, utc_now(), session, None, "Origami",
                                None, None, "origami")
        self.generate.return_value = {
            "reply": repeated, "summary": "", "memory": "", "relationship": "",
            "relationships": [], "mood": "", "color": None, "image": "", "rps": None,
        }
        character = Character("origami", "Origami", ("Origami",), Path("origami.md"))
        with patch.object(pipeline, "load_characters", return_value=[character]), \
             patch.object(pipeline, "load_character_prompt", return_value="prompt"):
            result = await pipeline.process_character_reply(
                {"user_id": "1", "user": "Yuuta", "text": "ว่าไง", "session_key": session,
                 "timestamp": utc_now(), "character_turn": True,
                 "trigger_character": "Rem", "trigger_character_id": "rem"},
                character, input_saved=True,
            )
        self.assertEqual(result["text"], repeated)
    async def test_a_memory_that_echoes_the_current_room_is_not_injected(self):
        session = "group:echo-memory"
        self.store.save_message("model", "ฉันอยู่ตรงนี้ มีธุระอะไรกับหน่วย AST หรือเปล่าคะ",
                                utc_now(), session, None, "Origami", None, None, "origami")
        character = Character("origami", "Origami", ("Origami",), Path("origami.md"))
        with patch.object(pipeline, "load_characters", return_value=[character]), \
             patch.object(pipeline, "load_character_prompt", return_value="prompt"), \
             patch.object(pipeline, "search_memories_by_vector", return_value=[
                 {"text": "ฉันอยู่ตรงนี้ มีธุระอะไรกับหน่วย AST หรือเปล่าคะ", "timestamp": utc_now()},
                 {"text": "คุณยูตะชอบชาเขียว", "timestamp": utc_now()}]):
            await pipeline.process_character_reply(
                {"user_id": "1", "user": "Yuuta", "text": "ว่าไง", "session_key": session,
                 "timestamp": utc_now(), "character_turn": True,
                 "trigger_character": "Rem", "trigger_character_id": "rem"},
                character, input_saved=True,
            )
        context = self.generate.await_args.args[1]
        memory_section = context.split("สิ่งที่คุณจำได้เองเกี่ยวกับเรื่องนี้", 1)[-1]
        self.assertNotIn("มีธุระอะไรกับหน่วย AST", memory_section)
        self.assertIn("คุณยูตะชอบชาเขียว", memory_section)

    async def test_a_file_the_turn_attaches_travels_with_the_reply(self):
        session = "group:files"
        character = Character("isla", "Isla", ("Isla",), Path("isla.md"))
        self.generate.files = ["report.html"]
        message = {"user_id": "1", "user": "Yuuta", "text": "ช่วยสร้างไฟล์ให้หน่อย",
                   "session_key": session, "timestamp": utc_now()}
        with patch.object(pipeline, "load_characters", return_value=[character]), \
             patch.object(pipeline, "load_character_prompt", return_value="prompt"), \
             patch.object(pipeline, "embed", new=AsyncMock(return_value=[0.1])), \
             patch.object(pipeline, "_frame_for", new=AsyncMock(return_value="")):
            result = await pipeline.process_character_reply(message, character, input_saved=True)
        # The path is relative to the project root, which is where the sender resolves it.
        self.assertEqual(len(result["files"]), 1)
        self.assertTrue(result["files"][0].endswith("workspace/report.html"))

    async def test_a_character_turn_treats_the_other_character_like_a_user(self):
        session = "group:duo"
        self.store.save_message("model", "รีบนอนเถอะค่ะ", utc_now(), session, None, "Rem",
                                None, None, "rem")
        character = Character("isla", "Isla", ("Isla",), Path("isla.md"))
        message = {"user_id": "1", "user": "Yuuta", "text": "รีบนอนเถอะค่ะ",
                   "session_key": session, "timestamp": utc_now(), "character_turn": True,
                   "trigger_character": "Rem", "trigger_character_id": "rem"}
        with patch.object(pipeline, "load_characters", return_value=[character]), \
             patch.object(pipeline, "load_character_prompt", return_value="prompt"), \
             patch.object(pipeline, "embed", new=AsyncMock(return_value=[0.1])) as embedded:
            await pipeline.process_character_reply(message, character, input_saved=True)
        context = self.generate.await_args.args[1]
        # The line from the other character arrives as a message with an identity.
        self.assertIn("ผู้ส่งข้อความ: Rem [character_id: rem]", context)
        self.assertIn("ข้อความจาก Rem: รีบนอนเถอะค่ะ", context)
        # And the character brings its own memories to it, like for a user message.
        embedded.assert_awaited()

    async def test_an_ambient_turn_starts_the_chat_and_still_recalls_memories(self):
        session = "group:quiet"
        self.store.save_message("user", "ไว้คุยกันใหม่นะ", utc_now(), session, "1", "Yuuta")
        character = Character("isla", "Isla", ("Isla",), Path("isla.md"))
        message = {"user_id": "1", "user": "Yuuta", "text": "ไว้คุยกันใหม่นะ",
                   "session_key": session, "timestamp": utc_now(),
                   "ambient": True, "idle_minutes": 24.0,
                   "scene": {"topic": "นัดดูดาวคืนนี้", "tone": "อบอุ่น",
                             "beats": ["ไอส์ลาถามถึงนัดเมื่อวาน"]}}
        with patch.object(pipeline, "load_characters", return_value=[character]), \
             patch.object(pipeline, "load_character_prompt", return_value="prompt"), \
             patch.object(pipeline, "embed", new=AsyncMock(return_value=[0.1])) as embedded:
            await pipeline.process_character_reply(message, character, input_saved=True)
        context = self.generate.await_args.args[1]
        self.assertIn("ห้องเงียบมา 24 นาที", context)
        self.assertIn("- เรื่อง: นัดดูดาวคืนนี้", context)
        # An opener needs its own memories, unlike a character answering another character.
        embedded.assert_awaited()
        # The quiet room adds no fake user message to the transcript.
        rows = self.store.get_history(10, session)
        self.assertEqual([row["role"] for row in rows], ["user", "model"])

    async def test_reply_note_shows_which_message_a_reply_answers(self):
        rows = [
            {"role": "model", "character_id": "rem", "user_name": "Rem", "text": "กำลังชงชาค่ะ",
             "discord_message_id": "card-1"},
            {"role": "user", "user_name": "Yuuta", "user_id": "1", "text": "งั้นขอถ้วยนึง",
             "discord_message_id": "msg-2", "reply_to_message_id": "card-1"},
        ]
        index = pipeline._quote_index(rows)
        note = pipeline._reply_note(rows[1], index, lambda row: row["user_name"])
        self.assertEqual(note, ' (ตอบกลับ Rem: "กำลังชงชาค่ะ")')
    async def test_character_history_carries_the_reply_arrow(self):
        session = "group:9"
        stamp = utc_now()
        card = self.store.save_message("model", "ชาอุ่น ๆ ค่ะ", utc_now(), session, None, "Rem",
                                       None, None, "rem", discord_message_id="card-1")
        self.assertIsNotNone(card)
        self.store.save_message("user", "ขอบใจนะ", stamp, session, "1", "Yuuta", None, None,
                                reply_to_message_id="card-1", media_summary="ภาพถ้วยชา")
        message = {"user_id": "1", "user": "Yuuta", "text": "ขอบใจนะ", "session_key": session,
                   "timestamp": stamp}
        character = Character("isla", "Isla", ("Isla",), Path("isla.md"))
        with patch.object(pipeline, "load_characters", return_value=[character]), \
             patch.object(pipeline, "load_character_prompt", return_value="prompt"):
            await pipeline.process_character_reply(message, character)
        context = self.generate.await_args.args[1]
        self.assertIn('Yuuta [Discord User ID: 1] (ตอบกลับ Rem: "ชาอุ่น ๆ ค่ะ"): ขอบใจนะ', context)
        self.assertIn("ภาพถ้วยชา", context)

    async def test_isla_uses_the_shared_character_pipeline_and_relationship_model(self):
        result = await pipeline.process_message({
            "user_id": "alice", "user": "Alice", "text": "Hi Isla",
            "timestamp": utc_now(), "session_key": "group:99",
        }, SimpleNamespace(parts=[], summary="", file_names=[]))
        self.assertEqual(result["text"], "สวัสดี")
        self.assertEqual(result["mood"], "ดีใจ")
        self.assertEqual(result["color"], 0x123456)
        # A frame the catalogue does not contain is never shown: the reply carries either a
        # real frame from the library or no picture at all.
        folder = pipeline.config.images_dir / "isla"
        library = {path.name for path in folder.iterdir() if path.is_file()}
        self.assertTrue(result["image"] == "" or result["image"] in library)
        self.assertNotIn("next_speaker_id", result)
        self.assertEqual(self.generate.await_count, 1)
        prompt, context = self.generate.await_args.args[:2]
        self.assertIn("ไม่มีคะแนน XP", prompt)
        self.assertIn("mood", prompt)
        # The face is not picked while speaking; it is read off the finished words.
        self.assertNotIn("select_image", prompt)
        self.assertNotIn("ภาพสีหน้าที่คุณใช้ได้ตอนนี้", prompt)
        self.assertIn("current_time", context)
        self.assertIn("เวลาของข้อความต้นทาง", context)
        self.assertEqual(pipeline.search_memories_by_vector.call_args.args[1],
                         "group:99:character:isla")
        self.assertEqual(pipeline.search_memories_by_vector.call_args.kwargs["user_id"], "alice")
        saved = self.store.get_history(10, "group:99")[-1]
        self.assertEqual(saved["character_id"], "isla")
        self.assertEqual(self.store.get_character_relationship("isla", "alice"),
                         "เราเริ่มคุ้นเคยและคุยกันได้อย่างสบายใจ")
        self.assertNotIn("xp", self.store.get_character_relationship("isla", "alice").lower())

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
        self.assertEqual(self.store.get_character_relationship("isla", "alice"),
                         "ยังไม่เคยสร้างความสัมพันธ์")
        self.assertEqual(self.store.get_character_relationship("isla", "bob"),
                         "เราเริ่มคุ้นเคยและคุยกันได้อย่างสบายใจ")
        messages = self.store.get_history(10, "group:99")
        self.assertEqual([row["role"] for row in messages], ["user", "model"])
        self.assertEqual(result["session_key"], "group:99")

    async def test_all_characters_share_same_metadata_schema_and_memory_namespace(self):
        character = Character("nova", "Nova", ("Nova",), Path("nova.md"))
        with patch.object(pipeline, "load_characters", return_value=[
            Character("isla", "Isla", ("Isla",), Path("isla.md")), character,
        ]), patch.object(pipeline, "load_character_prompt", return_value="Nova prompt"):
            result = await pipeline.process_character_reply({
                "user_id": "alice", "user": "Alice", "text": "Nova, คิดยังไง",
                "timestamp": utc_now(), "session_key": "group:99",
            }, character, SimpleNamespace(parts=[], summary="", file_names=[]))
        self.assertEqual(result["text"], "สวัสดี")
        self.assertEqual(result["mood"], "ดีใจ")
        self.assertEqual(result["color"], 0x123456)
        # A frame the catalogue does not contain is never shown: the reply carries either a
        # real frame from the library or no picture at all.
        folder = pipeline.config.images_dir / "isla"
        library = {path.name for path in folder.iterdir() if path.is_file()}
        self.assertTrue(result["image"] == "" or result["image"] in library)
        self.assertIn("ความสัมพันธ์", self.generate.await_args.args[0])
        self.assertIn("ไม่มีคะแนน XP", self.generate.await_args.args[0])
        self.assertEqual(pipeline.search_memories_by_vector.call_args.args[1],
                         "group:99:character:nova")
        saved = self.store.get_history(10, "group:99")[-1]
        self.assertEqual(saved["character_id"], "nova")

    async def test_character_to_character_turn_updates_directional_pair_not_human_relationship(self):
        character = Character("nova", "Nova", ("Nova",), Path("nova.md"))
        self.generate.return_value = {
            "reply": "ฉันเห็นด้วย", "summary": "คุยกับ Isla", "memory": "",
            "relationship": "Nova เริ่มไว้วางใจ Isla มากขึ้น", "relationships": [],
            "next_speaker_id": "", "mood": "สงบ", "color": 0x00AA88,
            "image": "", "rps": None,
        }
        with patch.object(pipeline, "load_characters", return_value=[
            Character("isla", "Isla", ("Isla",), Path("isla.md")), character,
        ]), patch.object(pipeline, "load_character_prompt", return_value="Nova prompt"):
            await pipeline.process_character_reply({
                "user_id": "alice", "user": "Alice", "text": "ฉันเห็นด้วย",
                "timestamp": utc_now(), "session_key": "group:99",
                "character_turn": True, "trigger_character": "Isla",
                "trigger_character_id": "isla",
            }, character, SimpleNamespace(parts=[], summary="", file_names=[]), input_saved=True)
        self.assertEqual(self.store.get_character_relationship("nova", "alice"),
                         "ยังไม่เคยสร้างความสัมพันธ์")
        self.assertEqual(self.store.get_character_pair_relationship("nova", "isla"),
                         "Nova เริ่มไว้วางใจ Isla มากขึ้น")
        # A character brings its own memories to another character's line too.
        pipeline.embed.assert_awaited()

    async def test_user_facts_are_available_without_exposing_legacy_relationship_scores(self):
        self.store.upsert_profile("alice", user_name="Alice", nickname=["ชาเขียว"],
                                  facts=[{"text": "Alice ชอบชา", "timestamp": utc_now(), "status": "confirmed"}])
        character = Character("nova", "Nova", ("Nova",), Path("nova.md"))
        with patch.object(pipeline, "load_characters", return_value=[
            Character("isla", "Isla", ("Isla",), Path("isla.md")), character,
        ]), patch.object(pipeline, "load_character_prompt", return_value="Nova prompt"):
            await pipeline.process_character_reply({
                "user_id": "alice", "user": "Alice", "text": "สวัสดี",
                "session_key": "group:99",
            }, character, SimpleNamespace(parts=[], summary="", file_names=[]))
        context = self.generate.await_args.args[1]
        prompt = self.generate.await_args.args[0]
        self.assertIn("ชาเขียว", context)
        self.assertIn("Alice ชอบชา", context)
        self.assertIn("ไม่มีคะแนน XP", prompt)
        self.assertNotIn("flirt_count", prompt)


    async def test_user_facts_and_accepted_nicknames_are_preserved_without_relationship_scores(self):
        self.generate.return_value = {
            "reply": "สวัสดี", "summary": "", "memory": "", "relationship": "",
            "relationships": [], "next_speaker_id": "", "mood": "สงบ",
            "color": 0x123456, "image": "", "rps": None,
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
        self.store.save_message("model", "เรียบร้อย", utc_now(), "group:9", None, "Isla",
                                "isla", reply_to_message_id="m1")
        rows = self.store.get_history(10, "group:9")
        index = pipeline._quote_index(rows)
        note = pipeline._reply_note(rows[-1], index, lambda target: target.get("user_name") or "ผู้ใช้")
        self.assertIn("ตอบกลับ Alice", note)
        self.assertTrue(row > 0)


class FrameVarietyTests(unittest.IsolatedAsyncioTestCase):
    """The catalogue says what each frame shows, and a frame is not repeated back to back."""

    async def asyncSetUp(self):
        import tempfile
        from pathlib import Path
        from aira.store import Store
        from aira import gemini as gemini_module
        self.gemini = gemini_module
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "frames.db")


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

    async def test_a_frame_outside_the_catalogue_is_not_used_at_all(self):
        from aira import gemini

        class FakeModels:
            async def generate_content(self, **_kwargs):
                return SimpleNamespace(text='{"mood":"เฉย","color":"#ffffff","image":"nope.png"}')

        client = SimpleNamespace(aio=SimpleNamespace(models=FakeModels()))
        with patch.object(gemini, "_live_client", return_value=client), \
             patch.object(gemini, "_image_names", return_value=["x.png"]):
            emotion = await gemini.describe_emotion("ok", "isla")
        # A picture that is not in the catalogue is not a face she can make.
        self.assertEqual(emotion["image"], "")


class PermissionTests(unittest.TestCase):
    def test_only_writing_costs_more_than_reading(self):
        from aira import permissions
        self.assertEqual(permissions.level_of_tool("read_file", {}), permissions.READ)
        self.assertEqual(permissions.level_of_tool("write_file", {}), permissions.WRITE)
        self.assertEqual(permissions.level_of_tool("send_file", {}), permissions.READ)






class ImageVarietyTests(unittest.IsolatedAsyncioTestCase):
    """The catalogue says what each frame shows, and a face does not repeat immediately."""

    async def asyncSetUp(self):
        from aira import gemini as gemini_module
        self.gemini = gemini_module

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


class AutonomyTurnTests(unittest.IsolatedAsyncioTestCase):
    """A turn the team starts itself has no user behind it and must still work."""

    async def asyncSetUp(self):
        import json as json_module
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "autonomy.db")

        async def responder(question, *args, **kwargs):
            return json_module.dumps({
                "reply": "ทำต่อแล้วค่ะ", "summary": "", "memory": "", "relationship": "",
                "relationships": [], "next_speaker_id": "", "mood": "ตั้งใจ",
                "color": "#112233", "image": "", "rps": None}, ensure_ascii=False)

        self.patches = [
            patch.object(pipeline, "store", self.store),
            patch("aira.assistant.respond", new=responder),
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

    async def test_an_autonomous_character_turn_runs_without_a_user_id(self):
        character = Character("isla", "Isla", ("Isla",), Path("isla.md"))
        result = await pipeline.process_character_reply({
            "session_key": "group:auto", "channel_id": "1", "text": "เรื่องที่คุยค้างไว้",
            "character_turn": True, "autonomy": True,
            "timestamp": utc_now(),
        }, character, input_saved=True)
        self.assertEqual(result["text"], "ทำต่อแล้วค่ะ")

class AutonomousContextTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "autonomy.db")
        self.generate = FakeResponder()
        self.patches = [
            patch.object(pipeline, "store", self.store),
            patch.object(pipeline, "load_characters", return_value=team()),
            patch.object(pipeline, "load_character_prompt", return_value="prompt"),
            patch("aira.assistant.respond", new=self.generate),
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

    async def test_an_opening_scene_creates_no_fake_user(self):
        character = team()[1]
        message = {
            "user_id": "0", "user": "ห้องแชท", "text": "",
            "session_key": "group:ambient", "timestamp": utc_now(),
            "character_turn": True, "ambient": True, "idle_minutes": 24,
            "scene": {"topic": "นัดวันพรุ่งนี้ที่ยังไม่มีใครตอบ", "tone": "ลังเล",
                      "beats": ["ไอส์ลาถามกลับว่านัดกี่โมง"]},
        }
        await pipeline.process_character_reply(message, character, input_saved=True)
        context = self.generate.await_args.args[1]
        self.assertIn("- เรื่อง: นัดวันพรุ่งนี้ที่ยังไม่มีใครตอบ", context)
        self.assertIsNone(self.store.get_profile("0"))
        self.assertEqual(self.store.get_character_relationship("isla", "0"), "ยังไม่เคยสร้างความสัมพันธ์")





class AddressFormsTest(unittest.TestCase):
    """The room must be handed the spellings a character actually answers to."""

    def test_every_character_carries_a_given_name(self) -> None:
        for character in load_characters():
            self.assertTrue(character.given_name, character.id)

    def test_the_block_lists_every_other_character_without_one_shared_ladder(self) -> None:
        characters = load_characters()
        speaker = next(item for item in characters if item.id == "isla")
        block = _address_context(speaker)
        for other in characters:
            if other.id == speaker.id:
                self.assertNotIn(other.given_name, block.split("วิธีเรียกคนอื่น")[0])
                continue
            self.assertIn(other.given_name, block)
        self.assertIn("วิธีเรียกคนอื่นเป็นนิสัยของคุณเอง", block)
        self.assertNotIn("ยังไม่สนิท", block)
        self.assertNotIn("ซัง", block)
        self.assertIn("ฉายา", block)

    def test_bocchi_is_reachable_by_all_three_forms(self) -> None:
        bocchi = next(item for item in load_characters() if item.id == "bocchi")
        self.assertEqual((bocchi.family_name, bocchi.given_name, bocchi.nickname),
                         ("โกโต", "ฮิโตริ", "บจจิ"))
