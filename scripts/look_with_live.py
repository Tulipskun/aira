"""Ask gemini-4-live what it sees in a picture, and read the answer off its speech.

The Live models answer with audio rather than text, so the image goes up on the socket and
the words come back through the output transcription. No search tool is attached: on this
key a grounded Live request is refused (1011), and a picture needs no web anyway.
"""

from __future__ import annotations

import argparse
import asyncio
import mimetypes
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from google.genai import types  # noqa: E402

from aira import gemini  # noqa: E402

DEFAULT_MODEL = "gemini-4-live"
MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
        ".webp": "image/webp", ".gif": "image/gif"}


async def look(path: Path, question: str, model: str, level: str,
               quiet_seconds: float = 6.0) -> str:
    """The frame's own words about the picture, in Thai, as the model spoke them."""
    mime = MIME.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] or "image/jpeg"
    client = gemini.live_client("gemini1")
    words: list[str] = []
    async with client.aio.live.connect(model=model, config=types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            output_audio_transcription=types.AudioTranscriptionConfig(),
            thinking_config=types.ThinkingConfig(thinking_level=level))) as session:
        await session.send_client_content(
            turns=types.Content(role="user", parts=[
                types.Part.from_bytes(data=path.read_bytes(), mime_type=mime),
                types.Part.from_text(text=question),
            ]),
            turn_complete=True)
        stream = session.receive()
        done_at = None
        while True:
            try:
                message = await asyncio.wait_for(stream.__anext__(), timeout=20)
            except (asyncio.TimeoutError, StopAsyncIteration):
                break
            content = getattr(message, "server_content", None)
            if content is None:
                continue
            if content.output_transcription and content.output_transcription.text:
                words.append(content.output_transcription.text)
            if getattr(content, "turn_complete", False):
                done_at = time.monotonic()
            if done_at and time.monotonic() - done_at > quiet_seconds:
                break
    return " ".join("".join(words).split())


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("image", type=Path)
    parser.add_argument("question", nargs="?", default="ในภาพนี้เห็นอะไร สีหน้าอย่างไร ถืออะไรอยู่")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--level", default="MEDIUM")
    args = parser.parse_args()
    answer = asyncio.run(look(args.image, args.question, args.model, args.level))
    print(args.image.name + " | " + args.model)
    print(answer or "(no words came back)")


if __name__ == "__main__":
    main()
