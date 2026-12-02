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
from .config import ROOT, config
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


def build_handoff_question(message: dict) -> str:
    """What a teammate is asked when the work is passed on to them."""
    answer = " ".join(str(message.get("text") or "").split())
    request = " ".join(str(message.get("request") or "").split())
    speaker = str(message.get("speaker") or "เพื่อนร่วมทีม")
    return "\n".join([
        f"คำขอเดิมจากผู้ใช้:\n{request or '(ไม่ระบุ)'}",
        "",
        f"{speaker} ตอบไว้ในห้องว่า:\n{answer}",
        "",
        f"ในฐานะ{message.get('role') or 'ผู้ช่วย'} จงทำงานส่วนที่เหลือของคุณต่อจากคำตอบนี้ "
        "หรือแสดงความเห็นถ้าคำตอบนั้นยังไม่ถูกต้อง แล้วตอบเป็นภาษาไทย กระชับ "
        "ถ้าคุณเห็นว่าไม่ต้องมีใครทำงานต่อ ให้บอกตรง ๆ ว่าจบงานแล้ว",
    ])


def _reply_target(message: dict, session_key: str) -> dict | None:
    """The line the request answers, when it answers one."""
    target_id = str(message.get("reply_to_message_id") or "")
    if not target_id:
        return None
    for row in store.get_history(50, session_key):
        if str(row.get("discord_message_id") or "") == target_id:
            return row
    return None


RECENT_LINES = 12
RECENT_LINE_CHARS = 200


def _recent_lines(session_key: str) -> list[str]:
    """The last few lines of the room, short enough to place a request in context.

    A short tail keeps a follow-up question answerable without a tool call, while the
    full transcript stays out: handed thirty lines, a model answers them instead of the
    request. Older lines can be read from the database when they matter.
    """
    rows = room_history(session_key)[-RECENT_LINES:]
    lines = []
    for row in rows:
        text = " ".join(str(row.get("text") or "").split())[:RECENT_LINE_CHARS]
        if not text:
            continue
        who = row.get("character_id") or row.get("user_name") or row.get("role")
        lines.append(f"{who}: {text}")
    return lines


def build_question(message: dict) -> str:
    """What the assistant is asked: the request itself, with the little it needs to place it.

    The room's transcript is deliberately not pasted in. An assistant that is handed the
    whole conversation answers the transcript instead of the request, so it reads the room
    from the database only when the request actually needs it.
    """
    text = str(message.get("text") or "").strip() or "(ไม่มีข้อความ)"
    speaker = str(message.get("user") or "ผู้ใช้")
    speakers = [item for item in message.get("speakers", []) if item.get("user")]
    lines = []
    if len(speakers) > 1:
        lines.append("มีคนพิมพ์พร้อมกัน " + ", ".join(item["user"] for item in speakers))
    reply_target = message.get("reply_target")
    if reply_target:
        quoted = " ".join(str(reply_target.get("text") or "").split())[:200]
        who = reply_target.get("character_id") or reply_target.get("user_name") or "ข้อความก่อนหน้า"
        lines.append(f'คำขอนี้ตอบกลับข้อความของ {who}: "{quoted}"')
    media = str(message.get("media_summary") or "").strip()
    if media:
        lines.append("ไฟล์แนบในคำขอ: " + media)
    relations = message.get("relationships") or []
    if relations:
        lines.append("ความรู้สึกของคุณต่อคนอื่นในทีม (ของคุณคนเดียว):")
        lines += [f"- {item['target_id']}: {item['text']}" for item in relations]
        lines.append("")
    structure = message.get("project_structure") or ""
    if structure:
        lines.append("โครงสร้างโปรเจกต์ตอนนี้:")
        lines.append(structure)
        lines.append("")
    tasks = message.get("open_tasks") or []
    if tasks:
        lines.append("งานที่ยังไม่จบในห้องนี้:")
        lines += [f"- [{item['id']}] {item['title']} — {item['status']}" for item in tasks]
        lines.append("")
    notes = message.get("project_notes") or []
    if notes:
        lines.append("สิ่งที่ทีมเรียนรู้เกี่ยวกับโปรเจกต์นี้:")
        lines += [f"- {item['text']}" for item in notes]
        lines.append("")
    tail = message.get("recent_lines") or []
    if tail:
        lines.append("บทสนทนาก่อนหน้า (ท้ายห้อง):")
        lines += tail
        lines.append("")
    lines += [
        f"คำขอจาก {speaker}:",
        text,
        "",
        "ทำตามคำขอนี้แล้วตอบผลลัพธ์เป็นภาษาไทย กระชับ ตรงคำถาม",
        "อ่านไฟล์หรือค้นโค้ดด้วย read_file/bash เมื่อคำขอเกี่ยวกับโค้ด",
        "ห้ามเล่าบทสนทนาหรือทวนคำขอโดยไม่ทำงาน",
    ]
    return "\n".join(lines)


