import json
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





    async def test_a_normal_message_can_be_left_unanswered(self):
        with patch.object(pipeline, "decide_speakers",
                          new=AsyncMock(return_value={item.id: 0.1 for item in team()})) as decision:
            selected = await pipeline.select_characters({
                "text": "วันนี้อากาศดีจัง", "session_key": "group:quiet", "user_id": "1", "user": "Alice",
            })
        self.assertEqual(selected, [])
        decision.assert_awaited_once()

    async def test_a_directly_addressed_character_is_selected_from_independent_scores(self):
        scores = {"gemini-chan": 0.1, "isla": 0.92, "origami": 0.08}
        with patch.object(pipeline, "decide_speakers", new=AsyncMock(return_value=scores)):
            selected = await pipeline.select_characters({
                "text": "Isla ช่วยดูรูปนี้หน่อย", "session_key": "group:direct",
                "user_id": "1", "user": "Alice",
            })
        self.assertEqual([item.id for item in selected], ["isla"])

    async def test_a_room_message_can_have_more_than_one_natural_reply(self):
        scores = {"gemini-chan": 0.84, "isla": 0.79, "origami": 0.12}
        with patch.object(pipeline, "decide_speakers", new=AsyncMock(return_value=scores)):
            selected = await pipeline.select_characters({
                "text": "ทุกคนคิดยังไงกับเรื่องนี้", "session_key": "group:all",
                "user_id": "1", "user": "Alice",
            })
        self.assertEqual({item.id for item in selected}, {"gemini-chan", "isla"})

    async def test_a_failed_participation_decision_does_not_force_a_fallback_character(self):
        with patch.object(pipeline, "decide_speakers", new=AsyncMock(side_effect=RuntimeError("offline"))):
            selected = await pipeline.select_characters({
                "text": "สวัสดี", "session_key": "group:offline", "user_id": "1", "user": "Alice",
            })
        self.assertEqual(selected, [])

    async def test_another_bots_message_is_not_answered(self):
        selected = await pipeline.select_characters({
            "text": "มีใครอยู่ไหม", "session_key": "group:1", "user_id": "bot", "user": "Bot",
            "is_bot": True,
        })
        self.assertEqual(selected, [])



