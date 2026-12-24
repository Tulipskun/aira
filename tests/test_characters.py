import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aira import characters
from aira.characters import (
    CHAR_DIR, _validate, character_session_key, load_character, load_character_prompt, save_lily,
)


class CharacterTests(unittest.TestCase):
    def test_the_room_holds_only_lily(self):
        character = load_character()
        self.assertEqual(character.id, "lily")
        self.assertEqual(character.name, "Lily")
        self.assertGreater(len(load_character_prompt(character)), 300)

    def test_lily_is_reserved_but_never_cold(self):
        prompt = load_character_prompt(load_character())
        # Her gothic-bridal theme stays, and her quietness is shyness, not unfriendliness.
        self.assertIn("ชุดเจ้าสาวโกธิคสีขาว-ดำ", prompt)
        self.assertIn("กุหลาบขาว", prompt)
        self.assertIn("เรียกตัวเองว่า “ลิลลี่”", prompt)
        self.assertIn("ห้องนี้คือบ้านของลิลลี่", prompt)
        self.assertNotIn("เย็นและสงบ", prompt)
        self.assertNotIn("ดิฉัน", prompt)

    def test_lily_is_the_only_definition_on_disk(self):
        self.assertEqual(sorted(path.name for path in CHAR_DIR.glob("*.json")), ["lily.json"])
        self.assertEqual(sorted(path.name for path in (CHAR_DIR / "prompts").glob("*.md")),
                         ["lily.md"])

    def test_prompt_path_must_stay_inside_repository(self):
        with self.assertRaises(ValueError):
            _validate({"id": "x", "name": "X", "promptFile": "../../etc/passwd"}, "x.json")

    def test_color_is_read_from_the_definition(self):
        character = _validate({"id": "lily", "name": "Lily",
                               "promptFile": "prompts/lily.md", "color": "#C7A8E8"}, "lily.json")
        self.assertEqual(character.color, 0xC7A8E8)

    def test_lily_keeps_her_own_memory_namespace(self):
        self.assertEqual(character_session_key("group:9"), "group:9:character:lily")

    def test_saving_lily_rewrites_her_name_and_prompt(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            char_dir = root / "characters"
            (char_dir / "prompts").mkdir(parents=True)
            (char_dir / "lily.json").write_text(json.dumps({
                "id": "lily", "name": "Lily", "color": "#C7A8E8",
                "promptFile": "prompts/lily.md",
            }), "utf-8")
            with patch.object(characters, "CHAR_DIR", char_dir), \
                 patch.object(characters, "ROOT", root):
                save_lily("ลิลลี่", "บุคลิกใหม่")
                character = load_character()
                prompt = load_character_prompt(character)
            self.assertEqual(character.name, "ลิลลี่")
            self.assertEqual(character.color, 0xC7A8E8)
            self.assertEqual(prompt, "บุคลิกใหม่")


if __name__ == "__main__":
    unittest.main()
