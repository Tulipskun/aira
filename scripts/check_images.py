"""Check every deployed character frame with Gemini and print one line per frame.

Three things are checked at once, because they fail independently: whether the head is whole,
whether the person in the picture is the character whose folder it sits in, and how the picture is
framed. Nothing is deleted here; the frames that fail are named so a person decides.

    PYTHONPATH=. .venv/bin/python scripts/check_images.py            # every character
    PYTHONPATH=. .venv/bin/python scripts/check_images.py rem isla   # only these
"""

from __future__ import annotations

import asyncio
import base64
import io
import os
import re
import sys
from pathlib import Path

from PIL import Image

from aira import gemini

ROOT = Path(__file__).resolve().parent.parent
IMAGES = Path(os.environ.get("AIRA_CHECK_DIR") or ROOT / "images")
BATCH = 6
PER_CALL_PIXELS = 900

WHO = {
    "isla": "Isla from Plastic Memories (long white hair, red eyes, white and navy uniform)",
    "rem": "Rem from Re:Zero (short light-blue hair over one eye, blue eyes, maid outfit, and in her "
           "oni form a single horn on her forehead with blood — both forms are Rem)",
    "bocchi": "Hitori Gotoh, Bocchi, from Bocchi the Rock (pink hair, pink tracksuit, guitar)",
    "origami": "Tobiichi Origami from Date A Live (short white hair, blue eyes, AST uniform)",
}

QUESTION = """Look at each numbered picture and answer with exactly one line per picture, nothing else:

index: head=whole|cut same=yes|no framing=bust|face|full|other

head=whole means the top of the head is inside the frame; cut means the crown or the chin is
outside it. same=yes only when the person is clearly {who}; same=no for anybody else, for an
unclear picture, or for a picture with no person. framing describes what the picture shows."""

LINE = re.compile(
    r"^\s*(\d+)\s*:\s*head\s*=\s*(whole|cut)\s+same\s*=\s*(yes|no)\s+"
    r"framing\s*=\s*(bust|face|full|other)", re.IGNORECASE | re.MULTILINE)


def thumbnail(path: Path) -> str:
    with Image.open(path) as image:
        picture = image.convert("RGB")
        scale = min(1.0, PER_CALL_PIXELS / max(picture.size))
        if scale < 1.0:
            picture = picture.resize((int(picture.width * scale), int(picture.height * scale)),
                                     Image.LANCZOS)
        buffer = io.BytesIO()
        picture.save(buffer, "JPEG", quality=88)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


async def ask(who: str, chunk: list[Path]) -> dict[int, tuple[str, str, str]]:
    parts: list[dict] = []
    for index, path in enumerate(chunk):
        parts.append({"type": "text", "text": f"IMAGE index={index + 1}"})
        parts.append({"type": "image", "data": thumbnail(path), "mime_type": "image/jpeg"})
    try:
        answer = await gemini.generate_text("gemini1", QUESTION.format(who=who),
                                            "You inspect pictures and answer in lines only.",
                                            media_parts=parts)
    except Exception as error:                       # noqa: BLE001
        print(f"  call failed: {type(error).__name__}: {str(error)[:80]}")
        return {}
    return {int(match.group(1)) - 1: (match.group(2).lower(), match.group(3).lower(),
                                      match.group(4).lower())
            for match in LINE.finditer(answer or "")}


async def check(slug: str) -> int:
    folder = IMAGES / slug
    files = sorted(folder.glob("*.jpg"))
    if not files:
        print(f"{slug}: no frames")
        return 0
    who = WHO.get(slug, slug)
    problems = 0
    print(f"== {slug} ({len(files)} frames)")
    for start in range(0, len(files), BATCH):
        chunk = files[start:start + BATCH]
        answers = await ask(who, chunk)
        for index, path in enumerate(chunk):
            result = answers.get(index)
            if result is None:
                print(f"  {path.name}: no answer")
                problems += 1
                continue
            head, same, framing = result
            bad = head == "cut" or same == "no"
            problems += 1 if bad else 0
            print(f"  {path.name}: head={head} same={same} framing={framing}"
                  + ("   <-- fix" if bad else ""))
    return problems


async def main(slugs: list[str]) -> int:
    chosen = slugs or sorted(p.name for p in IMAGES.iterdir() if p.is_dir())
    total = 0
    for slug in chosen:
        total += await check(slug)
    print(f"\n{total} frame(s) need attention")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
