import unittest
from pathlib import Path

from aira.characters import (
    Character, _validate, find_mentioned_characters, resolve_character_speakers,
    character_session_key, load_character_prompt, load_characters,
)


class CharacterTests(unittest.TestCase):
    def test_the_team_is_three_assistants_with_distinct_jobs(self):
        characters = {item.id: item for item in load_characters()}
        self.assertEqual(set(characters), {"gemini-chan", "isla", "origami"})
        for slug, character in characters.items():
            self.assertTrue(character.assistant, slug)
            self.assertGreater(len(character.role), 5, f"{slug} has no role")
        roles = {item.id: item.role for item in characters.values()}
        self.assertEqual(len(set(roles.values())), 3)

    def test_every_prompt_is_written_for_its_own_job(self):
        characters = {item.id: item for item in load_characters()}
        prompts = {slug: load_character_prompt(characters[slug]) for slug in characters}
        for slug, prompt in prompts.items():
            self.assertGreater(len(prompt), 300, f"{slug} prompt is too thin")
        self.assertEqual(len(set(prompts.values())), 3)
        # A role prompt says what the job is and never turns into a character sheet.
        for slug, prompt in prompts.items():
            self.assertNotIn("ไทม์ไลน์", prompt, slug)
            self.assertNotIn("วันเกิด", prompt, slug)

    def test_a_role_is_read_from_the_definition(self):
        character = _validate({"id": "reviewer", "name": "Reviewer",
                               "promptFile": "prompts/origami.md",
                               "role": "ตรวจความปลอดภัย", "assistant": True}, "reviewer.json")
        self.assertEqual(character.role, "ตรวจความปลอดภัย")
        self.assertTrue(character.assistant)

    def test_prompt_path_must_stay_inside_repository(self):
        with self.assertRaises(ValueError):
            _validate({"id": "x", "name": "X", "promptFile": "../../etc/passwd"}, "x.json")

    def test_characters_may_speak_or_stay_silent(self):
        writer = Character("writer", "Writer", ("Writer",), Path("writer.md"))
        designer = Character("designer", "Designer", ("Designer",), Path("designer.md"))
        reviewer = Character("reviewer", "Reviewer", ("Reviewer",), Path("reviewer.md"))
        chars = [writer, designer, reviewer]
        self.assertEqual(resolve_character_speakers(chars, [], []), [])
        mentioned = find_mentioned_characters("Designer ช่วยหน่อย", chars)
        selected = resolve_character_speakers(chars, mentioned, ["writer", "reviewer"])
        self.assertEqual([x.id for x in selected], ["designer", "writer", "reviewer"])
        selected = resolve_character_speakers(chars, [], ["reviewer", "designer"])
        self.assertEqual([x.id for x in selected], ["reviewer", "designer"])

    def test_every_character_has_an_isolated_memory_namespace(self):
        self.assertEqual(character_session_key("group:9", "isla"), "group:9:character:isla")
        self.assertEqual(character_session_key("group:9", "origami"), "group:9:character:origami")


if __name__ == "__main__":
    unittest.main()
