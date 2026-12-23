"""Lily's tool-capable Live session: the one voice in the room.

The same character answers with tools when a person asks for real work, on one open
connection, looking things up herself and answering from what she found. Her token
allowance is separate from the character turn budget, so a long tool session cannot
starve the room.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time

from google.genai import types

from . import gemini
from .gemini import shorten_live_close_timeout

from .config import config
from .store import store
from .token_budget import assistant_token_budget, estimate_tokens, usage_tpm_tokens

log = logging.getLogger("aira.assistant")

# A tool call arrives a few seconds after the turn completes, so the socket is read
# until it goes quiet instead of closing when the first turn ends.
QUIET_SECONDS = 15


# How often a running turn looks for a message that arrived while it was working.
INPUT_CHECK_SECONDS = 3.0
# Every send is bounded too: a wedged socket used to hold the turn (and the room's queue)
# for as long as the connection lived.
SEND_TIMEOUT_SECONDS = 20.0
# A tool round can end its socket without speaking; the results are carried into the next one.
MAX_TOOL_ROUNDS = 8
TOOL_INSTRUCTIONS = (
    "การทำงานเมื่อต้องใช้เครื่องมือ:\n"
    "ถ้าในห้องมีคนขอให้ทำของจริง เช่น เขียนโค้ด สร้างไฟล์ แก้บั๊ก ค้นข้อมูล หรืออ่านข้อความย้อนหลัง "
    "ให้ลงมือเรียกเครื่องมือทำให้เสร็จในเทิร์นนี้ก่อน แล้วจึงตอบจากผลที่ได้จริง "
    "การตอบเป็นบทสนทนาเฉย ๆ โดยไม่ได้ลงมือถือว่ายังทำไม่เสร็จ แม้คำขอนั้นจะมาพร้อมการเล่นบทก็ตาม\n"
    "- อ่านคำขอให้จบ แล้วลงมือทำเลย ไม่ต้องเล่าหรือทวนคำขอให้ฟังก่อน\n"
    "- สำรวจโปรเจกต์ด้วย list_files ก่อนเปิดไฟล์ ใช้ read_file อ่านเป็นช่วงเมื่อไฟล์ยาว "
    "และใช้ edit_file หรือ write_file เมื่อต้องแก้จริง\n"
    "- หลังแก้ไฟล์ให้อ่านกลับเพื่อตรวจผล ห้ามอ้างว่าทดสอบผ่านถ้ายังไม่ได้รันการทดสอบจริง\n"
    "- ค้นข้อมูลภายนอกด้วย web_search และ curl เมื่อจำเป็น\n"
    "- ตอบจากผลที่ได้จริง ไม่เดา ไม่แต่งเลขบรรทัด ไม่กุผลลัพธ์\n"
    "- หลังทำงานเสร็จ ให้ตอบในน้ำเสียงของลิลลี่ตามบุคลิกตามปกติ ไม่ต้องรายงานเป็นขั้นตอนแบบผู้ช่วย "
    "ไม่ต้องขึ้นต้นด้วย “ได้ทำการ...” หรือสรุปเป็นหัวข้อถ้าไม่จำเป็น แต่บอกให้ครบว่าทำอะไรและผลเป็นอย่างไร "
    "ใส่โค้ดใน ``` เมื่อจำเป็น\n"
    "- ถ้าคนในห้องขอไฟล์หรือผลงาน ให้สร้างเสร็จแล้วแนบด้วย send_file ในเทิร์นนั้น "
    "การบอกว่าทำเสร็จโดยไม่แนบไฟล์คือการไม่ส่งงาน\n"
    "- ถ้าเครื่องมือคืนผลว่างหรือพลาดชั่วคราว เช่น web_search ไม่ได้คำตอบ หรือ curl ต่อไม่ติด "
    "ให้ลองใหม่ในเทิร์นนี้ทันทีด้วยวิธีที่ต่างจากเดิม เช่น เปลี่ยนคำค้นหรือมุมมอง "
    "ก่อนจะสรุปว่าไม่มีข้อมูล ห้ามรายงานผลว่างจากการลองครั้งเดียว\n"
    "- ถ้าคำสั่งถูกปฏิเสธ เครื่องมือไม่มี หรือลองซ้ำจนพอแล้วยังไม่พบ "
    "ให้หยุดแล้วบอกสาเหตุพร้อมสิ่งที่ลองไปแล้วอย่างตรงไปตรงมา ไม่ต้องวนหลายวิธีไปเรื่อย ๆ\n"
    "- ถ้ามีคนขอให้อ่านข้อความย้อนหลังหรือถามถึงเรื่องที่คุยกันก่อนหน้าที่ไม่อยู่ในประวัติที่ให้มา "
    "ต้องเรียก read_history ก่อนตอบเสมอ (limit สูงสุด 50, before เป็นเวลา ISO, search เป็นคำค้น) "
    "แล้วตอบจากข้อความที่พบจริง ห้ามตอบว่าจำไม่ได้เฉย ๆ\n"
    "- ถ้ามีคนถามถึงรูปหรือไฟล์แนบของข้อความเก่า ให้ดู [id:...] ของข้อความนั้นในประวัติ "
    "หรือในผลของ read_history แล้วเรียก read_attachment ด้วย Discord Message ID นั้น "
    "เพื่อดึงไฟล์จริงจาก Discord มาดู ห้ามเดาเนื้อหารูปจากชื่อไฟล์\n"
    "\n"
    "ขอบเขตของเครื่องมือ:\n"
    "- เครื่องมือไฟล์ (read_file, write_file, edit_file, unpack, pack, send_file) ทำงานใน workspace เดียวเท่านั้น\n"
    "- ออกนอก workspace ไม่ได้ ไม่มี shell ไม่มี bash\n"
    "- เข้าถึงอินเทอร์เน็ตได้ผ่าน web_search และ curl เท่านั้น"
)

from .assistant_tools import (
    FETCH_LIMIT_CHARS,
    IMAGE_MIME,
    SAFE_MEMBER,
    UNPACK_KINDS,
    UNPACK_LIMIT_BYTES,
    UNPACK_LIMIT_FILES,
    WORKSPACE_NAME,
    CURL_OUTPUT_CHARS,
    CURL_TIMEOUT_SECONDS,
    SEARCH_QUIET_SECONDS,
    SEARCH_TIMEOUT_SECONDS,
    DECLARATIONS,
    IGNORED_WORKSPACE_DIRS,
    LIST_LIMIT_FILES,
    MAX_TOOL_RESULT_CHARS,
    READABLE_SUFFIXES,
    READ_LIMIT_CHARS,
    READ_LIMIT_LINES,
    SEARCH_FILE_LIMIT,
    SEARCH_RESULT_LIMIT,
    VISIBLE_HIDDEN_DIRS,
    WRITE_LIMIT_CHARS,
    _curl,
    _edit_file,
    _list_files,
    _member_target,
    _pack,
    _read_file,
    _redact,
    _safe_path,
    _tail,
    _unpack,
    _web_search,
    _work_dir,
    _write_file,
    active_root,
    declarations,
    describe_tool_call,
    note_session,
    run_tool,
)



def _persona(character) -> str:
    path = character.prompt_file
    try:
        return path.read_text("utf-8").strip()
    except OSError as exc:
        raise RuntimeError(f"Cannot read the assistant prompt at {path}: {exc}") from exc


def _live_config(persona: str) -> types.LiveConnectConfig:
    return types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        output_audio_transcription=types.AudioTranscriptionConfig(),
        input_audio_transcription=types.AudioTranscriptionConfig(),
        system_instruction="\n\n".join([persona, TOOL_INSTRUCTIONS]),
        tools=[types.Tool(function_declarations=declarations())],
    )


async def _tool_responses(call, session_key: str, character, channel=None,
                          on_tool=None, on_file=None,
                          images: list[dict] | None = None) -> list[types.FunctionResponse]:
    responses = []
    for item in call.function_calls:
        arguments = dict(getattr(item, "args", None) or {})
        result = await run_tool(str(item.name), arguments, session_key, character, channel,
                                on_tool, on_file)
        extra_parts = None
        if isinstance(result, dict):
            extra_parts = result.pop("_parts", None)
        log.info("Assistant tool call: tool=%s args=%s result_chars=%s",
                 item.name, arguments, len(str(result)))
        if extra_parts and images is not None:
            images.extend(extra_parts)
        responses.append(types.FunctionResponse(id=item.id, name=str(item.name), response=result))
    return responses


def _followup_prompt(question: str, tool_results: list[str]) -> str:
    """Carry a finished tool run into the next Live turn: the answer is built from it."""
    body = "\n".join(tool_results[-12:])
    if len(body) > 12000:
        body = body[-12000:]
    return "\n".join([
        f"ผู้ใช้ถามว่า:\n{question}",
        "",
        "ผลลัพธ์จากเครื่องมือที่เรียกไปแล้ว:",
        body,
        "",
        "ตอบเป็น JSON ก้อนเดียวตามรูปแบบเดิมเสมอ (reply, mood, color, summary, memory, "
        "relationship, reply_to) โดย reply คือคำตอบสุดท้ายที่อ่านได้จากผลลัพธ์ข้างบน "
        "ถ้ามีข้อมูลพอแล้วให้ตอบทันที ถ้ายังจำเป็นต้องเรียกเครื่องมือเพิ่มจึงค่อยเรียก",
    ])


async def respond(question: str, session_key: str, character, channel=None,
                  on_tool=None, next_input=None, system_instruction: str | None = None,
                  extra_parts: list[dict] | None = None,
                  files: list[str] | None = None) -> str:
    """One open Live session: she reads what she needs, then answers.

    The whole turn is on a clock. A socket that stops answering used to hold the room's
    queue for as long as the connection lived, so connecting, sending and the final wait
    are all bounded and a slow turn answers with whatever it managed to say.
    """
    client = gemini.live_client("gemini1")
    estimate = estimate_tokens(question) + 2000
    reservation = await assistant_token_budget.reserve(estimate, label="assistant_live")
    spent: list[int] = []
    text: list[str] = []
    tool_results: list[str] = []
    tool_parts: list[dict] = []
    calls = 0

    async def session_body_for(model: str, prompt_text: str,
                               round_parts: list[dict] | None) -> None:
        nonlocal calls
        async with client.aio.live.connect(
                model=model,
                config=_live_config(system_instruction or _persona(character))) as session:
            shorten_live_close_timeout(session)
            await asyncio.wait_for(
                session.send_client_content(
                    turns=types.Content(
                        role="user",
                        parts=[types.Part.from_text(text=prompt_text),
                               *gemini._live_parts(round_parts or [])]),
                    turn_complete=True),
                timeout=SEND_TIMEOUT_SECONDS,
            )
            last_activity = time.monotonic()
            stream = session.receive()
            pending: asyncio.Task | None = None
            try:
                while True:
                    if pending is None:
                        # One read stays in flight while the turn watches the room: timing a
                        # slow answer out with a timeout would cancel the socket read and
                        # lose the very transcript the turn is waiting for.
                        pending = asyncio.create_task(stream.__anext__())
                    done, _ = await asyncio.wait({pending}, timeout=INPUT_CHECK_SECONDS)
                    if not done:
                        # Somebody may have spoken while this turn was working: what they said
                        # belongs in the turn that is running, not in the next one.
                        fresh = next_input() if next_input is not None else ""
                        if fresh:
                            log.info("New message joins the running turn: character=%s chars=%s",
                                     character.id, len(fresh))
                            text.clear()
                            await asyncio.wait_for(
                                session.send_client_content(
                                    turns=types.Content(
                                        role="user", parts=[types.Part.from_text(text=fresh)]),
                                    turn_complete=True),
                                timeout=SEND_TIMEOUT_SECONDS)
                            last_activity = time.monotonic()
                            continue
                        if time.monotonic() - last_activity >= QUIET_SECONDS:
                            break
                        continue
                    task, pending = pending, None
                    try:
                        message = task.result()
                    except StopAsyncIteration:
                        break
                    last_activity = time.monotonic()
                    usage = getattr(message, "usage_metadata", None)
                    if usage is not None:
                        spent.append(usage_tpm_tokens(usage) or 0)
                    call = getattr(message, "tool_call", None)
                    if call:
                        calls += 1
                        text.clear()
                        # A tool may run for a minute. The turn must still notice what people say
                        # while it runs, otherwise the queue waits for the slowest command.
                        work = asyncio.create_task(
                            _tool_responses(call, session_key, character, channel, on_tool,
                                            files.append if files is not None else None,
                                            images=tool_parts))
                        while not work.done():
                            await asyncio.wait({work}, timeout=INPUT_CHECK_SECONDS)
                            fresh = next_input() if next_input is not None else ""
                            if fresh:
                                log.info("New message joins the running turn: character=%s chars=%s",
                                         character.id, len(fresh))
                                await asyncio.wait_for(
                                    session.send_client_content(
                                        turns=types.Content(
                                            role="user", parts=[types.Part.from_text(text=fresh)]),
                                        turn_complete=True),
                                    timeout=SEND_TIMEOUT_SECONDS)
                        responses = work.result()
                        for item in responses:
                            tool_results.append(
                                f"- {item.name}: "
                                f"{json.dumps(item.response, ensure_ascii=False)[:MAX_TOOL_RESULT_CHARS]}")
                        await asyncio.wait_for(
                            session.send_tool_response(function_responses=responses),
                            timeout=SEND_TIMEOUT_SECONDS,
                        )
                        last_activity = time.monotonic()
                        continue
                    content = getattr(message, "server_content", None)
                    if content and content.output_transcription:
                        chunk = content.output_transcription.text or ""
                        if chunk.strip():
                            text.append(chunk)
                    if content and text and (
                        getattr(content, "generation_complete", False)
                        or getattr(content, "turn_complete", False)
                    ):
                        break
                    if getattr(message, "go_away", None):
                        log.warning("Assistant session received go_away; stopping")
                        break
            finally:
                if pending is not None:
                    pending.cancel()
                    with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
                        await pending

    try:
        prompt_text = question
        for round_index in range(MAX_TOOL_ROUNDS):
            text.clear()
            before_calls = calls
            try:
                await session_body_for(config.assistant_model, prompt_text,
                                       extra_parts if round_index == 0 else (tool_parts or None))
            except Exception:
                log.exception("Assistant session failed: character=%s", character.id)
                if calls == before_calls:
                    break
            if text or calls == before_calls:
                break
            # The tool ran, the socket closed before she spoke: the next round answers
            # from the results instead of dropping the turn.
            prompt_text = _followup_prompt(question, tool_results)
    finally:
        await assistant_token_budget.settle(reservation, sum(spent) or estimate)
        store.record_usage(character.id, config.assistant_model, sum(spent) or estimate)
    reply = " ".join(" ".join(text).split())
    log.info("Assistant reply: question_chars=%s tool_calls=%s reply_chars=%s input_tokens=%s",
             len(question), calls, len(reply), sum(spent) or estimate)
    return reply
