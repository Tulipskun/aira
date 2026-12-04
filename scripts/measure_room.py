"""Read the room back and print what it sounds like.

Everything here is measured from messages the cast actually sent — no model calls, so it can be
run any time. The numbers answer the three habits we keep fixing: length spread, repeated
openings, parallel turns.
"""

from __future__ import annotations

import argparse
import re
import statistics as stats
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aira.characters import load_characters  # noqa: E402
from aira.config import config  # noqa: E402
from aira.pipeline import opening_of  # noqa: E402
from aira.store import group_session_key, store  # noqa: E402


def _replies(channel_id: str, since: datetime) -> list[dict]:
    session_key = group_session_key(channel_id)
    rows = store.db.execute(
        "SELECT character_id, text, timestamp FROM messages "
        "WHERE session_key=? AND role='model' AND timestamp >= ? ORDER BY id",
        (session_key, since.strftime("%Y-%m-%dT%H:%M"))).fetchall()
    return [dict(row) for row in rows]


def _overlap(left: str, right: str) -> float:
    a = " ".join(left.split())
    b = " ".join(right.split())
    if not a or not b:
        return 0.0
    marks = [ch for ch in ".,!?…" if ch in a]
    head = a.split(marks[0])[0] if marks else a
    return 1.0 if head and head in b else 0.0


def _names(rows: list[dict]) -> list[str]:
    """Every canonical Thai form the room may use, and how often each one was said."""
    body = " ".join(" ".join(row["text"].split()) for row in rows)
    counts = []
    for char in load_characters():
        forms = [char.family_name, char.given_name, char.nickname]
        said = {form: body.count(form) for form in dict.fromkeys(forms) if form}
        if said:
            counts.append(f"{char.id}: " + " · ".join(f"{form} {count}" for form, count in said.items()))
        romanised = [alias for alias in char.aliases
                     if alias.isascii() and body.count(alias)]
        if romanised:
            counts.append(f"{char.id} (romaji): " + " · ".join(
                f"{alias} {body.count(alias)}" for alias in romanised[:3]))
    return counts


def _romaji(rows: list[dict]) -> list[str]:
    """Latin spellings the room fell back on, which means it had no Thai form to reach for."""
    body = " ".join(" ".join(row["text"].split()) for row in rows)
    found = []
    for char in load_characters():
        said = [alias for alias in char.aliases
                if alias.isascii() and len(alias) > 3 and re.search(
                    rf"(?<![A-Za-z]){re.escape(alias)}(?![A-Za-z])", body)]
        if said:
            found.append(f"{char.id}: " + " · ".join(f"{alias} x{body.count(alias)}" for alias in said))
    return found


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--channel", default="1575139598865014854")
    parser.add_argument("--hours", type=float, default=24.0)
    args = parser.parse_args()

    tz = ZoneInfo(config.timezone)
    since = datetime.now(timezone.utc) - timedelta(hours=args.hours)
    rows = _replies(args.channel, since)
    if not rows:
        print(f"no replies in the last {args.hours:g} h")
        return

    lengths = [len(" ".join(row["text"].split())) for row in rows]
    openings = [opening_of(row["text"], 8) for row in rows]
    session_key = group_session_key(args.channel)
    scenes = [scene for scene in store.scenes_today(session_key, datetime.now(tz).date().isoformat())]
    topics = [" ".join(str(scene["topic"]).split()) for scene in scenes]
    repeats = len(topics) - len(set(topics))
    questions = sum(1 for row in rows if "?" in row["text"])
    parallel = [row for row in rows if any(
        _overlap(row["text"], other["text"]) and other["character_id"] != row["character_id"]
        for other in rows if other is not row)]

    print(f"replies {len(rows)} in {args.hours:g} h")
    print(f"length   mean {stats.mean(lengths):.0f} · sd {stats.pstdev(lengths):.0f} "
          f"· min {min(lengths)} · max {max(lengths)}")
    print(f"openings {len(set(openings))} distinct of {len(openings)}")
    for opening, count in sorted(
            ((opening, openings.count(opening)) for opening in set(openings)), key=lambda pair: -pair[1])[:3]:
        if count > 1:
            print(f"  x{count} {opening}")
    print(f"questions {questions}/{len(rows)} turns")
    print(f"parallel turns (echoing another speaker) {len(parallel)}")
    print(f"topics today {len(set(topics))} distinct of {len(topics)} staged · repeats {repeats}")
    for topic, count in sorted(
            ((topic, topics.count(topic)) for topic in set(topics)), key=lambda pair: -pair[1])[:3]:
        if count > 1:
            print(f"  x{count} {topic[:70]}")
    print("romaji")
    for line in _romaji(rows) or ["  the room stayed in Thai"]:
        print("  " + line)
    print("names")
    for line in _names(rows) or ["  no character names said"]:
        print("  " + line)
    store.close()


if __name__ == "__main__":
    main()
