from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from datetime import datetime, timezone

from .characters import (
    Character, character_session_key, find_mentioned_characters, load_characters,
    load_character_prompt, resolve_character_speakers,
)
from .config import config
from . import gemini
from .gemini import (
    decide_addressed, decide_speakers, decide_speaker,
    SPEAKER_THRESHOLD, thai_timestamp, current_time_block,
)
from .memory import (
    embed, ingest_memory_background, overlap_ratio, persist_episode_background,
    is_boilerplate, recall_episodes, search_memories_by_vector,
)
from .store import store, utc_now
from .token_budget import HISTORY_WINDOW_TOKENS, IMAGE_TOKENS, estimate_tokens

log = logging.getLogger("aira.pipeline")
_background: set[asyncio.Task] = set()


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


def _save_incoming_message(message: dict) -> int:
    user_id = str(message["user_id"])
    user_name = str(message.get("user") or user_id)
    text = str(message.get("text") or "(ไม่มีข้อความแนบมา)")
    return store.save_message(
        "user", text, str(message.get("timestamp") or utc_now()),
        str(message["session_key"]), user_id, user_name,
        message.get("file_name"), None,
        discord_message_id=message.get("discord_message_id"),
        reply_to_message_id=message.get("reply_to_message_id"),
        media_summary=message.get("media_summary"),
    )


async def process_message(message: dict, prepared_media=None, input_saved: bool = False) -> dict:
    """Compatibility entry point; Isla now follows the same pipeline as every character."""
    character = next((item for item in load_characters() if item.id == "isla"), None)
    if character is None:
        raise RuntimeError("The Isla character definition is required")
    return await process_character_reply(message, character, prepared_media, input_saved)


BROADCAST_TEXT = re.compile(
    r"ทุกคน|ทุกตัว|ทุกท่าน|ทั้งห้อง|ทั้งแก๊ง|ทั้งกลุ่ม|everyone|everybody|all of you", re.I)


def _role_hint(item: Character) -> str:
    """One line about what this one does, for the addressed decision."""
    return item.role or "ผู้ช่วย AI"


def _quote_index(rows: list[dict]) -> dict[str, dict]:
    return {str(row["discord_message_id"]): row for row in rows if row.get("discord_message_id")}


def _reply_note(row: dict, index: dict[str, dict], label_of) -> str:
    """Render the Discord reply arrow so the model can see who answers whom."""
    target = index.get(str(row.get("reply_to_message_id") or ""))
    if target is None:
        return ""
    quoted = " ".join(str(target.get("text") or "").split())
    return f' (ตอบกลับ {label_of(target)}: "{quoted[:80]}{"…" if len(quoted) > 80 else ""}")'


def _row_label(row: dict, names: dict[str, str]) -> str:
    if row.get("role") == "model":
        return names.get(str(row.get("character_id") or "")) or str(row.get("user_name") or "ตัวละคร")
    return str(row.get("user_name") or "ผู้ใช้")


ROW_OVERHEAD_TOKENS = 30  # speaker tag, Discord id and the "replying to" note


def message_cost(row: dict) -> int:
    """What one message costs the model: its words, its attachments, its picture."""
    text = " ".join(str(row.get("text") or "").split())
    speaker = row.get("character_id") or row.get("user_name") or ""
    cost = estimate_tokens(f"{speaker}: {text}") + ROW_OVERHEAD_TOKENS
    media = " ".join(str(row.get("media_summary") or "").split())
    if media:
        cost += estimate_tokens(media)
        # each attached picture is looked at, so it costs like a picture
        cost += IMAGE_TOKENS * max(1, media.count("รูป") + media.count("image"))
    if row.get("file_name"):
        cost += IMAGE_TOKENS
    return cost


def room_history(session_key: str, token_budget: int | None = HISTORY_WINDOW_TOKENS) -> list[dict]:
    """Every message in the room, in order. Nothing is left out.

    The room is read back to a token window, so a picture or an attachment in the
    room costs what it costs and a message is never cut in half. Passing ``None``
    reads everything, which is only useful for measuring.
    """
    rows = store.get_history(store.count_messages(session_key=session_key) + 1, session_key)
    if token_budget is None:
        return rows
    kept: list[dict] = []
    total = 0
    for row in reversed(rows):
        cost = message_cost(row)
        if kept and total + cost > token_budget:
            break
        kept.append(row)
        total += cost
    return list(reversed(kept))


