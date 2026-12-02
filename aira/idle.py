"""When may the playwright start a new scene?

The room is not restarted on a fixed clock: the wait is drawn fresh every time, it
starts again whenever anything is said in the channel, and nobody starts a scene in
the middle of the night. What the scene is about is never decided here.
"""
from __future__ import annotations

import random
from datetime import datetime

# From the last message in the channel until the playwright may invent a scene.
FRESH_MIN_MINUTES = 10.0
FRESH_MAX_MINUTES = 30.0
QUIET_START_HOUR = 2
QUIET_END_HOUR = 5
DEAD_ROOM_MINUTES = 12 * 60


def part_of_day(now: datetime) -> str:
    """The label the playwright is given; what to do with it is its own decision."""
    if 5 <= now.hour < 12:
        return "morning"
    if 12 <= now.hour < 17:
        return "noon"
    if 17 <= now.hour < 22:
        return "evening"
    return "night"


def quiet_hours(now: datetime) -> bool:
    """The stretch of the night when no scene is started.

    Replies to a person are unaffected: this governs only the scenes nobody asked for.
    """
    return QUIET_START_HOUR <= now.hour < QUIET_END_HOUR


def idle_target_minutes(now: datetime, rng: random.Random | None = None) -> float:
    """How long this silence lasts before the playwright is asked for a scene."""
    generator = rng or random
    return generator.uniform(FRESH_MIN_MINUTES, FRESH_MAX_MINUTES)


def should_start(now: datetime, quiet_minutes: float, target_minutes: float) -> bool:
    """Whether the wait is over. Chance decides the wait, never whether to speak.

    A room that has been dead for half a day stays quiet: reviving it would be a
    performance for an empty room, not a scene between people.
    """
    if quiet_minutes < target_minutes:
        return False
    return quiet_minutes <= DEAD_ROOM_MINUTES
