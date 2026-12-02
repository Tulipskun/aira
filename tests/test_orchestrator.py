import unittest
from types import SimpleNamespace

from aira.orchestrator import ConversationOrchestrator


def character(character_id):
    return SimpleNamespace(id=character_id, name=character_id.title(), aliases=(character_id.title(),))


class ConversationOrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.cast = [character(value) for value in ("isla", "rem", "origami", "bocchi", "nova", "hitori")]

    def test_human_message_gets_a_deterministic_speaker_when_model_selects_nobody(self):
        controller = ConversationOrchestrator(self.cast, history=[
            {"role": "model", "character_id": "isla"},
            {"role": "model", "character_id": "rem"},
            {"role": "model", "character_id": "origami"},
        ])
        chosen = controller.initial_speakers([], human_message=True)
        self.assertEqual([item.id for item in chosen], ["bocchi"])

    def test_model_selection_is_respected_without_forcing_extra_characters(self):
        controller = ConversationOrchestrator(self.cast)
        chosen = controller.initial_speakers([self.cast[1]], human_message=True)
        self.assertEqual(chosen, [self.cast[1]])

    def test_bot_and_ambient_turns_are_not_forced_to_speak(self):
        controller = ConversationOrchestrator(self.cast)
        self.assertEqual(controller.initial_speakers([], human_message=False), [])

    def test_conversation_can_continue_beyond_four_turns_without_a_hop_limit(self):
        controller = ConversationOrchestrator(self.cast)
        speakers = self.cast
        for current, target in zip(speakers, speakers[1:]):
            self.assertIs(controller.next_speaker(
                current, {"text": f"ประเด็นใหม่จาก {current.id}", "next_speaker_id": target.id}),
                target)

    def test_controller_routes_a_room_question_without_model_handoff(self):
        controller = ConversationOrchestrator(self.cast, history=[
            {"role": "model", "character_id": "isla"},
            {"role": "model", "character_id": "rem"},
            {"role": "model", "character_id": "origami"},
        ])
        # Isla asks the room. The controller, not next_speaker_id, chooses the
        # least-recently-spoken eligible character.
        chosen = controller.next_speaker(
            self.cast[0],
            {"text": "ทุกคนคิดยังไงกับเรื่องนี้?", "next_speaker_id": ""},
        )
        self.assertEqual(chosen.id, "bocchi")

    def test_controller_routes_a_named_character_without_model_handoff(self):
        controller = ConversationOrchestrator(self.cast)
        chosen = controller.next_speaker(
            self.cast[0],
            {"text": "Rem คิดเหมือนกันไหม?", "next_speaker_id": ""},
        )
        self.assertEqual(chosen.id, "rem")

    def test_repeated_directed_cycle_is_stopped_by_the_controller(self):
        controller = ConversationOrchestrator(self.cast)
        self.assertIs(controller.next_speaker(
            self.cast[0], {"text": "ถาม Rem", "next_speaker_id": "rem"}), self.cast[1])
        self.assertIs(controller.next_speaker(
            self.cast[1], {"text": "ถาม Origami", "next_speaker_id": "origami"}), self.cast[2])
        self.assertIs(controller.next_speaker(
            self.cast[2], {"text": "กลับไปหา Isla", "next_speaker_id": "isla"}), self.cast[0])
        self.assertIsNone(controller.next_speaker(
            self.cast[0], {"text": "วนกลับไป Rem อีกครั้ง", "next_speaker_id": "rem"}))

    def test_invalid_self_and_missing_invitations_end_the_exchange(self):
        controller = ConversationOrchestrator(self.cast)
        self.assertIsNone(controller.next_speaker(
            self.cast[0], {"text": "จบแล้ว", "next_speaker_id": "isla"}))
        self.assertIsNone(controller.next_speaker(
            self.cast[0], {"text": "จบแล้ว", "next_speaker_id": "missing"}))


if __name__ == "__main__":
    unittest.main()