class FakeResponder:
    """Stands in for the live tool session: it records the call and returns the model's object.

    The pipeline sends the room context as the message and the character's rules as the system
    instruction, so the recorded call keeps prompt, context in that order for the tests.
    """

    def __init__(self):
        self.return_value = {
            "reply": "สวัสดี", "summary": "", "memory": "",
            "relationship": "เราเริ่มคุ้นเคยและคุยกันได้อย่างสบายใจ",
            "relationships": [], "next_speaker_id": "rem", "mood": "ดีใจ",
            "color": "#123456", "image": "", "rps": None,
        }
        self.await_args = None
        self.await_count = 0

    async def __call__(self, question, *args, **kwargs):
        self.await_count += 1
        self.await_args = SimpleNamespace(
            args=(kwargs.get("system_instruction", ""), question), kwargs=kwargs)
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


    def test_the_invented_material_is_remembered_so_it_is_not_reused(self):
        session = "group:material"
        self.store.mark_material(session, "ai", "ความรู้แปลก ๆ เรื่องปลาหมึกยักษ์")
        self.store.mark_material(session, "ai", "หนังที่เพิ่งเข้าฉายสัปดาห์นี้")
        recent = self.store.recent_materials(session)
        self.assertEqual(len(recent), 2)
        self.assertIn("ความรู้แปลก ๆ เรื่องปลาหมึกยักษ์", recent)

    async def test_a_greeting_opening_carries_the_moment_not_a_script(self):
        character = Character("origami", "Origami", ("Origami",), Path("origami.md"))
        message = {"user_id": "1", "user": "Yuuta", "text": "", "session_key": "group:quiet2",
                   "timestamp": utc_now(), "ambient": True, "idle_minutes": 90.0,
                   "idle_reason": "day_greeting", "part_of_day": "morning"}
        with patch.object(pipeline, "load_characters", return_value=[character]), \
             patch.object(pipeline, "load_character_prompt", return_value="prompt"), \
             patch.object(pipeline, "sample_memory") as sampled:
            await pipeline.process_character_reply(message, character, input_saved=True)
        context = self.generate.await_args.args[1]
        sampled.assert_not_called()
        self.assertIn("สถานะห้อง: ไม่มีเรื่องค้าง · ช่วงเวลาของวัน: morning", context)
        self.assertIn("สถานะ: ยังไม่มีใครทักทายกันในช่วงmorningนี้เลย", context)
        # Nothing is scripted for the character: no prewritten situation reaches her.
        self.assertNotIn("สถานการณ์", context)

    async def test_a_spontaneous_opening_is_fed_one_of_its_own_memories(self):
        character = Character("origami", "Origami", ("Origami",), Path("origami.md"))
        message = {"user_id": "1", "user": "Yuuta", "text": "", "session_key": "group:quiet3",
                   "timestamp": utc_now(), "ambient": True, "idle_minutes": 90.0,
                   "idle_reason": "spontaneous", "part_of_day": "evening"}
        with patch.object(pipeline, "load_characters", return_value=[character]), \
             patch.object(pipeline, "load_character_prompt", return_value="prompt"), \
             patch.object(pipeline, "sample_memory",
                          return_value="เคยสัญญากับคุณยูตะว่าจะไปดูดาวด้วยกัน") as sampled:
            await pipeline.process_character_reply(message, character, input_saved=True)
        context = self.generate.await_args.args[1]
        self.assertIn("เรื่องหนึ่งจากความทรงจำของคุณเอง: เคยสัญญากับคุณยูตะว่าจะไปดูดาวด้วยกัน",
                      context)
        sampled.assert_called_once()
        # The memory is chosen to differ from what the room is already discussing.
        self.assertIn("avoid", sampled.call_args.kwargs)

    async def test_a_character_that_repeats_itself_stays_silent(self):
        session = "group:echo"
        self.store.save_message("model", "ฉันอยู่ตรงนี้ มีธุระอะไรกับหน่วย AST หรือเปล่าคะ",
                                utc_now(), session, None, "Origami", None, None, "origami")
        self.generate.return_value = {
            "reply": "ฉันอยู่ตรงนี้ มีธุระอะไรกับหน่วย AST ไหมคะ", "summary": "",
            "memory": "", "relationship": "", "relationships": [], "next_speaker_id": "",
            "mood": "", "color": None, "image": "", "rps": None,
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
        self.assertEqual(result["text"], "")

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
                   "ambient": True, "idle_minutes": 24.0}
        with patch.object(pipeline, "load_characters", return_value=[character]), \
             patch.object(pipeline, "load_character_prompt", return_value="prompt"), \
             patch.object(pipeline, "embed", new=AsyncMock(return_value=[0.1])) as embedded:
            await pipeline.process_character_reply(message, character, input_saved=True)
        context = self.generate.await_args.args[1]
        self.assertIn("ห้องเงียบมา 24 นาที", context)
        self.assertIn("คุณกำลังเริ่มบทสนทนาเองตามธรรมชาติ", context)
        # An opener needs its own memories, unlike a character answering another character.
        embedded.assert_awaited()
        # The quiet room adds no fake user message to the transcript.
        rows = self.store.get_history(10, session)
        self.assertEqual([row["role"] for row in rows], ["user", "model"])

    async def test_transcript_shows_which_message_each_reply_answers(self):
        chars = [
            Character("isla", "Isla", ("Isla",), Path("isla.md")),
            Character("rem", "Rem", ("Rem",), Path("rem.md")),
        ]
        names = {item.id: item.name for item in chars}
        rows = [
            {"role": "model", "character_id": "rem", "user_name": "Rem", "text": "กำลังชงชาค่ะ",
             "discord_message_id": "card-1", "reply_to_message_id": "msg-1"},
            {"role": "user", "user_name": "Yuuta", "user_id": "1", "text": "งั้นขอถ้วยนึง",
             "discord_message_id": "msg-2", "reply_to_message_id": "card-1"},
        ]
        lines, trailing, last_speaker = pipeline._transcript_with_replies(rows, names)
        self.assertIn('Yuuta (ตอบกลับ Rem: "กำลังชงชาค่ะ"): งั้นขอถ้วยนึง', lines)
        self.assertEqual(trailing, 1)
        self.assertEqual(last_speaker, "rem")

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

    async def test_continuation_picks_the_character_the_line_points_at(self):
        chars = [
            Character("isla", "Isla", ("Isla",), Path("isla.md")),
            Character("rem", "Rem", ("Rem",), Path("rem.md")),
        ]
        speaker = chars[1]
        with patch.object(pipeline, "load_characters", return_value=chars), \
             patch.object(pipeline, "decide_speakers",
                          new=AsyncMock(return_value={"isla": 0.88})) as decision:
            chosen = await pipeline.decide_next_speaker(speaker, "ไอล่าว่าไงบ้าง", "group:9")
        self.assertEqual(chosen.id, "isla")
        self.assertNotIn("rem", decision.await_args.args[1])

    async def test_continuation_ends_when_nobody_is_interested(self):
        chars = [
            Character("isla", "Isla", ("Isla",), Path("isla.md")),
            Character("rem", "Rem", ("Rem",), Path("rem.md")),
        ]
        with patch.object(pipeline, "load_characters", return_value=chars), \
             patch.object(pipeline, "decide_speakers", new=AsyncMock(return_value={"isla": 0.2})):
            self.assertIsNone(await pipeline.decide_next_speaker(chars[1], "พอแล้วค่ะ", "group:9"))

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
        self.assertEqual(result["next_speaker_id"], "rem")
        self.assertEqual(self.generate.await_count, 1)
        prompt, context = self.generate.await_args.args[:2]
        self.assertIn("ไม่มีคะแนน XP", prompt)
        self.assertIn("mood", prompt)
        self.assertIn("select_image", prompt)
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
        lines, _, _ = pipeline._transcript_with_replies(
            self.store.get_history(10, "group:9"), {"isla": "Isla"})
        self.assertTrue(any("ตอบกลับ Alice" in line for line in lines), lines)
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

    async def test_a_task_turn_runs_without_a_user_id(self):
        character = Character("isla", "Isla", ("Isla",), Path("isla.md"))
        result = await pipeline.process_character_reply({
            "session_key": "group:auto", "channel_id": "1", "text": "งานค้าง [abc] เขียนรายงาน",
            "request": "ทำงานค้างต่อ", "character_turn": True, "autonomy": True,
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

    async def test_spontaneous_memory_sampling_never_crosses_user_boundaries(self):
        session = "group:memory:character:isla"
        self.store.db.execute(
            "INSERT INTO semantic_memories(id,text,embedding_json,user_id,timestamp,session_key,metadata_json) "
            "VALUES(?,?,?,?,?,?,?)",
            ("a", "Alice likes astronomy", "[]", "alice", utc_now(), session, "{}"),
        )
        self.store.db.execute(
            "INSERT INTO semantic_memories(id,text,embedding_json,user_id,timestamp,session_key,metadata_json) "
            "VALUES(?,?,?,?,?,?,?)",
            ("b", "Bob likes football", "[]", "bob", utc_now(), session, "{}"),
        )
        self.assertEqual(pipeline.sample_memory(session, user_id="alice"), "Alice likes astronomy")
        self.assertEqual(pipeline.sample_memory(session, user_id="bob"), "Bob likes football")
        self.assertEqual(pipeline.sample_memory(session), "")

    async def test_an_ambient_opening_uses_pending_context_without_creating_a_fake_user(self):
        character = team()[1]
        message = {
            "user_id": "0", "user": "ห้องแชท", "text": "",
            "session_key": "group:ambient", "timestamp": utc_now(),
            "character_turn": True, "ambient": True, "idle_reason": "pending",
            "idle_minutes": 24, "open_thread": "ยังไม่มีใครตอบคำถามเรื่องนัดวันพรุ่งนี้",
        }
        with patch.object(pipeline, "sample_memory") as sampled:
            await pipeline.process_character_reply(message, character, input_saved=True)
        context = self.generate.await_args.args[1]
        self.assertIn("เรื่องที่ค้างไว้จากการคุยครั้งก่อน", context)
        self.assertIn("คำถามเรื่องนัดวันพรุ่งนี้", context)
        self.assertIsNone(self.store.get_profile("0"))
        self.assertEqual(self.store.get_character_relationship("isla", "0"), "ยังไม่เคยสร้างความสัมพันธ์")
        sampled.assert_not_called()

    async def test_read_only_workspace_tools_do_not_create_review_tasks_but_writes_do(self):
        async def respond(question, session_key, character, channel, on_tool, next_input=None, **kwargs):
            tool = "read_file" if session_key.endswith("readonly") else "write_file"
            await on_tool(character, f'{tool}("src/main.py")')
            return json.dumps({
                "reply": "ตรวจไฟล์แล้วค่ะ", "summary": "", "memory": "",
                "relationship": "", "relationships": [], "next_speaker_id": "",
                "mood": "", "color": None, "image": "", "rps": None,
            }, ensure_ascii=False)

        with patch("aira.assistant.respond", new=respond):
            readonly = await pipeline.process_character_reply({
                "user_id": "42", "user": "Alice", "text": "อ่านไฟล์ให้หน่อย",
                "session_key": "group:readonly", "timestamp": utc_now(),
            }, team()[0])
            written = await pipeline.process_character_reply({
                "user_id": "42", "user": "Alice", "text": "แก้ไฟล์ให้หน่อย",
                "session_key": "group:written", "timestamp": utc_now(),
            }, team()[0])
        self.assertEqual(readonly["tools"], ["read_file"])
        self.assertEqual(self.store.open_tasks("group:readonly"), [])
        self.assertEqual(written["tools"], ["write_file"])
        self.assertEqual(len(self.store.open_tasks("group:written")), 1)

    async def test_a_handoff_receives_the_original_request_and_open_task_id(self):
        session = "group:handoff-context"
        self.store.add_task("task-123", session, "เพิ่ม regression test", "", utc_now())
        self.store.set_task_status("task-123", "reviewing", owner="gemini-chan",
                                   evidence="แก้โค้ดด้วย edit_file")
        message = {
            "user_id": "0", "user": "Gemini-chan", "text": "เพิ่มโค้ดแล้ว",
            "session_key": session, "timestamp": utc_now(),
            "character_turn": True, "handoff": True,
            "request": "เพิ่ม regression test ให้ฟังก์ชัน parser",
            "role": "รีวิวโค้ด", "trigger_character": "Gemini-chan",
            "trigger_character_id": "gemini-chan",
        }
        await pipeline.process_character_reply(message, team()[2], input_saved=True)
        context = self.generate.await_args.args[1]
        self.assertIn("คำขอเดิมจากผู้ใช้: เพิ่ม regression test ให้ฟังก์ชัน parser", context)
        self.assertIn("[task-123] เพิ่ม regression test — reviewing", context)
        self.assertIn("update_task", context)
        self.assertIsNone(self.store.get_profile("0"))