def work_summary(session_key: str, limit: int = 5) -> str:
    """What the room still owes, written the way the decision models read it."""
    rows = store.open_tasks(session_key, limit=limit)
    if not rows:
        return ""
    return "\n".join(
        f"- [{row['status']}] {row['title']}"
        + (f" (ทำโดย {row['owner_character']})" if row.get("owner_character") else "")
        for row in rows)


async def decide_task_owner(task: dict, characters: list[Character]) -> Character | None:
    """Who moves this task next. The state decides the question, the model decides the who."""
    if not characters:
        return None
    roster = "\n".join(f"{item.id}: {item.name} ({item.role or 'ผู้ช่วย'})" for item in characters)
    shared_input = "\n".join([
        "ทีมผู้ช่วย AI:",
        roster,
        f"งาน: {task.get('title') or '(ไม่มีชื่อ)'}",
        f"สถานะ: {task.get('status')}",
        f"คนที่ทำ: {task.get('owner_character') or '(ยังไม่มี)'}",
        f"หลักฐานล่าสุด: {str(task.get('evidence') or '')[:300] or '(ไม่มี)'}",
        "หลักการ: งานที่ยังไม่ผ่านการตรวจและยังไม่มีผลเทสต์จริง ต้องให้คนที่ไม่ได้ทำเป็นคนทำต่อ "
        "ส่วนงานที่ยังทำไม่เสร็จให้คนที่ทำอยู่ทำต่อ",
    ])
    try:
        picked = await decide_speaker(shared_input, {
            item.id: f"{item.name} ({item.role or 'ผู้ช่วย'})" for item in characters})
    except Exception:
        log.exception("Task owner decision failed; the work waits for a person")
        return None
    return next((item for item in characters if item.id == picked), None)


async def decide_handoff(request: str, spoken: list[dict],
                         characters: list[Character], work: str = "") -> Character | None:
    """Whether the work should now pass to another assistant, and to whom.

    Nothing here maps a request to a role: the decision model reads what was asked and
    what has been said and reports who, if anyone, still has work to do. The room's
    chatter is deliberately left out; with it in view the model judged every answer
    finished and no one ever reviewed the work.
    """
    if not spoken:
        return None
    said = [item for item in spoken if item.get("text")]
    if not said:
        return None
    roster = ", ".join(f"{item.id} ({item.name} — {item.role or 'ผู้ช่วย'})" for item in characters)
    shared_input = "\n".join([
        f"ทีมผู้ช่วย AI: {roster}",
        ("เครื่องมือที่ใช้ในเทิร์นนี้: " + ", ".join(spoken[-1].get("tools") or []))
        if spoken[-1].get("tools") else "",
        f"คำขอของผู้ใช้: {' '.join(request.split())[:600] or '(ไม่ระบุ)'}",
        ("งานที่ค้างอยู่ในห้อง:\n" + work) if work else "",
        "ที่คุยกันในเทิร์นนี้ (ล่าสุดอยู่ท้าย):",
        "\n".join(f"{item['character'].name}: {' '.join(item['text'].split())[:600]}"
                   for item in said),
        "หลักการ: ให้คนต่อไปทำงานต่อเมื่อยังมีส่วนของคำขอที่หน้าที่ของเขายังไม่ได้ทำ "
        "หรือมีข้อผิดพลาดที่เขาควรจับได้ ถ้าคำขอถูกทำครบและไม่มีอะไรต้องตรวจแล้ว ให้ไม่มีใครตอบ",
    ])
    done = {item["character"].id for item in said}
    candidates = [item for item in characters if item.id not in done]
    if not candidates:
        return None
    questions = {
        item.id: (f"งานของ {item.name} ({item.role or 'ผู้ช่วย'}) ในคำขอนี้ยังไม่ถูกทำ "
                  "หรือยังไม่ได้ตรวจหรือไม่ ถ้ามีส่วนที่ค้างหรือมีข้อผิดพลาดที่เขาควรจับ ให้ตอบใช่ "
                  "ถ้าครบแล้วให้ตอบไม่")
        for item in candidates
    }
    # A plan or an opinion is not a work item: the model says whether this is the kind of
    # subject the others should speak on too, so a discussion can actually happen.
    questions["discuss"] = ("เรื่องนี้เป็นเรื่องที่ควรให้หลายคนช่วยกันออกความเห็นหรือวางแผนต่อ "
                            "มากกว่าจะจบในคนเดียวหรือไม่")
    try:
        scores = await decide_speakers(shared_input, questions)
    except Exception:
        log.exception("Handoff decision failed; the turn ends here")
        return None
    best = max(candidates, key=lambda item: scores.get(item.id, 0.0))
    if scores.get("discuss", 0.0) >= SPEAKER_THRESHOLD:
        log.info("Handoff continues as a discussion: best=%s", best.id)
        return best
    chosen = best if scores.get(best.id, 0.0) >= SPEAKER_THRESHOLD else None
    log.info("Handoff decision: scores=%s chosen=%s",
             {item.id: round(scores.get(item.id, 0.0), 2) for item in candidates},
             chosen.id if chosen else "none")
    return chosen


