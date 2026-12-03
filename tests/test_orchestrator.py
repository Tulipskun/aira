import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aira.orchestrator import orchestrate_scene, orchestrate_speaker


def character(character_id):
    return SimpleNamespace(
        id=character_id,
        name=character_id.title(),
        aliases=(character_id.title(),),
        role=f"role for {character_id}",
    )


class AiConversationOrchestratorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        relationship_patch = patch(
            "aira.orchestrator.store.get_character_pair_relationships", return_value={})
        relationship_patch.start()
        self.addCleanup(relationship_patch.stop)
        self.cast = [character(value) for value in ("isla", "rem", "origami", "bocchi", "nova")]
        self.history = [
            {"role": "user", "user_name": "Alice", "text": "ทุกคนคิดยังไง?"},
            {"role": "model", "character_id": "isla", "text": "ฉันคิดว่า..."},
        ]

    async def test_orchestrator_is_the_only_source_of_the_selected_speaker(self):
        with patch("aira.orchestrator.load_character_prompt", side_effect=lambda item: f"persona:{item.id}"), \
             patch("aira.orchestrator.gemini.generate_json",
                   new=AsyncMock(return_value={
                       "speaker_id": "origami", "reason": "เธอมีมุมมองที่ยังไม่ได้พูด",
                                          })) as generate:
            result = await orchestrate_speaker(
                self.cast, self.history, mode="human_message",
                incoming={"user": "Alice", "text": "ทุกคนคิดยังไง?"},
            )
        self.assertIs(result["speaker"], self.cast[2])
        generate.assert_awaited_once()
        prompt = generate.await_args.args[1]
        self.assertIn('"mode":"human_message"', prompt)
        self.assertIn("persona:origami", prompt)
        self.assertIn("ทุกคนคิดยังไง?", prompt)

    async def test_orchestrator_can_choose_silence_without_local_fallback(self):
        with patch("aira.orchestrator.load_character_prompt", return_value="persona"), \
             patch("aira.orchestrator.gemini.generate_json",
                   new=AsyncMock(return_value={
                       "speaker_id": "", "reason": "บทสนทนาจบแล้ว",
                                          })):
            result = await orchestrate_speaker(
                self.cast, self.history, mode="character_continuation",
                previous_speaker_id="isla",
            )
        self.assertIsNone(result["speaker"])
        self.assertEqual(result["reason"], "บทสนทนาจบแล้ว")

    async def test_the_playwright_invents_a_scene_and_leaves_the_lines_to_the_cast(self):
        with patch("aira.orchestrator.load_character_prompt", return_value="persona"), \
             patch("aira.orchestrator.gemini.generate_json",
                   new=AsyncMock(return_value={
                       "speaker_id": "rem", "topic": "ใครทำแก้วแตกในครัว",
                       "tone": "ขบขัน", "beats": ["เรมเจอเศษแก้ว", "ทุกคนช่วยกันเก็บ"],
                   })) as generate:
            plan = await orchestrate_scene(
                self.cast, self.history, quiet_minutes=17, part_of_day="evening")
        self.assertIs(plan["speaker"], self.cast[1])
        self.assertEqual(plan["scene"]["topic"], "ใครทำแก้วแตกในครัว")
        self.assertEqual(plan["scene"]["tone"], "ขบขัน")
        self.assertEqual(plan["scene"]["beats"], ["เรมเจอเศษแก้ว", "ทุกคนช่วยกันเก็บ"])
        prompt = generate.await_args.args[1]
        self.assertIn('"quiet_minutes":17', prompt)
        self.assertIn('"part_of_day":"evening"', prompt)
        self.assertIn("persona", prompt)
        instruction = generate.await_args.args[2]
        # The playwright is told to write the structure, never the dialogue.
        self.assertIn("ไม่ใช่เขียนบทพูด", instruction)

    async def test_the_playwright_is_told_what_today_has_already_staged(self):
        with patch("aira.orchestrator.load_character_prompt", return_value="persona"), \
             patch("aira.orchestrator.gemini.generate_json",
                   new=AsyncMock(return_value={"speaker_id": "isla", "topic": "ชงชาให้กันอีกรอบ",
                                               "tone": "อบอุ่น", "beats": ["ไอส์ลาชวนจิบชา"]})) as generate:
            await orchestrate_scene(
                self.cast, self.history, quiet_minutes=22, part_of_day="morning",
                scenes_today=[{"topic": "อรุณสวัสดิ์ยามเช้า", "speaker_id": "gemini-chan"}])
        prompt = generate.await_args.args[1]
        self.assertIn("อรุณสวัส", prompt)
        self.assertIn('"scenes_today"', prompt)
        instruction = generate.await_args.args[2]
        self.assertIn("ห้ามทักทายซ้ำ", instruction)

    async def test_a_scene_without_a_speaker_from_the_cast_is_an_error(self):
        with patch("aira.orchestrator.load_character_prompt", return_value="persona"), \
             patch("aira.orchestrator.gemini.generate_json",
                   new=AsyncMock(return_value={"speaker_id": "", "topic": "t", "tone": "x",
                                               "beats": ["a"]})):
            with self.assertRaisesRegex(RuntimeError, "not in the cast"):
                await orchestrate_scene(self.cast, self.history, quiet_minutes=12,
                                        part_of_day="night")

    async def test_unknown_character_id_is_not_replaced_by_a_local_choice(self):
        with patch("aira.orchestrator.load_character_prompt", return_value="persona"), \
             patch("aira.orchestrator.gemini.generate_json",
                   new=AsyncMock(return_value={
                       "speaker_id": "not-in-cast", "reason": "bad id",
                                          })):
            result = await orchestrate_speaker(self.cast, self.history, mode="human_message")
        self.assertIsNone(result["speaker"])

    async def test_orchestrator_failure_is_not_hidden_by_a_deterministic_fallback(self):
        with patch("aira.orchestrator.load_character_prompt", return_value="persona"), \
             patch("aira.orchestrator.gemini.generate_json",
                   new=AsyncMock(side_effect=RuntimeError("model unavailable"))):
            with self.assertRaisesRegex(RuntimeError, "model unavailable"):
                await orchestrate_speaker(self.cast, self.history, mode="human_message")


if __name__ == "__main__":
    unittest.main()
