import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aira.orchestrator import orchestrate_speaker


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
                       "resume_context": "",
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
                       "resume_context": "",
                   })):
            result = await orchestrate_speaker(
                self.cast, self.history, mode="character_continuation",
                previous_speaker_id="isla",
            )
        self.assertIsNone(result["speaker"])
        self.assertEqual(result["reason"], "บทสนทนาจบแล้ว")

    async def test_idle_opening_is_also_decided_by_the_same_orchestrator(self):
        with patch("aira.orchestrator.load_character_prompt", return_value="persona"), \
             patch("aira.orchestrator.gemini.generate_json",
                   new=AsyncMock(return_value={
                       "speaker_id": "rem", "reason": "มีเรื่องต่อจากบทสนทนาก่อน",
                       "resume_context": "เรื่องที่คุยค้างไว้",
                   })) as generate:
            result = await orchestrate_speaker(
                self.cast, self.history, mode="idle_opening",
                incoming={"user": "ห้องแชท", "ambient": True},
                idle_minutes=45, idle_reason="spontaneous",
            )
        self.assertIs(result["speaker"], self.cast[1])
        self.assertEqual(result["resume_context"], "เรื่องที่คุยค้างไว้")
        prompt = generate.await_args.args[1]
        self.assertIn('"mode":"idle_opening"', prompt)
        self.assertIn('"idle_minutes":45', prompt)

    async def test_unknown_character_id_is_not_replaced_by_a_local_choice(self):
        with patch("aira.orchestrator.load_character_prompt", return_value="persona"), \
             patch("aira.orchestrator.gemini.generate_json",
                   new=AsyncMock(return_value={
                       "speaker_id": "not-in-cast", "reason": "bad id",
                       "resume_context": "",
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