async def process_assistant_turn(message: dict, character: Character,
                                 on_tool=None, next_input=None) -> dict:
    """One assistant answers, with its tools, and nobody starts a conversation alone.

    A turn that came from another assistant or from an idle opener returns no text:
    the team answers people, it does not talk to itself.
    """
    from .assistant import respond, set_outbox

    base_session = str(message["session_key"])
    empty = {"character": character, "text": "", "message_row_id": None,
             "character_turn": False, "next_speaker_id": "", "mood": "",
             "color": None, "image": ""}
    allowed_turn = (message.get("handoff") or message.get("autonomy")
                    or message.get("opening"))
    if message.get("ambient") or (message.get("character_turn") and not allowed_turn):
        log.info("Assistant stays out of this turn: character=%s source=%s", character.id,
                 "handoff" if message.get("handoff") else "not a person")
        return empty
    question = (build_handoff_question(message) if message.get("handoff")
                else build_question({**message, "recent_lines": _recent_lines(base_session),
                                     "reply_target": _reply_target(message, base_session)}))
    tools_used: list[str] = []
    outbox: list = []
    set_outbox(outbox)

    async def note_tool(user, call: str) -> None:
        tools_used.append(call.split("(", 1)[0])
        if on_tool is not None:
            await on_tool(user, call)

    try:
        reply = await respond(question, base_session, character, message.get("channel"),
                              note_tool, next_input)
    except Exception:
        log.exception("Assistant turn failed; she stays quiet: character=%s", character.id)
        return empty
    finally:
        set_outbox(None)
    if not reply:
        return empty
    from_person = not (message.get("autonomy") or message.get("handoff")
                       or message.get("opening") or message.get("character_turn"))
    if tools_used and message.get("request") and from_person:
        _record_work(base_session, message["request"], character, tools_used)
    emotion = await gemini.describe_emotion(
        reply, character.id, exclude=tuple(store.recent_images(character.id)))
    if emotion.get("image"):
        store.remember_image(character.id, emotion["image"])
    row_id = store.save_message(
        "model", reply, utc_now(), base_session, None, character.name, None, None,
        character.id, reply_to_message_id=str(message.get("discord_message_id") or "") or None,
    )
    return {**empty, "text": reply, "message_row_id": row_id, "tools": tools_used,
            "mood": emotion.get("mood", ""), "color": emotion.get("color"),
            "image": emotion.get("image", ""),
            "files": [str(item.relative_to(ROOT)) for item in outbox]}


def _record_work(session_key: str, request: str, character: Character,
                 tools_used: list[str]) -> None:
    """A turn that touched real files or commands leaves work behind to be finished.

    Without this the room forgets the job the moment the answer is posted, and no teammate
    can review it or pick it up again: the task is the only thing that outlives a turn.
    """
    title = " ".join(request.split())[:200]
    for row in store.open_tasks(session_key, limit=20):
        if row["title"] == title:
            log.info("Work continues on task %s: owner=%s", row["id"], character.id)
            return
    task_id = uuid.uuid4().hex[:8]
    store.add_task(task_id, session_key, title, "", utc_now(), priority=3)
    store.set_task_status(task_id, "reviewing", owner=character.id,
                          evidence="ทำงานด้วยเครื่องมือ: "
                          + ", ".join(sorted(set(tools_used))))
    log.info("Work recorded as task %s for review: character=%s tools=%s", task_id,
             character.id, sorted(set(tools_used)))


async def process_character_reply(message: dict, character: Character, prepared_media=None,
                                  input_saved: bool = False, superseded=None,
                                  on_tool=None, next_input=None) -> dict:
    """Every character is an assistant now, so every turn takes the tool-using path."""
    return await process_assistant_turn(message, character, on_tool, next_input)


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
