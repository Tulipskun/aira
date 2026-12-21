from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .config import ROOT

CHAR_DIR = ROOT / "characters"
LILY_ID = "lily"
DEFAULT_COLOR = 0x7C6EE6


@dataclass(frozen=True)
class Character:
    id: str
    name: str
    prompt_file: Path
    color: int = DEFAULT_COLOR


def _validate(value: object, filename: str) -> Character:
    if not isinstance(value, dict):
        raise ValueError(f"Invalid character definition: {filename}")
    character_id = value.get("id")
    name = value.get("name")
    prompt = value.get("promptFile")
    if not isinstance(character_id, str) or not re.fullmatch(r"[a-z0-9_-]{1,32}", character_id):
        raise ValueError(f"Invalid character id: {filename}")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"Invalid character name: {filename}")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError(f"Invalid promptFile: {filename}")
    prompt_path = (CHAR_DIR / prompt).resolve()
    if prompt_path != ROOT and ROOT not in prompt_path.parents:
        raise ValueError(f"Character prompt escapes project directory: {filename}")
    color = value.get("color", DEFAULT_COLOR)
    if isinstance(color, str):
        raw = color.strip().lstrip("#")
        if not re.fullmatch(r"[0-9a-fA-F]{6}", raw):
            raise ValueError(f"Invalid color: {filename}")
        color = int(raw, 16)
    if not isinstance(color, int) or not 0 <= color <= 0xFFFFFF:
        raise ValueError(f"Invalid color: {filename}")
    return Character(character_id, name.strip(), prompt_path, color)


def load_character() -> Character:
    """Lily, read fresh from disk so an edit in the Control Panel applies on the next turn."""
    path = CHAR_DIR / f"{LILY_ID}.json"
    character = _validate(json.loads(path.read_text("utf-8")), path.name)
    if character.id != LILY_ID:
        raise ValueError(f"The character definition must be {LILY_ID}: {path.name}")
    return character


def load_character_prompt(character: Character) -> str:
    return character.prompt_file.read_text("utf-8").strip()


def character_session_key(session_key: str) -> str:
    """Lily's own memory namespace inside a room."""
    return f"{session_key}:character:{LILY_ID}"


def save_lily(name: str, prompt: str) -> None:
    """Rewrite Lily's name and prompt from the Discord Control Panel."""
    if not name.strip():
        raise ValueError("ชื่อตัวละครห้ามว่าง")
    if not prompt.strip():
        raise ValueError("บุคลิก / System Prompt ห้ามว่าง")
    prompt_path = CHAR_DIR / "prompts" / f"{LILY_ID}.md"
    prompt_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_path.write_text(prompt.strip() + "\n", encoding="utf-8")
    definition_path = CHAR_DIR / f"{LILY_ID}.json"
    definition = json.loads(definition_path.read_text("utf-8"))
    definition["name"] = name.strip()
    definition_path.write_text(
        json.dumps(definition, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