def _transcript_with_replies(rows: list[dict], names: dict[str, str]) -> tuple[list[str], int, str]:
    """Mark which user messages stayed unanswered and report the trailing silence run."""
    def label_of(row: dict) -> str:
        return _row_label(row, names)

    index = _quote_index(rows)
    lines: list[str] = []
    last_speaker = ""
    answering = ""
    for index_row, row in enumerate(rows):
        reply_note = _reply_note(row, index, label_of)
        if row.get("role") == "model":
            speaker = label_of(row)
            last_speaker = str(row.get("character_id") or last_speaker)
            target = reply_note or (f" (ตอบ {answering})" if answering else "")
            lines.append(f"{speaker}{target}: {row.get('text') or ''}")
            continue
        answering = label_of(row)
        lines.append(f"{answering}{reply_note}: {row.get('text') or ''}")
        following = rows[index_row + 1] if index_row + 1 < len(rows) else None
        if following is None or following.get("role") == "user":
            lines.append("(ข้อความนี้ยังไม่มีใครตอบ)")
    trailing = 0
    for row in reversed(rows):
        if row.get("role") == "model":
            break
        trailing += 1
    return lines, trailing, last_speaker


def _conversation_focus(rows: list[dict], names: dict[str, str]) -> str:
    """Describe the last few exchanges so the decision can see who talks with whom."""
    exchanges: list[str] = []
    current_user = ""
    answered: list[str] = []
    for row in rows:
        if row.get("role") == "model":
            speaker = names.get(str(row.get("character_id") or "")) or "ตัวละคร"
            if speaker not in answered:
                answered.append(speaker)
            continue
        if current_user and answered:
            exchanges.append(f"{current_user} ↔ {', '.join(answered)}")
        current_user = str(row.get("user_name") or "ผู้ใช้")
        answered = []
    if current_user and answered:
        exchanges.append(f"{current_user} ↔ {', '.join(answered)}")
    elif current_user:
        exchanges.append(f"{current_user} (ยังไม่มีใครตอบ)")
    return "ลำดับการคุยล่าสุด: " + " | ".join(exchanges[-4:]) if exchanges else ""


async def open_thread(session_key: str) -> str:
    """What the room left hanging, decided by the model, not by punctuation.

    Which line still owes an answer is a judgement about meaning, so the decision
    model makes it: the recent lines are offered as options with ``none``, and the
    chosen line comes back. A character asking another character something is
    ordinary conversation and comes back as ``none``.
    """
    rows = store.get_history(12, session_key)
    if not rows:
        return ""
    marker = int(rows[-1]["id"])
    cached = _OPEN_THREAD_CACHE.get(session_key)
    if cached and cached[0] == marker:
        return cached[1]
    spoken = [(str(row.get("character_id") or row.get("user_name") or row.get("role")), 
               " ".join(str(row.get("text") or "").split())[:200])
              for row in rows[-6:] if str(row.get("text") or "").strip()]
    if not spoken:
        return ""
    transcript = "\n".join(f"{speaker}: {text}" for speaker, text in spoken)
    try:
        chosen = await gemini.decide_open_thread(transcript, dict(enumerate(spoken)))
    except Exception:
        log.exception("Open-thread decision failed; treating the room as settled")
        return ""
    text = ""
    if chosen.startswith("m") and chosen[1:].isdigit():
        index = int(chosen[1:]) - 1
        if 0 <= index < len(spoken):
            text = spoken[index][1]
    _OPEN_THREAD_CACHE[session_key] = (marker, text)
    return text


_OPEN_THREAD_CACHE: dict[str, tuple[int, str]] = {}


def sample_memory(character_session: str, avoid: str = "") -> str:
    """One of this character's own memories, at random, as material for a new topic.

    Chosen to be unlike what the room is already talking about: a memory that
    echoes the last lines just continues the old subject under a new label.
    """
    for table in ("semantic_memories", "episodic_memories"):
        rows = store.db.execute(
            f"SELECT text FROM {table} WHERE session_key=? ORDER BY RANDOM() LIMIT 12",
            (character_session,),
        ).fetchall()
        texts = [row["text"] for row in rows if row["text"] and not is_boilerplate(row["text"])]
        if texts:
            texts.sort(key=lambda text: overlap_ratio(text, avoid) if avoid else 0.0)
            return texts[0]
    return ""


