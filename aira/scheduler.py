from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable


@dataclass
class Pending:
    messages: list[dict] = field(default_factory=list)
    first_at: float = 0.0
    last_at: float = 0.0
    task: asyncio.Task | None = None


class MessageScheduler:
    def __init__(self, on_flush: Callable[[list[dict]], Awaitable[None]],
                 debounce_ms: int = 320, max_wait_ms: int = 1500):
        self.on_flush = on_flush
        self.debounce = max(0.01, debounce_ms / 1000)
        self.max_debounce = max(self.debounce, min(0.95, self.debounce + 0.62))
        self.max_wait = max(self.debounce, max_wait_ms / 1000)
        self.pending: dict[str, Pending] = {}
        self._flush_tasks: set[asyncio.Task] = set()
        self.closed = False

    def _schedule_flush(self, messages: list[dict]) -> None:
        task = asyncio.create_task(self._flush(messages))
        self._flush_tasks.add(task)
        task.add_done_callback(self._flush_tasks.discard)

    def _adaptive_delay(self, message: dict, gap: float) -> float:
        text = str(message.get("text") or "")
        gap = max(0.0, gap)
        size_adjustment = min(0.35, len(text) * 0.0011)
        cadence_adjustment = min(0.25, gap * 0.15)
        punctuation = 0.82 if text.rstrip().endswith(("?", "!", ".", "。", "？", "！")) else 1.0
        delay = self.debounce * punctuation + size_adjustment + cadence_adjustment
        return max(self.debounce * 0.55, min(self.max_debounce, delay))

    def push(self, message: dict) -> None:
        if self.closed:
            return
        key = message["session_key"]
        current = self.pending.get(key)
        if message.get("immediate"):
            if current:
                if current.task:
                    current.task.cancel()
                self.pending.pop(key, None)
                self._schedule_flush([*current.messages, message])
            else:
                self._schedule_flush([message])
            return
        now = time.monotonic()
        if current is None:
            current = Pending(first_at=now, last_at=now)
            gap = 0.0
            self.pending[key] = current
        else:
            gap = max(0.0, now - current.last_at)
        current.messages.append(message)
        if current.task:
            current.task.cancel()
        # First message uses a short settle window; subsequent fragments adapt to
        # message length and the sender's observed pause between messages.
        delay = self._adaptive_delay(message, gap)
        current.last_at = now
        remaining = max(0.0, self.max_wait - (now - current.first_at))
        current.task = asyncio.create_task(self._delayed_flush(key, min(delay, remaining)))

    async def _delayed_flush(self, key: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            self.flush(key)
        except asyncio.CancelledError:
            return

    def flush(self, key: str) -> None:
        current = self.pending.pop(key, None)
        if current is None:
            return
        if current.task and current.task is not asyncio.current_task():
            current.task.cancel()
        self._schedule_flush(current.messages)

    async def _flush(self, messages: list[dict]) -> None:
        try:
            await self.on_flush(messages)
        except Exception:
            import logging
            logging.getLogger("aira.scheduler").exception("Message flush failed")

    def take_pending(self, channel_id: str | None = None) -> list[dict]:
        """Hand over everything still waiting, oldest first, so it can ride along.

        The batches taken here are cancelled before their own timer fires: their
        messages are answered by the batch that is already being prepared, which is
        one request instead of several.
        """
        taken: list[Pending] = []
        for key in list(self.pending):
            current = self.pending.pop(key, None)
            if current is None:
                continue
            if channel_id is not None and any(
                    str(item.get("channel_id")) != str(channel_id) for item in current.messages):
                self.pending[key] = current
                continue
            if current.task and current.task is not asyncio.current_task():
                current.task.cancel()
            taken.append(current)
        taken.sort(key=lambda pending: pending.first_at)
        return [message for pending in taken for message in pending.messages]

    def interrupt_other_sessions(self, session_key: str) -> None:
        for key in list(self.pending):
            if key != session_key:
                self.flush(key)

    def flush_all(self) -> None:
        for key in list(self.pending):
            self.flush(key)

    def has_pending(self) -> bool:
        return bool(self.pending)

    def has_pending_session(self, session_key: str) -> bool:
        return session_key in self.pending

    def pending_count(self) -> int:
        return len(self.pending)

    async def close(self) -> None:
        self.closed = True
        self.flush_all()
        tasks = list(self._flush_tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
