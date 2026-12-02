from __future__ import annotations

import re
from collections.abc import Iterable


class ConversationOrchestrator:
    """Deterministic room-level control around probabilistic character generation.

    The model may express an invitation, but it does not own scheduling, fallback,
    interruption, or loop prevention. There is deliberately no turn-count ceiling.
    """

    def __init__(self, characters: Iterable, history: list[dict] | None = None):
        self.characters = {character.id: character for character in characters}
        self.history = history or []
        self._transitions: set[tuple[str, str]] = set()
        self._last_speaker = ""
        self._last_text = ""

    def initial_speakers(self, selected: list, *, human_message: bool) -> list:
        """Keep model-selected participants; deterministically prevent dead air for people."""
        if selected or not human_message or not self.characters:
            return selected

        last_spoken: dict[str, int] = {}
        for index, row in enumerate(self.history):
            if row.get("role") == "model" and row.get("character_id"):
                last_spoken[str(row["character_id"])] = index

        # Prefer the character who has had the longest turn; stable roster order breaks ties.
        roster = list(self.characters.values())
        roster.sort(key=lambda item: last_spoken.get(item.id, -1))
        return roster[:1]

    def next_speaker(self, current, response: dict):
        """Resolve a generated invitation while enforcing room-level turn rules."""
        target_id = str(response.get("next_speaker_id") or "").strip()
        target = self.characters.get(target_id)
        if target is None or target.id == current.id:
            return None

        transition = (current.id, target.id)
        # A repeated directed edge is a conversational cycle, not a reason to keep generating.
        if transition in self._transitions:
            return None

        text = self._normalize(response.get("text") or "")
        if not text or text == self._last_text:
            return None

        self._transitions.add(transition)
        self._last_speaker = current.id
        self._last_text = text
        return target

    @staticmethod
    def _normalize(value: str) -> str:
        return re.sub(r"\\s+", " ", str(value)).strip().casefold()