def idle_candidate_order(session_key: str) -> list[Character]:
    """Who has been quiet the longest starts the conversation when the room wakes."""
    characters = [item for item in load_characters() if not item.assistant]
    last_seen: dict[str, int] = {}
    for index, row in enumerate(store.get_history(200, session_key)):
        if row.get("role") == "model" and row.get("character_id"):
            last_seen[str(row["character_id"])] = index
    return sorted(characters, key=lambda item: last_seen.get(item.id, -1))


async def select_characters(message: dict, prepared_media=None, superseded=None) -> list[Character]:
    """Decide which one of the assistants answers this message.

    Nobody is left unanswered: a line from a person that names no one still goes to
    the decision model, which has to pick somebody. Assistance requests are routed by
    the role each one carries, so code goes to the writer, interface work to the
    designer and reviews to the reviewer.
    """
    everyone = load_characters()
    names = {item.id: item.name for item in everyone}
    current = str(message.get("text") or "(ไม่มีข้อความ)")
    roster = "\n".join(f"- {item.id} ({item.name}): {item.role or 'ผู้ช่วย'}" for item in everyone)

    history = room_history(str(message["session_key"]))
    history_lines, unanswered, last_speaker = _transcript_with_replies(history, names)
    focus = _conversation_focus(history, names)
    media_summary = getattr(prepared_media, "summary", "") or message.get("media_summary", "")
    reply_target = _quote_index(history).get(str(message.get("reply_to_message_id") or ""))
    shared_input = "\n".join([
        f"ห้อง Discord นี้มีผู้ช่วย AI {len(everyone)} คน แต่ละคนมีหน้าที่ต่างกัน:",
        roster,
        "หลักการเลือกคนตอบ:",
        "- เลือกคนที่หน้าที่ตรงกับงานในข้อความมากที่สุด (เขียนโค้ด / UX-UI / รีวิวและความปลอดภัย)",
        "- ถ้าเป็นการเรียกชื่อหรือพูดกับคนใดคนหนึ่งโดยตรง ให้คนนั้นตอบ",
        "- ถ้าเป็นคำถามทั่วไปที่ใครก็ตอบได้ ให้คนที่ยังไม่ได้ตอบล่าสุดเป็นคนตอบ",
        "- ตอบได้ทีละคนเท่านั้น เลือกคนที่เหมาะที่สุดเพียงคนเดียว",
        "ประวัติห้อง (ล่าสุดอยู่ท้าย):",
        "\n".join(history_lines) or "(ยังไม่มีประวัติ)",
        focus,
        f"ไฟล์แนบ: {media_summary}" if media_summary else "",
        ("ข้อความล่าสุดเป็นการตอบกลับข้อความของ " + _row_label(reply_target, names)
         + " — คนนั้นคือคู่สนทนาที่ผู้ใช้กำลังคุยด้วย") if reply_target else "",
        f"จำนวนข้อความท้ายห้องที่ยังไม่มีใครตอบ: {unanswered}",
        "",
        f"ข้อความล่าสุดจากผู้ใช้: {current}",
    ]).strip()
    if message.get("is_bot"):
        log.info("Character selector decision: selected=[] source=bot")
        return []

    addressed = ""
    options = {item.id: f"{item.name} — {item.role or 'ผู้ช่วย AI'}" for item in everyone}
    if message.get("assistant_called"):
        shared_input += "\nข้อความนี้แท็กถึงบอทโดยตรง (เป็นเบาะแส ไม่ใช่คำตอบ)"
    try:
        addressed = await decide_addressed(shared_input, options)
    except Exception:
        log.exception("Addressed decision failed; falling back to the role choice")
        addressed = ""
    if addressed and addressed != "none":
        target = next((item for item in everyone if item.id == addressed), None)
        if target is not None:
            log.info("Character selector decision: selected=[%s] addressed=True", target.id)
            return [target]

    profiles = {
        item.id: f"{item.name} — {item.role or 'ผู้ช่วย AI'}"
        + (" (พูดล่าสุด)" if item.id == last_speaker else "")
        for item in everyone
    }
    try:
        picked = await decide_speaker(shared_input, profiles)
    except Exception:
        log.exception("Role choice failed; the first assistant answers")
        picked = ""
    if not picked or picked not in names:
        picked = everyone[0].id
    log.info("Character selector decision: selected=[%s] mode=role", picked)
    return resolve_character_speakers(everyone, [], [picked])


