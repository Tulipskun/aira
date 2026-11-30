"""Gemini-chan: the assistant in the room, not one of the cast.

She answers questions about the code, the docs and the conversation itself. She
runs on the tool-capable Live model, so she looks things up herself on one open
connection and answers from what she found. Her allowance is separate, so her
turns never take a turn away from the characters.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import time
import uuid
from datetime import datetime
from pathlib import Path

from google.genai import types

from . import gemini
from .characters import CHAR_DIR, load_characters
from .config import ROOT, config
from .store import store, utc_now
from .token_budget import assistant_token_budget, estimate_tokens, usage_tpm_tokens

log = logging.getLogger("aira.assistant")

# A tool call arrives a few seconds after the turn completes, so the socket is read
# until it goes quiet instead of closing when the first turn ends.
QUIET_SECONDS = 15.0
SEARCH_QUIET_SECONDS = 20.0
SEARCH_TIMEOUT_SECONDS = 90.0
SESSION_TIMEOUT_SECONDS = 150.0
# Every send is bounded too: a wedged socket used to hold the turn (and the room's queue)
# for as long as the connection lived.
SEND_TIMEOUT_SECONDS = 20.0
# A model that cannot see its own service log will try twenty ways of reading it. The
# cap ends the turn with what it has instead of burning the allowance on retries.
MAX_TOOL_CALLS = 10
MAX_TOOL_RESULT_CHARS = 3000
READ_LIMIT_CHARS = 8000
SEARCH_RESULT_LIMIT = 20
SEARCH_FILE_LIMIT = 300
# Secrets and runtime state are readable by the process, never by her.
BLOCKED_PARTS = {".aira", ".git", ".venv", "__pycache__", "node_modules"}
READABLE_SUFFIXES = {".py", ".md", ".json", ".txt", ".toml", ".yml", ".yaml", ".sh", ".html"}

TOOL_INSTRUCTIONS = (
    "กติกาการทำงาน:\n"
    "1. อ่านคำขอให้จบก่อน แล้วลงมือทำตามหน้าที่ของคุณ ไม่ใช่เล่าหรือทวนคำขอ\n"
    "2. เรียก tool เท่าที่จำเป็นกับคำขอนั้นจริง ๆ: อ่านไฟล์เมื่อต้องดูโค้ด ใช้ bash เมื่อต้องรันคำสั่ง "
    "และเรียก recent_messages เฉพาะเมื่อคำขออ้างถึงข้อความก่อนหน้าหรือบทสนทนาในห้อง\n"
    "3. เรียก tool แล้วตอบจากผลที่ได้ ไม่เดา ไม่แต่งเลขบรรทัด ไม่กุผลลัพธ์\n"
    "4. เขียนโค้ดด้วย write_file (หรือ bash) ได้เลย รากโปรเจกต์คือ cwd และเขียนได้จริง "
    "จากนั้นรันเทสต์หรือคำสั่งที่ตรวจได้ก่อนรายงาน\n"
    "5. รายงานเป็นภาษาไทย กระชับ: ทำอะไรไป ผลเป็นอย่างไร เหลืออะไร ใส่โค้ดใน ``` เมื่อจำเป็น "
    "ขึ้นต้นด้วยเนื้อหางานเลย ไม่ใช่วลีประจำตัวซ้ำ ๆ ทุกข้อความ\n"
    "6. ถ้าทำไม่ได้หรือไม่พบข้อมูล ให้บอกตรง ๆ พร้อมสิ่งที่ลองแล้ว\n"
    "\n"
    "สภาพแวดล้อมที่ทำงานอยู่จริง:\n"
    "- เป็น container ที่รันด้วยผู้ใช้ธรรมดา ไม่มี sudo และไม่มี systemd\n"
    "- Python ของโปรเจกต์คือ .venv/bin/python และรันเทสต์ด้วย .venv/bin/python -m unittest discover -s tests\n"
    "- ติดตั้งแพ็กเกจระดับระบบไม่ได้ แต่ดาวน์โหลดไฟล์มาไว้ในโปรเจกต์แล้วรันได้ "
    "(เช่น curl -sL -o tools/cloudflared <url ของไบนารี> แล้ว chmod +x)\n"
    "- คำสั่ง bash ถูกตัดที่ 20 วินาที และ bash อ่านโฟลเดอร์ .aira ไม่ได้:\n"
    "  log ของ service ดูด้วย read_service_log เท่านั้น อย่าพยายาม cat/find/tail มันด้วย bash\n"
    "- ถ้าต้องรันยาว (tunnel, http.server) ใช้ start_service แล้วอ่าน log ด้วย read_service_log\n"
    "- เสิร์ฟไฟล์ในโปรเจกต์: start_service(\"web\", \"python -m http.server 8000 --directory game\")\n"
    "  แล้ว tunnel: start_service(\"tunnel\", \"./cloudflared tunnel --url http://127.0.0.1:8000\")\n"
    "  แล้วเปิด log ด้วย read_service_log เพื่อเอา URL ที่ได้ และปิดด้วย stop_service\n"
    "- service ที่เปิดไว้จะถูกเปิดใหม่ให้เองเมื่อบอทเริ่มทำงาน (จำคำสั่งไว้)\n"
    "- งานที่ยังไม่เสร็จให้บันทึกด้วย task_add และปิดด้วย task_done เมื่องานจบ "
    "เพราะรายการนี้จะกลับมาให้เห็นในคำขอครั้งถัดไปแม้บอทรีสตาร์ท\n"
    "- ห้ามแตะ .aira หรือไฟล์ความลับใด ๆ"
)

DECLARATIONS = [
    types.FunctionDeclaration(
        name="recent_messages",
        description="อ่านข้อความล่าสุดของห้องแชทนี้ รวมข้อความของตัวละครในห้อง",
        parameters={"type": "object",
                    "properties": {"limit": {"type": "integer",
                                             "description": "จำนวนข้อความล่าสุด (1-50)"}},
                    "required": ["limit"]}),
    types.FunctionDeclaration(
        name="read_file",
        description="อ่านไฟล์ในโปรเจกต์ เช่น เอกสารหรือโค้ด",
        parameters={"type": "object",
                    "properties": {"path": {"type": "string",
                                            "description": "พาธเทียบจากรากโปรเจกต์"}},
                    "required": ["path"]}),
    types.FunctionDeclaration(
        name="write_file",
        description="เขียนหรือแก้ไฟล์ในโปรเจกต์ (สร้างโฟลเดอร์ให้ถ้ายังไม่มี) ใช้สร้างโค้ด/เอกสาร",
        parameters={"type": "object",
                    "properties": {"path": {"type": "string",
                                            "description": "พาธเทียบจากรากโปรเจกต์"},
                                   "content": {"type": "string",
                                               "description": "เนื้อหาไฟล์ทั้งหมดที่จะเขียน"}},
                    "required": ["path", "content"]}),
    types.FunctionDeclaration(
        name="search_text",
        description="ค้นข้อความในไฟล์โค้ดและเอกสารของโปรเจกต์",
        parameters={"type": "object",
                    "properties": {"text": {"type": "string", "description": "ข้อความที่ต้องการหา"}},
                    "required": ["text"]}),
    types.FunctionDeclaration(
        name="bash",
        description="รันคำสั่งเชลล์ในโฟลเดอร์โปรเจกต์ เช่น ls, grep, git log (สูงสุด 20 วินาที)",
        parameters={"type": "object",
                    "properties": {"command": {"type": "string", "description": "คำสั่งที่ต้องการรัน"}},
                    "required": ["command"]}),
    types.FunctionDeclaration(
        name="start_service",
        description="เปิดโปรแกรมทำงานเบื้องหลังแบบยาว (เช่น cloudflared tunnel, http.server) "
                    "ไม่ตายเมื่อคำสั่ง bash ครบ 20 วินาที",
        parameters={"type": "object",
                    "properties": {"name": {"type": "string",
                                            "description": "ชื่อสั้น ๆ ของ service (a-z, 0-9, _, -)"},
                                   "command": {"type": "string",
                                               "description": "คำสั่งที่จะรันในรากโปรเจกต์"}},
                    "required": ["name", "command"]}),
    types.FunctionDeclaration(
        name="read_service_log",
        description="อ่าน log ล่าสุดของ service ที่เปิดไว้ (ใช้หา URL ของ tunnel)",
        parameters={"type": "object",
                    "properties": {"name": {"type": "string", "description": "ชื่อ service"}},
                    "required": ["name"]}),
    types.FunctionDeclaration(
        name="stop_service",
        description="หยุด service ที่เปิดไว้",
        parameters={"type": "object",
                    "properties": {"name": {"type": "string", "description": "ชื่อ service"}},
                    "required": ["name"]}),
    types.FunctionDeclaration(
        name="web_search",
        description="ค้นข้อมูลบนเว็บผ่าน Google Search แล้วได้คำตอบพร้อมลิงก์อ้างอิง",
        parameters={"type": "object",
                    "properties": {"query": {"type": "string", "description": "คำค้น"}},
                    "required": ["query"]}),
    types.FunctionDeclaration(
        name="task_add",
        description="บันทึกงานที่ยังทำไม่เสร็จไว้ ให้ทำต่อได้แม้บอทรีสตาร์ท",
        parameters={"type": "object",
                    "properties": {"task": {"type": "string", "description": "งานที่ค้าง"}},
                    "required": ["task"]}),
    types.FunctionDeclaration(
        name="task_done",
        description="ปิดงานที่บันทึกไว้เมื่องานนั้นเสร็จแล้ว",
        parameters={"type": "object",
                    "properties": {"task_id": {"type": "string",
                                               "description": "id ของงานจาก task_add/task_list"}},
                    "required": ["task_id"]}),
    types.FunctionDeclaration(
        name="task_list",
        description="ดูงานที่ยังค้างอยู่ทั้งหมด",
        parameters={"type": "object", "properties": {}}),
    types.FunctionDeclaration(
        name="remember",
        description="จำข้อเท็จจริงหรือข้อสรุปไว้ใช้ครั้งต่อไป",
        parameters={"type": "object",
                    "properties": {"note": {"type": "string", "description": "สิ่งที่ต้องจำ"}},
                    "required": ["note"]}),
    types.FunctionDeclaration(
        name="recall",
        description="ค้นความทรงจำระยะยาวของตัวเองจากสิ่งที่เคยจำไว้",
        parameters={"type": "object",
                    "properties": {"query": {"type": "string", "description": "เรื่องที่อยากนึกออก"}},
                    "required": ["query"]}),
    types.FunctionDeclaration(
        name="read_image",
        description="เปิดดูรูปภาพในโปรเจกต์ด้วยตาของตัวเอง (ไฟล์ .jpg/.png/.webp)",
        parameters={"type": "object",
                    "properties": {"path": {"type": "string",
                                            "description": "พาธของรูปเทียบจากรากโปรเจกต์"}},
                    "required": ["path"]}),
]

def note_session(character) -> str:
    """Each assistant keeps its own notes; one's memory is not another's."""
    return f"assistant:{character.id}:notes"
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
BASH_TIMEOUT_SECONDS = 20
BASH_OUTPUT_CHARS = 4000
REDACTED = "[ตัดออก: ข้อมูลลับ]"
# A shell is not given the process environment: anything the bot holds would be one
# `echo $VAR` away otherwise.
BASH_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "TZ")
# Secrets live under .aira and in the environment, so the shell may not touch either.
BASH_DENIED = re.compile(r"\.aira\b|\.aira\.env\b|aira\.env\b|/proc/(?:self|\d+)/environ"
                         r"|\bprintenv\b|^\s*env\s*$",
                         re.I | re.M)
def _bash_refusal(command: str) -> str:
    """Why this command may not run, or "" when it may."""
    if BASH_DENIED.search(command):
        return "คำสั่งนี้แตะไฟล์หรือค่าที่เป็นความลับ (.aira) จึงไม่ได้รับอนุญาต"
    return ""


def _safe_path(raw: str) -> Path | None:
    candidate = (ROOT / str(raw or "").strip().lstrip("/")).resolve()
    if candidate != ROOT and ROOT not in candidate.parents:
        return None
    if BLOCKED_PARTS & set(candidate.relative_to(ROOT).parts):
        return None
    return candidate


async def _fill_from_discord(channel, session_key: str, count: int) -> int:
    """Read the channel itself for what storage does not have yet.

    Only the messages newer than the newest stored line are fetched, so a channel
    that has already been read costs nothing.
    """
    newest = store.newest_message_time(session_key)
    kwargs = {"limit": count, "oldest_first": False}
    if newest:
        try:
            kwargs["after"] = datetime.fromisoformat(newest.replace("Z", "+00:00"))
        except ValueError:
            pass
    try:
        fetched = [message async for message in channel.history(**kwargs)]
    except Exception as exc:
        log.warning("Could not read channel history: channel=%s error=%s",
                    getattr(channel, "id", None), type(exc).__name__)
        return 0
    added = 0
    # Discord answers newest first; storage wants the lines in the order they happened.
    for message in sorted(fetched, key=lambda item: item.created_at):
        text = (message.clean_content or "").strip()
        if not text or message.author.id == getattr(channel.guild.me, "id", None):
            continue
        if store.has_message(session_key, str(message.id)):
            continue
        store.save_message(
            "user", text, message.created_at.isoformat(), session_key,
            str(message.author.id), message.author.display_name, None, None, None,
            discord_message_id=str(message.id),
        )
        added += 1
    if added:
        log.info("Assistant read channel history: channel=%s added=%s", channel.id, added)
    return added


async def _recent_messages(limit: int, session_key: str, channel=None) -> dict:
    count = max(1, min(50, int(limit or 10)))
    if channel is not None:
        await _fill_from_discord(channel, session_key, count)
    names = {item.id: item.name for item in load_characters()}
    lines = []
    for row in store.get_history(count, session_key):
        speaker = (names.get(row.get("character_id")) or row.get("user_name") or "ใครสักคน"
                   if row.get("role") == "model" else row.get("user_name") or "ผู้ใช้")
        lines.append(f"{speaker}: {row.get('text') or ''}")
    return {"messages": lines}


def _read_file(path: str) -> dict:
    target = _safe_path(path)
    if target is None:
        return {"error": "อ่านไฟล์นี้ไม่ได้"}
    if not target.is_file() or target.suffix.lower() not in READABLE_SUFFIXES:
        return {"error": "ไม่พบไฟล์ที่อ่านได้ในพาธนี้"}
    text = target.read_text("utf-8", errors="replace")
    return {"path": str(target.relative_to(ROOT)),
            "content": text[:READ_LIMIT_CHARS],
            "truncated": len(text) > READ_LIMIT_CHARS}


WRITE_LIMIT_CHARS = 200_000


def _write_file(path: str, content: str) -> dict:
    """Write a file inside the project; the secrets directory is never writable."""
    target = _safe_path(path)
    if target is None:
        return {"error": "เขียนไฟล์นี้ไม่ได้"}
    text = str(content if content is not None else "")
    if len(text) > WRITE_LIMIT_CHARS:
        return {"error": f"เนื้อหายาวเกิน {WRITE_LIMIT_CHARS} ตัวอักษร"}
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, "utf-8")
    return {"path": str(target.relative_to(ROOT)), "bytes": len(text.encode("utf-8")),
            "lines": text.count("\n") + 1 if text else 0}


def _search_text(text: str) -> dict:
    needle = str(text or "").strip()
    if len(needle) < 2:
        return {"error": "ข้อความค้นหาสั้นเกินไป"}
    matches = []
    scanned = 0
    for path in sorted(ROOT.rglob("*")):
        if scanned >= SEARCH_FILE_LIMIT or len(matches) >= SEARCH_RESULT_LIMIT:
            break
        if not path.is_file() or path.suffix.lower() not in READABLE_SUFFIXES:
            continue
        relative = path.relative_to(ROOT)
        if BLOCKED_PARTS & set(relative.parts):
            continue
        scanned += 1
        try:
            lines = path.read_text("utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for number, line in enumerate(lines, start=1):
            if needle.casefold() in line.casefold():
                matches.append(f"{relative}:{number}: {line.strip()[:160]}")
                if len(matches) >= SEARCH_RESULT_LIMIT:
                    break
    return {"matches": matches or ["ไม่พบข้อความนี้"]}


def _redact(text: str) -> str:
    """Never let a command print a token, a key or the owner id into the room."""
    secrets = [config.discord_token, config.owner_id, *config.gemini1_keys,
               *config.gemini2_keys, *config.embedding_keys]
    for value in secrets:
        if isinstance(value, str) and len(value) >= 8:
            text = text.replace(value, REDACTED)
    return text


async def _bash(command: str) -> dict:
    line = str(command or "").strip()
    if not line:
        return {"error": "ไม่มีคำสั่ง"}
    refusal = _bash_refusal(line)
    if refusal:
        return {"error": refusal}
    env = {key: os.environ[key] for key in BASH_ENV_KEYS if key in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["HOME"] = "/tmp"
    env["TMPDIR"] = "/tmp"
    process = await asyncio.create_subprocess_shell(
        line, cwd=str(ROOT), env=env, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT)
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout=BASH_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return {"error": f"คำสั่งใช้เวลาเกิน {BASH_TIMEOUT_SECONDS} วินาที"}
    text = _redact(output.decode("utf-8", errors="replace"))
    return {"exit_code": process.returncode,
            "output": text[-BASH_OUTPUT_CHARS:],
            "truncated": len(text) > BASH_OUTPUT_CHARS}


SERVICE_NAME = re.compile(r"^[a-z0-9_-]{1,32}$")
SERVICE_DIR = ROOT / ".aira" / "services"
SERVICE_LOG_CHARS = 4000


def _service_paths(name: str) -> tuple[Path, Path] | None:
    if not SERVICE_NAME.fullmatch(str(name or "").strip()):
        return None
    base = SERVICE_DIR / name
    return base.with_suffix(".log"), base.with_suffix(".pid")


def _service_command_path(name: str) -> Path:
    return SERVICE_DIR / f"{name}.cmd"


def _service_pid(pid_file: Path) -> int | None:
    try:
        pid = int(pid_file.read_text("utf-8").strip())
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except OSError:
        return None
    return pid


async def _start_service(name: str, command: str) -> dict:
    """Start something that outlives the twenty-second shell, and keep its output."""
    paths = _service_paths(name)
    if paths is None:
        return {"error": "ชื่อ service ต้องเป็น a-z, 0-9, _ หรือ - ไม่เกิน 32 ตัว"}
    log_file, pid_file = paths
    line = str(command or "").strip()
    if not line:
        return {"error": "ไม่มีคำสั่ง"}
    refusal = _bash_refusal(line)
    if refusal:
        return {"error": refusal}
    running = _service_pid(pid_file)
    if running is not None:
        return {"error": f"service นี้ทำงานอยู่แล้ว pid={running}", "pid": running}
    SERVICE_DIR.mkdir(parents=True, exist_ok=True)
    env = {key: os.environ[key] for key in BASH_ENV_KEYS if key in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["HOME"] = "/tmp"
    env["TMPDIR"] = "/tmp"
    with log_file.open("ab") as sink:
        process = await asyncio.create_subprocess_shell(
            line, cwd=str(ROOT), env=env, stdout=sink, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True)
    pid_file.write_text(str(process.pid), "utf-8")
    _service_command_path(name).write_text(line + "\n", "utf-8")
    await asyncio.sleep(1.5)
    alive = _service_pid(pid_file) is not None
    return {"name": name, "pid": process.pid, "alive": alive,
            "log": str(log_file.relative_to(ROOT)),
            "tail": _tail(log_file)}


def _tail(log_file: Path, limit: int = 1200) -> str:
    try:
        text = log_file.read_text("utf-8", errors="replace")
    except OSError:
        return ""
    return _redact(text[-limit:])


def _read_service_log(name: str) -> dict:
    paths = _service_paths(name)
    if paths is None:
        return {"error": "ชื่อ service ไม่ถูกต้อง"}
    log_file, pid_file = paths
    if not log_file.is_file():
        return {"error": "ยังไม่มี log ของ service นี้"}
    text = log_file.read_text("utf-8", errors="replace")
    return {"name": name, "running": _service_pid(pid_file) is not None,
            "output": _redact(text[-SERVICE_LOG_CHARS:]),
            "truncated": len(text) > SERVICE_LOG_CHARS}


async def _stop_service(name: str) -> dict:
    paths = _service_paths(name)
    if paths is None:
        return {"error": "ชื่อ service ไม่ถูกต้อง"}
    log_file, pid_file = paths
    pid = _service_pid(pid_file)
    if pid is None:
        pid_file.unlink(missing_ok=True)
        return {"name": name, "stopped": False, "note": "ไม่ได้ทำงานอยู่"}
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    for _ in range(10):
        await asyncio.sleep(0.3)
        if _service_pid(pid_file) is None:
            break
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    pid_file.unlink(missing_ok=True)
    _service_command_path(name).unlink(missing_ok=True)
    return {"name": name, "stopped": True}


async def restart_recorded_services() -> list[str]:
    """Bring back what was running before the restart, in the order it was started."""
    if not SERVICE_DIR.is_dir():
        return []
    started: list[str] = []
    for command_file in sorted(SERVICE_DIR.glob("*.cmd")):
        name = command_file.stem
        if _service_pid(SERVICE_DIR / f"{name}.pid") is not None:
            continue
        try:
            command = command_file.read_text("utf-8").strip()
        except OSError:
            continue
        if not command:
            continue
        result = await _start_service(name, command)
        if result.get("alive"):
            started.append(name)
        else:
            log.warning("Could not restart service %s: %s", name, result.get("error"))
    if started:
        log.info("Restarted services after boot: %s", started)
    return started


async def _web_search(query: str) -> dict:
    """Search with the grounded native-audio model and keep everything it says.

    That model is a Live model, so the search runs on a socket, and it keeps talking
    after the first turn closes: the socket is read until it goes quiet instead of
    stopping at the first turn, which is what cut answers in half.
    """
    question = str(query or "").strip()
    if not question:
        return {"error": "ไม่มีคำค้น"}
    client = gemini.live_client("gemini1")
    reservation = await assistant_token_budget.reserve(
        estimate_tokens(question) + 2000, label="assistant_search")
    spent: list[int] = []
    answer: list[str] = []
    try:
        async with client.aio.live.connect(model=config.web_search_model, config=types.LiveConnectConfig(
                response_modalities=[types.Modality.AUDIO],
                output_audio_transcription=types.AudioTranscriptionConfig(),
                tools=[types.Tool(google_search=types.GoogleSearch())])) as session:
            await session.send_client_content(
                turns=types.Content(role="user", parts=[types.Part.from_text(
                    text=question + "\n\nตอบให้จบในคำตอบเดียว และบอกแหล่งที่มาถ้ามี")]),
                turn_complete=True)
            stream = session.receive()
            deadline = time.monotonic() + SEARCH_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                try:
                    message = await asyncio.wait_for(stream.__anext__(),
                                                     timeout=SEARCH_QUIET_SECONDS)
                except (asyncio.TimeoutError, StopAsyncIteration):
                    break
                usage = getattr(message, "usage_metadata", None)
                if usage is not None:
                    spent.append(usage_tpm_tokens(usage) or 0)
                content = getattr(message, "server_content", None)
                if content is None:
                    continue
                if content.output_transcription and content.output_transcription.text:
                    answer.append(content.output_transcription.text)
                if getattr(content, "turn_complete", False):
                    # The turn is over but the model may still be working: keep reading
                    # until the socket goes quiet.
                    continue
    except Exception as exc:
        await assistant_token_budget.settle(reservation, sum(spent) or estimate_tokens(question))
        log.warning("Web search failed: %s %s", type(exc).__name__, str(exc)[:120])
        return {"error": f"ค้นเว็บไม่สำเร็จ ({type(exc).__name__})"}
    await assistant_token_budget.settle(reservation, sum(spent) or estimate_tokens(question))
    text = " ".join("".join(answer).split())
    log.info("Web search: chars=%s model=%s", len(text), config.web_search_model)
    if not text:
        return {"error": "ค้นเว็บแล้วไม่ได้คำตอบ"}
    # The Live path carries no grounding metadata, so there are no links to hand back;
    # the model is asked to name its sources in the answer instead.
    return {"answer": text[:2000], "links": []}


def _task_add(task: str, session_key: str, character) -> dict:
    text = " ".join(str(task or "").split())[:400]
    if not text:
        return {"error": "ไม่มีงานจะบันทึก"}
    task_id = uuid.uuid4().hex[:8]
    store.add_task(task_id, session_key, character.id, text, utc_now())
    return {"task_id": task_id, "task": text}


def _task_done(task_id: str) -> dict:
    value = str(task_id or "").strip()
    if not value:
        return {"error": "ต้องระบุ task_id"}
    return {"task_id": value, "closed": store.complete_task(value, utc_now())}


def _task_list(session_key: str) -> dict:
    return {"tasks": [{"task_id": row["id"], "task": row["text"],
                       "character_id": row.get("character_id")}
                      for row in store.open_tasks(session_key)]}


async def _remember(note: str, session_key: str, character) -> dict:
    text = " ".join(str(note or "").split())[:500]
    if not text:
        return {"error": "ไม่มีอะไรจะจำ"}
    from .memory import embed
    vector = await embed(text, "document")
    note_id = uuid.uuid4().hex
    store.save_note(note_id, text, vector, utc_now(), note_session(character),
                    metadata=json.dumps({"from": session_key}, ensure_ascii=False))
    return {"remembered": text}


async def _recall(query: str, character) -> dict:
    from .memory import embed, search_memories_by_vector
    text = str(query or "").strip()
    if not text:
        return {"error": "ไม่มีคำค้น"}
    vector = await embed(text, "query")
    found = search_memories_by_vector(vector, note_session(character), 5, 0.4)
    return {"notes": [item["text"] for item in found] or ["ยังไม่มีความทรงจำเรื่องนี้"]}


IMAGE_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
              ".webp": "image/webp", ".gif": "image/gif"}


def _mime_of(path: Path) -> str:
    return IMAGE_MIME.get(path.suffix.lower(), "image/png")


def _image_path(raw: str) -> Path | None:
    target = _safe_path(raw)
    if target is None or not target.is_file() or target.suffix.lower() not in IMAGE_SUFFIXES:
        return None
    return target


def describe_tool_call(name: str, arguments: dict) -> str:
    """How a tool call reads in the room: `bash("ls -A")`."""
    if not arguments:
        return f"{name}()"
    key = next((item for item in ("command", "path", "text", "query", "note", "limit")
                if item in arguments), next(iter(arguments)))
    value = str(arguments.get(key) or "")
    if len(value) > 120:
        value = value[:119].rstrip() + "…"
    value = value.replace("\n", " ")
    return f'{name}("{value}")'


async def run_tool(name: str, arguments: dict, session_key: str, character, channel=None,
                   on_tool=None) -> dict:
    if on_tool is not None:
        await on_tool(character, describe_tool_call(name, arguments))
    if name == "recent_messages":
        return await _recent_messages(arguments.get("limit", 10), session_key, channel)
    if name == "read_file":
        return _read_file(arguments.get("path", ""))
    if name == "write_file":
        return _write_file(arguments.get("path", ""), arguments.get("content", ""))
    if name == "search_text":
        return _search_text(arguments.get("text", ""))
    if name == "bash":
        return await _bash(arguments.get("command", ""))
    if name == "start_service":
        return await _start_service(arguments.get("name", ""), arguments.get("command", ""))
    if name == "read_service_log":
        return _read_service_log(arguments.get("name", ""))
    if name == "stop_service":
        return await _stop_service(arguments.get("name", ""))
    if name == "web_search":
        return await _web_search(arguments.get("query", ""))
    if name == "task_add":
        return _task_add(arguments.get("task", ""), session_key, character)
    if name == "task_done":
        return _task_done(arguments.get("task_id", ""))
    if name == "task_list":
        return _task_list(session_key)
    if name == "remember":
        return await _remember(arguments.get("note", ""), session_key, character)
    if name == "recall":
        return await _recall(arguments.get("query", ""), character)
    if name == "read_image":
        target = _image_path(arguments.get("path", ""))
        if target is None:
            return {"error": "ไม่พบรูปภาพที่อ่านได้ในพาธนี้"}
        return {"path": str(target.relative_to(ROOT)), "opened": True}
    return {"error": f"ไม่รู้จัก tool {name}"}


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
        tools=[types.Tool(function_declarations=DECLARATIONS)],
    )


async def _tool_responses(call, session_key: str, character, channel=None,
                          on_tool=None) -> list[types.FunctionResponse]:
    responses = []
    for item in call.function_calls:
        arguments = dict(getattr(item, "args", None) or {})
        result = await run_tool(str(item.name), arguments, session_key, character, channel,
                                on_tool)
        log.info("Assistant tool call: tool=%s args=%s result_chars=%s",
                 item.name, arguments, len(str(result)))
        responses.append(types.FunctionResponse(id=item.id, name=str(item.name), response=result))
    return responses


async def respond(question: str, session_key: str, character, channel=None,
                  on_tool=None) -> str:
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
    calls = 0
    guard = SESSION_TIMEOUT_SECONDS + SEND_TIMEOUT_SECONDS * 3

    async def session_body() -> None:
        nonlocal calls
        async with client.aio.live.connect(model=config.assistant_model,
                                           config=_live_config(_persona(character))) as session:
            await asyncio.wait_for(
                session.send_client_content(
                    turns=types.Content(role="user", parts=[types.Part.from_text(text=question)]),
                    turn_complete=True),
                timeout=SEND_TIMEOUT_SECONDS,
            )
            deadline = time.monotonic() + SESSION_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                try:
                    message = await asyncio.wait_for(
                        session.receive().__anext__(), timeout=QUIET_SECONDS)
                except (asyncio.TimeoutError, StopAsyncIteration):
                    # Nothing more is coming on this connection: she is done.
                    break
                usage = getattr(message, "usage_metadata", None)
                if usage is not None:
                    spent.append(usage_tpm_tokens(usage) or 0)
                call = getattr(message, "tool_call", None)
                if call:
                    calls += 1
                    if calls > MAX_TOOL_CALLS:
                        log.warning("Tool calls reached the cap (%s); answering with what "
                                    "it has: character=%s", MAX_TOOL_CALLS, character.id)
                        break
                    # What she said before looking things up is not the answer.
                    text.clear()
                    await asyncio.wait_for(
                        session.send_tool_response(
                            function_responses=await _tool_responses(call, session_key, character,
                                                                     channel, on_tool)),
                        timeout=SEND_TIMEOUT_SECONDS,
                    )
                    continue
                content = getattr(message, "server_content", None)
                if content and content.output_transcription:
                    chunk = content.output_transcription.text or ""
                    if chunk.strip():
                        text.append(chunk)
                if getattr(message, "go_away", None):
                    log.warning("Assistant session received go_away; stopping")
                    break

    try:
        await asyncio.wait_for(session_body(), timeout=guard)
    except asyncio.TimeoutError:
        log.warning("Assistant session ran past %ss; answering with what it had: chars=%s",
                    guard, len(" ".join(text)))
    except Exception:
        log.exception("Assistant session failed: character=%s", character.id)
    finally:
        await assistant_token_budget.settle(reservation, sum(spent) or estimate)
    reply = " ".join(" ".join(text).split())
    log.info("Assistant reply: question_chars=%s tool_calls=%s reply_chars=%s input_tokens=%s",
             len(question), calls, len(reply), sum(spent) or estimate)
    return reply
