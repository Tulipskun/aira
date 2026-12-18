import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aira import characters
from aira.characters import (
    CHAR_DIR, _validate, character_session_key, load_character, load_character_prompt, save_isla,
)


class CharacterTests(unittest.TestCase):
    def test_the_room_holds_only_isla(self):
        character = load_character()
        self.assertEqual(character.id, "isla")
        self.assertEqual(character.name, "Isla")
        self.assertGreater(len(load_character_prompt(character)), 300)

    def test_isla_is_the_only_definition_on_disk(self):
        self.assertEqual(sorted(path.name for path in CHAR_DIR.glob("*.json")), ["isla.json"])
        self.assertEqual(sorted(path.name for path in (CHAR_DIR / "prompts").glob("*.md")),
                         ["isla.md"])

    def test_prompt_path_must_stay_inside_repository(self):
        with self.assertRaises(ValueError):
            _validate({"id": "x", "name": "X", "promptFile": "../../etc/passwd"}, "x.json")

    def test_color_is_read_from_the_definition(self):
        character = _validate({"id": "isla", "name": "Isla",
                               "promptFile": "prompts/isla.md", "color": "#C7A8E8"}, "isla.json")
        self.assertEqual(character.color, 0xC7A8E8)

    def test_isla_keeps_her_own_memory_namespace(self):
        self.assertEqual(character_session_key("group:9"), "group:9:character:isla")

    def test_saving_isla_rewrites_her_name_and_prompt(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            char_dir = root / "characters"
            (char_dir / "prompts").mkdir(parents=True)
            (char_dir / "isla.json").write_text(json.dumps({
                "id": "isla", "name": "Isla", "color": "#C7A8E8",
                "promptFile": "prompts/isla.md",
            }), "utf-8")
            with patch.object(characters, "CHAR_DIR", char_dir), \
                 patch.object(characters, "ROOT", root):
                save_isla("ไอล่า", "บุคลิกใหม่")
                character = load_character()
                prompt = load_character_prompt(character)
            self.assertEqual(character.name, "ไอล่า")
            self.assertEqual(character.color, 0xC7A8E8)
            self.assertEqual(prompt, "บุคลิกใหม่")


if __name__ == "__main__":
    unittest.main()