async def decide_next_speaker(speaker: Character, spoken: str, session_key: str) -> Character | None:
    """Ask the decision model whether the work should pass to another role."""
    everyone = load_characters()
    candidates = [item for item in everyone if item.id != speaker.id]
    if not candidates or not spoken.strip():
        return None
    names = {item.id: item.name for item in everyone}
    history = room_history(session_key)
    lines, _, _ = _transcript_with_replies(history, names)
    shared_input = "\n".join([
        "ทีมผู้ช่วย AI: " + ", ".join(f"{item.id} ({item.role or 'ผู้ช่วย'})" for item in candidates),
        f"บทสนทนาล่าสุด (ล่าสุดอยู่ท้าย):\n" + ("\n".join(lines) or "(ยังไม่มี)"),
        f"ข้อความล่าสุดของ {speaker.name} ({speaker.role or 'ผู้ช่วย'}): {spoken}",
        "หลักการ: ให้คนอื่นตอบต่อก็ต่อเมื่องานควรถูกส่งต่อให้หน้าที่ของเขา "
        "(เช่น เขียนโค้ดเสร็จแล้วควรมีคนรีวิว หรือมีคำถามเชิงหน้าจอที่ควรยกให้คนดูแล UX) "
        "ถ้างานจบแล้วหรือไม่มีอะไรต้องส่งต่อ ไม่ต้องมีใครตอบ",
    ])
    questions = {
        item.id: f"ควรให้ {item.name} ({item.role or 'ผู้ช่วย'}) ตอบต่อทันทีหรือไม่"
        for item in candidates
    }
    try:
        scores = await decide_speakers(shared_input, questions)
    except Exception:
        log.exception("Continuation decision failed; ending the exchange")
        return None
    best = max(candidates, key=lambda item: scores.get(item.id, 0.0))
    score = scores.get(best.id, 0.0)
    log.info("Continuation decision: from=%s scores=%s pick=%s score=%.2f",
             speaker.id, {item.id: round(scores.get(item.id, 0.0), 2) for item in candidates},
             best.id, score)
    return best if score >= SPEAKER_THRESHOLD else None


async def process_assistant_turn(message: dict, character: Character) -> dict:
    """One assistant answers, with its tools, and nobody starts a conversation alone.

    A turn that came from another assistant or from an idle opener returns no text:
    the team answers people, it does not talk to itself.
    """
    from .assistant import respond

    base_session = str(message["session_key"])
    empty = {"character": character, "text": "", "message_row_id": None,
             "character_turn": False, "next_speaker_id": ""}
    if message.get("character_turn") or message.get("ambient"):
        log.info("Assistant stays out of this turn: character=%s source=%s", character.id,
                 "character" if message.get("character_turn") else "idle opener")
        return empty
    rows = store.get_history(60, base_session)
    questions = [f"{row.get('user_name') or 'ผู้ใช้'}: {row.get('text') or ''}"
                 for row in rows if row.get("role") == "user"]
    incoming = str(message.get("text") or "").strip()
    if incoming:
        questions.append(f"{message.get('user') or 'ผู้ใช้'}: {incoming}")
    question = "\n".join([
        "บทสนทนาที่คนในห้องพิมพ์ไว้ ล่าสุดอยู่ท้าย:",
        "\n".join(questions[-30:]) or "(ยังไม่มีข้อความ)",
        "",
        f"ข้อความล่าสุดที่ต้องตอบตอนนี้: {incoming or '(ไม่มี)'}",
        "ถ้าต้องรู้ว่าตัวละครในห้องพูดอะไรไว้ ให้เรียก recent_messages ก่อนตอบ",
    ])
    try:
        reply = await respond(question, base_session, character, message.get("channel"))
    except Exception:
        log.exception("Assistant turn failed; she stays quiet: character=%s", character.id)
        return empty
    if not reply:
        return empty
    row_id = store.save_message(
        "model", reply, utc_now(), base_session, None, character.name, None, None,
        character.id, reply_to_message_id=str(message.get("discord_message_id") or "") or None,
    )
    return {**empty, "text": reply, "message_row_id": row_id}


async def process_character_reply(message: dict, character: Character, prepared_media=None,
                                  input_saved: bool = False, superseded=None) -> dict:
    """Every character is an assistant now, so every turn takes the tool-using path."""
    return await process_assistant_turn(message, character)


async def shutdown_pipeline(timeout: float = 10.0) -> None:
    if not _background:
        return
    tasks = list(_background)
    try:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout)
    except TimeoutError:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
