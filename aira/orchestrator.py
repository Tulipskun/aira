from __future__ import annotations

import re
from collections.abc import Iterable


class ConversationOrchestrator:
    """Deterministic room-level control around probabilistic character generation.

    The model can recommend a recipient, but the controller owns fallback selection,
    turn rotation, interruption, and cycle prevention. It can also route an unanswered
    room-wide question without requiring a model-generated next_speaker_id.
    """

    ROOM_QUESTION = re.compile(
        r"(?:ทุกคน|ทุกตัว|ทั้งห้อง|พวกเธอ|พวกคุณ|ใครเห็นด้วย|ทุกคนคิด|"
        r"ทุกคนว่า|คิดเห็นยังไง|ว่าไงกันบ้าง)",
        re.IGNORECASE,
    )
    QUESTION = re.compile(r"(?:[?？]|ไหม|หรือเปล่า|ยังไง|ว่าไง|คิดว่า)", re.IGNORECASE)

    def __init__(self, characters: Iterable, history: list[dict] | None = None):
        self.characters = {character.id: character for character in characters}
        self.history = history or []
        self._transitions: set[tuple[str, str]] = set()
        self._last_text = ""
        self._turn_order = {
            str(row.get("character_id")): index
            for index, row in enumerate(self.history)
            if row.get("role") == "model" and row.get("character_id")
        }
        self._turn_index = len(self.history)

    def initial_speakers(self, selected: list, *, human_message: bool) -> list:
        """Keep model-selected participants; deterministically prevent dead air for people."""
        if selected or not human_message or not self.characters:
            return selected
        return [self._least_recent(exclude=set())]

    def next_speaker(self, current, response: dict):
        """Route the next turn from invitations or unanswered room-wide questions."""
        text = str(response.get("text") or "").strip()
        normalized = self._normalize(text)
        if not normalized or normalized == self._last_text:
            return None

        target_id = str(response.get("next_speaker_id") or "").strip()
        target = self.characters.get(target_id) if target_id else None
        if target is None:
            target = self._mentioned_character(text, exclude=current.id)
        if target is None and self.ROOM_QUESTION.search(text) and self.QUESTION.search(text):
            target = self._least_recent(exclude={current.id})
        if target is None or target.id == current.id:
            return None

        transition = (current.id, target.id)
        if transition in self._transitions:
            return None

        self._transitions.add(transition)
        self._last_text = normalized
        self._turn_index += 1
        self._turn_order[current.id] = self._turn_index
        return target

    def _mentioned_character(self, text: str, *, exclude: str):
        normalized = self._normalize(text)
        matches = []
        for character in self.characters.values():
            if character.id == exclude:
                continue
            aliases = [getattr(character, "name", ""), *getattr(character, "aliases", ())]
            if any(alias and self._normalize(alias) in normalized for alias in aliases):
                matches.append(character)
        return matches[0] if len(matches) == 1 else None

    def _least_recent(self, *, exclude: set[str]):
        candidates = [item for item in self.characters.values() if item.id not in exclude]
        if not candidates:
            return None
        return min(candidates, key=lambda item: self._turn_order.get(item.id, -1))

    @staticmethod
    def _normalize(value: str) -> str:
        return re.sub(r"\s+", " ", str(value)).strip().casefold()
