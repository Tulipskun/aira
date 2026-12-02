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
import pwd
import re
import sys
import shutil
import signal
import tarfile
import time
import zipfile
import uuid
from datetime import datetime
from pathlib import Path

from google.genai import types

from . import gemini, permissions
from .characters import CHAR_DIR, load_characters
from contextvars import ContextVar

from .config import ROOT, config
from .store import store, utc_now
from .token_budget import assistant_token_budget, estimate_tokens, usage_tpm_tokens

log = logging.getLogger("aira.assistant")
_ACTIVE_WORKSPACE: ContextVar[str | None] = ContextVar("aira_workspace", default=None)


def set_workspace(name: str | None) -> None:
    _ACTIVE_WORKSPACE.set(name or None)


_OUTBOX: ContextVar[list | None] = ContextVar("aira_outbox", default=None)


def set_outbox(box: list | None) -> None:
    """Where a file the bot wants to hand over is collected for this turn."""
    _OUTBOX.set(box)

# A tool call arrives a few seconds after the turn completes, so the socket is read
# until it goes quiet instead of closing when the first turn ends.
QUIET_SECONDS = 15
# How often a running turn looks for a message that arrived while it was working.
INPUT_CHECK_SECONDS = 3.0
SEARCH_QUIET_SECONDS = 20.0
SEARCH_TIMEOUT_SECONDS = 90.0
# Every send is bounded too: a wedged socket used to hold the turn (and the room's queue)
# for as long as the connection lived.
SEND_TIMEOUT_SECONDS = 20.0
MAX_TOOL_RESULT_CHARS = 3000
READ_LIMIT_CHARS = 8000
SEARCH_RESULT_LIMIT = 20
SEARCH_FILE_LIMIT = 300
# Secrets and runtime state are readable by the process, never by her.
BLOCKED_PARTS = {".aira", ".git", ".venv", "__pycache__", "node_modules"}
# A package the person sent is opened in .aira/work and its result packed in .aira/outbox, so
# the file tools may reach exactly those two places and nothing else under the private folder.
WORK_PARTS = {("work",), ("outbox",), ("inbox",)}
# A log the bot started a command into is the first thing it needs to read back.
READABLE_SUFFIXES = {".py", ".md", ".json", ".txt", ".toml", ".yml", ".yaml", ".sh", ".html",
                     ".log", ".csv", ".ini", ".cfg", ".out",
                     # what comes out of a package the person sent
                     ".xml", ".java", ".kt", ".smali", ".gradle", ".properties", ".js", ".ts",
                     ".css", ".sql", ".c", ".h", ".cpp", ".rs", ".go", ".swift", ".php", ".rb",
                     ".plist", ".strings", ".env"}

TOOL_INSTRUCTIONS = (
    "กติกาการทำงาน:\n"
    "1. อ่านคำขอให้จบ แล้วลงมือทำตามหน้าที่ของคุณ ไม่ใช่เล่าหรือทวนคำขอ\n"
    "2. ใช้ tool เมื่อจำเป็น: อ่านโค้ดด้วย read_file, เขียน/แก้ด้วย write_file, "
    "รันคำสั่งหรือเทสต์ด้วย bash, ค้นข้อมูลภายนอกด้วย web_search\n"
    "3. ตอบจากผลที่ได้จริง ไม่เดา ไม่แต่งเลขบรรทัด ไม่กุผลลัพธ์\n"
    "4. รายงานเป็นภาษาไทย กระชับ: ทำอะไรไป ผลเป็นอย่างไร ใส่โค้ดใน ``` เมื่อจำเป็น\n"
    "5. ถ้าทำไม่ได้หรือไม่พบข้อมูล ให้บอกตรง ๆ พร้อมสิ่งที่ลองแล้ว "
    "ถ้าคำสั่งถูกปฏิเสธหรือเครื่องมือไม่มี ให้หยุดแล้วรายงานสาเหตุ ไม่ต้องลองซ้ำหลายวิธี\n"
    "\n"
    "สภาพแวดล้อม:\n"
    "- container ผู้ใช้ธรรมดา ไม่มี sudo ไม่มี systemd\n"
    "- Python ของโปรเจกต์ .venv/bin/python, เทสต์ .venv/bin/python -m unittest discover -s tests\n"
    "- bash ถูกตัดที่ 20 วินาที และอ่านโฟลเดอร์ .aira ไม่ได้\n"
    "- ห้ามแตะ .aira หรือไฟล์ความลับใด ๆ"
)

DECLARATIONS = [
    types.FunctionDeclaration(
        name="read_file",
        description="อ่านไฟล์ในโปรเจกต์ เช่น เอกสารหรือโค้ด",
        parameters={"type": "object",
                    "properties": {"path": {"type": "string",
                                            "description": "พาธเทียบจากรากโปรเจกต์"}},
                    "required": ["path"]}),
    types.FunctionDeclaration(
        name="write_file",
        description="เขียนหรือแก้ไฟล์ในโปรเจกต์ (สร้างโฟลเดอร์ให้ถ้ายังไม่มี)",
        parameters={"type": "object",
                    "properties": {"path": {"type": "string",
                                            "description": "พาธเทียบจากรากโปรเจกต์"},
                                   "content": {"type": "string",
                                               "description": "เนื้อหาไฟล์ทั้งหมดที่จะเขียน"}},
                    "required": ["path", "content"]}),
    types.FunctionDeclaration(
        name="unpack",
        description=("แตกไฟล์ที่ผู้ใช้ส่งมา (zip, apk, jar, aab, docx/xlsx, tar, tar.gz, "
                     "tar.bz2, tar.xz) ลงโฟลเดอร์งานของตัวเอง (ไม่รันโค้ด)"),
        parameters={"type": "object",
                    "properties": {"path": {"type": "string", "description": "ไฟล์ที่จะแตก"},
                                   "name": {"type": "string",
                                            "description": "ชื่อโฟลเดอร์งาน (a-z 0-9 - _)"}},
                    "required": ["path", "name"]}),
    types.FunctionDeclaration(
        name="pack",
        description="ประกอบโฟลเดอร์งานกลับเป็นไฟล์เดียว เพื่อส่งคืนผู้ใช้",
        parameters={"type": "object",
                    "properties": {"path": {"type": "string", "description": "โฟลเดอร์งาน"},
                                   "name": {"type": "string",
                                            "description": "ชื่อไฟล์ผลลัพธ์ (.zip/.apk/.jar)"}},
                    "required": ["path", "name"]}),
    types.FunctionDeclaration(
        name="send_file",
        description="ส่งไฟล์ให้ผู้ใช้เป็นไฟล์แนบ (ใช้เมื่อแก้โค้ดหรือรีวิวเสร็จแล้ว)",
        parameters={"type": "object",
                    "properties": {"path": {"type": "string",
                                            "description": "พาธไฟล์ที่ต้องการส่ง"}},
                    "required": ["path"]}),
    types.FunctionDeclaration(
        name="bash",
        description="รันคำสั่งเชลล์ในโฟลเดอร์โปรเจกต์ เช่น ls, grep, git, รันเทสต์ (สูงสุด 60 วินาที)",
        parameters={"type": "object",
                    "properties": {"command": {"type": "string", "description": "คำสั่งที่ต้องการรัน"}},
                    "required": ["command"]}),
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
        name="task_create",
        description="สร้างงานที่ต้องทำต่อ (เก็บสถานะไว้ข้ามการรีสตาร์ท)",
        parameters={"type": "object",
                    "properties": {"title": {"type": "string", "description": "ชื่องาน"},
                                   "detail": {"type": "string", "description": "รายละเอียด"},
                                   "priority": {"type": "number",
                                                "description": "1 (ด่วน) ถึง 5 (ช้า)"},
                                   "deadline": {"type": "string",
                                                "description": "กำหนดส่ง ISO ถ้ามี"},
                                   "depends_on": {"type": "string",
                                                  "description": "task_id ที่ต้องเสร็จก่อน"},
                                   "workspace": {"type": "string",
                                                 "description": "workspace ที่งานนี้ใช้"}},
                    "required": ["title"]}),
    types.FunctionDeclaration(
        name="task_update",
        description="เปลี่ยนสถานะงาน: pending, planning, assigned, running, reviewing, "
                    "completed, blocked, failed, cancelled พร้อมหลักฐานได้",
        parameters={"type": "object",
                    "properties": {"task_id": {"type": "string"},
                                   "status": {"type": "string"},
                                   "evidence": {"type": "string",
                                                "description": "ผลรัน/ลิงก์/ข้อความยืนยัน"}},
                    "required": ["task_id", "status"]}),
    types.FunctionDeclaration(
        name="task_list",
        description="ดูงานที่ยังไม่จบทั้งหมดพร้อมสถานะ",
        parameters={"type": "object", "properties": {}}),
    types.FunctionDeclaration(
        name="project_remember",
        description="จดความรู้หรือความคืบหน้าของโปรเจกต์ไว้ใช้ในงานครั้งต่อไป",
        parameters={"type": "object",
                    "properties": {"note": {"type": "string", "description": "เรื่องที่ต้องจำ"}},
                    "required": ["note"]}),
    types.FunctionDeclaration(
        name="fetch_url",
        description="เปิดอ่านหน้าเว็บหนึ่งหน้าและคืนข้อความ (เอกสาร API, issue, บทความ)",
        parameters={"type": "object",
                    "properties": {"url": {"type": "string", "description": "URL แบบ https"}},
                    "required": ["url"]}),
    types.FunctionDeclaration(
        name="use_workspace",
        description="เลือกโฟลเดอร์ทำงาน (workspaces/<name>) ให้ tool ไฟล์และ shell ใช้ที่นั่น",
        parameters={"type": "object",
                    "properties": {"name": {"type": "string",
                                            "description": "ชื่อ workspace (a-z, 0-9, -, _) หรือ project เพื่อกลับมาที่โปรเจกต์"}},
                    "required": ["name"]}),
    types.FunctionDeclaration(
        name="relationship_update",
        description="บันทึกความรู้สึกหรือบทเรียนของคุณต่อตัวละครอื่น (ไม่ใช่ตัวเลข)",
        parameters={"type": "object",
                    "properties": {"target": {"type": "string", "description": "character id"},
                                   "text": {"type": "string", "description": "ความรู้สึกสั้น ๆ"}},
                    "required": ["target", "text"]}),
    types.FunctionDeclaration(
        name="check_page",
        description="เปิด URL แล้วบอกสถานะ HTTP กับข้อความที่พบ (ใช้ตรวจเว็บที่เพิ่งรัน)",
        parameters={"type": "object",
                    "properties": {"url": {"type": "string"},
                                   "expect": {"type": "string",
                                              "description": "ข้อความที่ต้องมีในหน้า (ไม่บังคับ)"}},
                    "required": ["url"]}),
    types.FunctionDeclaration(
        name="web_search",
        description="ค้นข้อมูลบนเว็บผ่าน Google Search",
        parameters={"type": "object",
                    "properties": {"query": {"type": "string", "description": "คำค้น"}},
                    "required": ["query"]}),
]

# Real commands do not finish in twenty seconds: a tunnel prints its address after fifteen,
# a test run takes longer, an install takes longer still. The cap is only there so a wedged
# command cannot hold the turn for ever.
BASH_TIMEOUT_SECONDS = 60
BASH_OUTPUT_CHARS = 4000
REDACTED = "[ตัดออก: ข้อมูลลับ]"
# A shell is not given the process environment: anything the bot holds would be one
# `echo $VAR` away otherwise.
BASH_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "TZ", "AIRA_BASH_USER")
# The shell must not be the bot's own account: a command that goes wrong should not be able to
# touch the secrets, the database or the system. Set the account name here; empty means the
# process's own account, which is only right on a machine where that account is unprivileged.
BASH_USER = os.environ.get("AIRA_BASH_USER", "").strip()
# Secrets live under .aira and in the environment, so the shell may not touch either.
BASH_DENIED = re.compile(r"\.aira\b|\.aira\.env\b|aira\.env\b|/proc/(?:self|\d+)/environ"
                         r"|\bprintenv\b|^\s*env\s*$",
                         re.I | re.M)
def _bash_refusal(command: str) -> str:
    """Why this command may not run, or "" when it may."""
    if BASH_DENIED.search(command):
        return "คำสั่งนี้แตะไฟล์หรือค่าที่เป็นความลับ (.aira) จึงไม่ได้รับอนุญาต"
    return ""


def active_root() -> Path:
    """The directory tools work in: the task's workspace, or the project itself."""
    name = _ACTIVE_WORKSPACE.get()
    return (config.workspace_root / name).resolve() if name else ROOT


def _safe_path(raw: str) -> Path | None:
    base = active_root()
    candidate = (base / str(raw or "").strip().lstrip("/")).resolve()
    if candidate != base and base not in candidate.parents:
        return None
    parts = candidate.relative_to(ROOT).parts
    if BLOCKED_PARTS & set(parts):
        if not (len(parts) > 2 and parts[0] == ".aira" and (parts[1],) in WORK_PARTS):
            return None
    return candidate


WRITE_LIMIT_CHARS = 200_000


DELIVER_LIMIT_BYTES = 8 * 1024 * 1024


def _send_file(path: str) -> dict:
    """Hand a file to the person: it is attached to the answer instead of being described."""
    target = _safe_path(path)
    if target is None or not target.is_file():
        return {"error": "ไม่พบไฟล์ที่จะส่ง (ต้องอยู่ในโปรเจกต์)"}
    if target.stat().st_size > DELIVER_LIMIT_BYTES:
        return {"error": "ไฟล์ใหญ่เกิน 8 MB"}
    box = _OUTBOX.get()
    if box is None:
        return {"error": "ส่งไฟล์ได้เฉพาะในเทิร์นที่กำลังตอบอยู่"}
    box.append(target)
    return {"sent": str(target.relative_to(ROOT)), "bytes": target.stat().st_size}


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


def _redact(text: str) -> str:
    """Never let a command print a token, a key or the owner id into the room."""
    secrets = [config.discord_token, config.owner_id, *config.gemini1_keys,
               *config.gemini2_keys, *config.embedding_keys]
    for value in secrets:
        if isinstance(value, str) and len(value) >= 8:
            text = text.replace(value, REDACTED)
    return text



# The sandbox is allowed, but the model never gets a shell: it can look inside a package, edit
# the files that came out of it, and put them back together. Nothing here executes anything.
UNPACK_LIMIT_FILES = 400
UNPACK_LIMIT_BYTES = 64 * 1024 * 1024


def _work_dir(name: str) -> Path:
    safe = re.sub(r"[^a-z0-9_-]+", "-", str(name or "").lower()).strip("-")[:40] or "work"
    target = ROOT / ".aira" / "work" / safe
    target.mkdir(parents=True, exist_ok=True)
    return target


UNPACK_KINDS = (".zip", ".apk", ".jar", ".aab", ".aar", ".whl", ".docx", ".xlsx", ".pptx",
                ".tar", ".gz", ".tgz", ".bz2", ".xz", ".tbz2", ".txz")
# A symlink inside an archive is a way out of the work folder, so it is never written.
SAFE_MEMBER = re.compile(r"^(?!/)(?!.*(?:^|/)\.\.(?:/|$))[^\x00]+$")


def _member_target(destination: Path, member: str) -> Path | None:
    """Where one archive member may be written, or None when it points outside."""
    name = str(member).replace("\\", "/").lstrip("/")
    if not SAFE_MEMBER.match(name):
        return None
    target = (destination / name).resolve()
    if target != destination and destination.resolve() not in target.parents:
        return None
    return target


def _unpack(path: str, name: str) -> dict:
    """Extract a zip, apk, jar or tarball the person sent into a work folder of its own."""
    source = _safe_path(path)
    if source is None or not source.is_file():
        return {"error": "ไม่พบไฟล์นี้ในโปรเจกต์"}
    suffix = source.suffix.lower()
    if suffix not in UNPACK_KINDS:
        return {"error": f"ยังแตกไฟล์ชนิด {suffix or '(ไม่มีนามสกุล)'} ไม่ได้ "
                         "(รับ zip, apk, jar, aab, docx/xlsx, tar, tar.gz, tar.bz2, tar.xz)"}
    destination = _work_dir(name or source.stem)
    extracted: list[str] = []
    total = 0
    try:
        if suffix in (".zip", ".apk", ".jar", ".aab", ".aar", ".whl", ".docx", ".xlsx", ".pptx"):
            with zipfile.ZipFile(source) as archive:
                members = archive.infolist()[:UNPACK_LIMIT_FILES + 1]
                if len(members) > UNPACK_LIMIT_FILES:
                    return {"error": f"ไฟล์มีสมาชิกเกิน {UNPACK_LIMIT_FILES} รายการ"}
                for item in members:
                    target = _member_target(destination, item.filename)
                    if target is None:
                        log.warning("Skipped archive member outside the work folder: %s",
                                    item.filename)
                        continue
                    total += item.file_size
                    if total > UNPACK_LIMIT_BYTES:
                        return {"error": "ขนาดที่แตกออกมาใหญ่เกิน 64 MB"}
                    if item.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(item) as handle, target.open("wb") as out:
                        shutil.copyfileobj(handle, out)
                    extracted.append(str(target.relative_to(ROOT)))
        else:
            with tarfile.open(source) as archive:
                members = archive.getmembers()[:UNPACK_LIMIT_FILES + 1]
                if len(members) > UNPACK_LIMIT_FILES:
                    return {"error": f"ไฟล์มีสมาชิกเกิน {UNPACK_LIMIT_FILES} รายการ"}
                for item in members:
                    if not (item.isfile() or item.isdir()):
                        log.warning("Skipped archive member that is not a file: %s", item.name)
                        continue
                    target = _member_target(destination, item.name)
                    if target is None:
                        log.warning("Skipped archive member outside the work folder: %s", item.name)
                        continue
                    total += item.size
                    if total > UNPACK_LIMIT_BYTES:
                        return {"error": "ขนาดที่แตกออกมาใหญ่เกิน 64 MB"}
                    if item.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    handle = archive.extractfile(item)
                    if handle is None:
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with handle, target.open("wb") as out:
                        shutil.copyfileobj(handle, out)
                    extracted.append(str(target.relative_to(ROOT)))
    except (zipfile.BadZipFile, tarfile.TarError):
        return {"error": "ไฟล์นี้ไม่ใช่ไฟล์บีบอัดที่อ่านได้"}
    log.info("Unpacked %s into %s (%s files)", source.name, destination.name, len(extracted))
    return {"dir": str(destination.relative_to(ROOT)), "files": extracted[:200],
            "count": len(extracted), "total_bytes": total}


def _pack(path: str, name: str) -> dict:
    """Put a work folder back together as one file, ready to be sent."""
    source = _safe_path(path)
    if source is None or not source.is_dir():
        return {"error": "ไม่พบโฟลเดอร์นี้ในโปรเจกต์"}
    label = re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or source.name))[:60] or "output.zip"
    if not label.lower().endswith((".zip", ".apk", ".jar")):
        label += ".zip"
    destination = ROOT / ".aira" / "outbox" / label
    destination.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
        for item in sorted(source.rglob("*")):
            if item.is_file():
                archive.write(item, item.relative_to(source))
                count += 1
    log.info("Packed %s files from %s into %s", count, source.name, destination.name)
    return {"file": str(destination.relative_to(ROOT)), "files": count,
            "bytes": destination.stat().st_size}


async def _bash(command: str) -> dict:
    line = str(command or "").strip()
    if not line:
        return {"error": "ไม่มีคำสั่ง"}
    refusal = _bash_refusal(line)
    if refusal:
        return {"error": refusal}
    env = {key: os.environ[key] for key in BASH_ENV_KEYS if key in os.environ}
    # The shell runs the project's own interpreter and tools first, so "pip install" and
    # "python" mean the same thing they mean to the bot instead of the system copies.
    interpreters = [str(Path(sys.executable).parent), "/usr/local/bin", "/usr/bin", "/bin"]
    env["PATH"] = os.pathsep.join(dict.fromkeys(
        [*(env.get("PATH", "").split(os.pathsep)), *interpreters]))
    env["VIRTUAL_ENV"] = str(Path(sys.executable).parent.parent)
    # HOME belongs to the account the shell runs as, so an install keeps its files there.
    account = None
    if BASH_USER:
        try:
            account = pwd.getpwnam(BASH_USER)
        except KeyError:
            return {"error": f"ไม่พบบัญชีผู้ใช้ {BASH_USER} สำหรับ shell"}
        env["HOME"] = account.pw_dir
        env["USER"] = account.pw_name
        env["LOGNAME"] = account.pw_name
    else:
        env["HOME"] = str(Path.home())
    env["TMPDIR"] = "/tmp"
    # Own session: a command that times out takes its own children with it and never the
    # bot's, while something started with setsid keeps running like a real service.
    process = await asyncio.create_subprocess_shell(
        line, cwd=str(active_root()), env=env, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, start_new_session=True,
        user=account.pw_name if account else None,
        group=account.pw_gid if account else None)
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout=BASH_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        await process.wait()
        return {"error": f"คำสั่งใช้เวลาเกิน {BASH_TIMEOUT_SECONDS} วินาที"}
    text = _redact(output.decode("utf-8", errors="replace"))
    result = {"exit_code": process.returncode,
              "output": text[-BASH_OUTPUT_CHARS:],
              "cwd": str(active_root().relative_to(ROOT)),
              "truncated": len(text) > BASH_OUTPUT_CHARS}
    if process.returncode < 0:
        # A negative code means a signal ended the command, which looks exactly like an
        # empty success otherwise: name it so the next attempt is a different one.
        name = signal.Signals(-process.returncode).name
        result["killed_by"] = name
        result["output"] = (f"คำสั่งจบด้วยสัญญาณ {name}\n" + result["output"]).strip()
    return result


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


def _tail(log_file: Path, limit: int = 1200) -> str:
    try:
        text = log_file.read_text("utf-8", errors="replace")
    except OSError:
        return ""
    return _redact(text[-limit:])


def _task_create(title: str, detail: str, session_key: str, character, priority: int = 3,
                 deadline: str | None = None, depends_on: str | None = None,
                 workspace: str | None = None) -> dict:
    arguments_priority = max(1, min(5, int(priority or 3)))
    arguments_deadline = str(deadline or "").strip() or None
    arguments_depends = str(depends_on or "").strip() or None
    arguments_workspace = str(workspace or "").strip() or None
    text = " ".join(str(title or "").split())[:200]
    if not text:
        return {"error": "ต้องมีชื่องาน"}
    task_id = uuid.uuid4().hex[:8]
    store.add_task(task_id, session_key, text,
                   " ".join(str(detail or "").split())[:2000], utc_now(),
                   priority=int(arguments_priority), deadline=arguments_deadline,
                   depends_on=arguments_depends, workspace=arguments_workspace)
    store.set_task_status(task_id, "running", owner=character.id)
    return {"task_id": task_id, "title": text, "status": "running"}


def _task_update(task_id: str, status: str, evidence: str, character) -> dict:
    value = str(status or "").strip()
    if value not in store.TASK_STATES:
        return {"error": f"สถานะไม่ถูกต้อง: {value}"}
    proof = " ".join(str(evidence or "").split())[:500]
    if value == "completed" and not proof:
        return {"error": "จะปิดงานต้องแนบหลักฐานผลรันจริง เช่น ผลเทสต์หรือคำสั่งที่รันแล้ว"}
    done = store.set_task_status(str(task_id).strip(), value, owner=character.id,
                                 evidence=proof or None)
    if not done:
        return {"error": "ไม่พบงานนี้"}
    return {"task_id": task_id, "status": value}


WORKSPACE_NAME = re.compile(r"^[a-z0-9_-]{1,32}$")
FETCH_LIMIT_CHARS = 6000


def _use_workspace(name: str) -> dict:
    """Point the file tools and the shell at one directory, or back at the project."""
    value = str(name or "").strip().lower()
    if value in {"", "project", "root"}:
        set_workspace(None)
        return {"workspace": "project", "path": str(ROOT)}
    if not WORKSPACE_NAME.fullmatch(value):
        return {"error": "ชื่อ workspace ต้องเป็น a-z, 0-9, - หรือ _ ไม่เกิน 32 ตัว"}
    target = (config.workspace_root / value)
    target.mkdir(parents=True, exist_ok=True)
    set_workspace(value)
    return {"workspace": value, "path": str(target)}


def _relationship_update(target: str, text: str, character) -> dict:
    value = " ".join(str(text or "").split())[:300]
    target_id = str(target or "").strip()
    if not value or not target_id:
        return {"error": "ต้องระบุ target และข้อความ"}
    if target_id == character.id:
        return {"error": "บันทึกความรู้สึกต่อตัวเองไม่ได้"}
    store.set_relationship(character.id, target_id, value)
    return {"saved": {target_id: value}}


async def _check_page(url: str, expect: str) -> dict:
    """Fetch a page and say whether it answers and shows what it should."""
    import aiohttp

    target = str(url or "").strip()
    if not re.match(r"^https?://", target):
        return {"error": "ต้องเป็น URL แบบ http หรือ https"}
    try:
        timeout = aiohttp.ClientTimeout(total=20, connect=8)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(target, allow_redirects=True) as response:
                body = await response.text(errors="replace")
                status = response.status
    except Exception as exc:
        return {"error": f"เปิดหน้าเว็บไม่ได้: {type(exc).__name__}"}
    needle = str(expect or "").strip()
    return {"url": target, "status": status, "ok": 200 <= status < 400,
            "found": (needle in body) if needle else None,
            "chars": len(body)}


def _project_remember(note: str) -> dict:
    text = " ".join(str(note or "").split())[:600]
    if not text:
        return {"error": "ไม่มีอะไรจะจด"}
    store.add_project_note(uuid.uuid4().hex[:10], ROOT.name, text, utc_now())
    return {"saved": text}


async def _fetch_url(url: str) -> dict:
    import re
    import aiohttp

    target = str(url or "").strip()
    if not re.match(r"^https://", target):
        return {"error": "รับเฉพาะ URL แบบ https"}
    try:
        timeout = aiohttp.ClientTimeout(total=20, connect=8)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(target, allow_redirects=True) as response:
                if response.status >= 400:
                    return {"error": f"ปลายทางตอบ HTTP {response.status}"}
                raw = await response.read()
    except Exception as exc:
        return {"error": f"เปิดหน้าเว็บไม่ได้: {type(exc).__name__}"}
    html = raw.decode("utf-8", "replace")
    html = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text).strip()
    return {"url": target, "content": text[:FETCH_LIMIT_CHARS],
            "truncated": len(text) > FETCH_LIMIT_CHARS}


def note_session(character) -> str:
    """Each assistant keeps its own notes; one's memory is not another's."""
    return f"assistant:{character.id}:notes"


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


IMAGE_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
              ".webp": "image/webp", ".gif": "image/gif"}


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


def declarations() -> list:
    """The tools this deployment offers: the shell is not among them in tools mode."""
    if config.answer_mode == "tools":
        return [item for item in DECLARATIONS if item.name != "bash"]
    return DECLARATIONS


async def run_tool(name: str, arguments: dict, session_key: str, character, channel=None,
                   on_tool=None) -> dict:
    refusal = permissions.allowed(name, arguments)
    if refusal:
        return {"error": refusal}
    if on_tool is not None:
        await on_tool(character, describe_tool_call(name, arguments))
    if name == "read_file":
        return _read_file(arguments.get("path", ""))
    if name == "write_file":
        return _write_file(arguments.get("path", ""), arguments.get("content", ""))
    if name == "unpack":
        return _unpack(arguments.get("path", ""), arguments.get("name", ""))
    if name == "pack":
        return _pack(arguments.get("path", ""), arguments.get("name", ""))
    if name == "send_file":
        return _send_file(arguments.get("path", ""))
    if name == "bash":
        if config.answer_mode == "tools":
            return {"error": "โหมดนี้ไม่ให้รันคำสั่ง ใช้ tool ที่มีเท่านั้น"}
        return await _bash(arguments.get("command", ""))
    if name == "use_workspace":
        return _use_workspace(arguments.get("name", ""))
    if name == "relationship_update":
        return _relationship_update(arguments.get("target", ""), arguments.get("text", ""),
                                    character)
    if name == "check_page":
        return await _check_page(arguments.get("url", ""), arguments.get("expect", ""))
    if name == "web_search":
        return await _web_search(arguments.get("query", ""))
    if name == "task_create":
        return _task_create(arguments.get("title", ""), arguments.get("detail", ""),
                            session_key, character, arguments.get("priority", 3),
                            arguments.get("deadline"), arguments.get("depends_on"),
                            arguments.get("workspace"))
    if name == "task_update":
        return _task_update(arguments.get("task_id", ""), arguments.get("status", ""),
                            arguments.get("evidence", ""), character)
    if name == "task_list":
        return {"tasks": [{"task_id": row["id"], "title": row["title"],
                           "status": row["status"], "owner": row.get("owner_character"),
                           "evidence": row.get("evidence")}
                          for row in store.open_tasks(session_key)]}
    if name == "project_remember":
        return _project_remember(arguments.get("note", ""))
    if name == "fetch_url":
        return await _fetch_url(arguments.get("url", ""))
    if name == "remember":
        return await _remember(arguments.get("note", ""), session_key, character)
    if name == "recall":
        return await _recall(arguments.get("query", ""), character)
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
        tools=[types.Tool(function_declarations=declarations())],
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
                  on_tool=None, next_input=None, system_instruction: str | None = None,
                  extra_parts: list[dict] | None = None) -> str:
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

    async def session_body_for(model: str) -> None:
        nonlocal calls
        async with client.aio.live.connect(
                model=model,
                config=_live_config(system_instruction or _persona(character))) as session:
            await asyncio.wait_for(
                session.send_client_content(
                    turns=types.Content(
                        role="user",
                        parts=[types.Part.from_text(text=question),
                               *gemini._live_parts(extra_parts or [])]),
                    turn_complete=True),
                timeout=SEND_TIMEOUT_SECONDS,
            )
            last_activity = time.monotonic()
            while True:
                try:
                    message = await asyncio.wait_for(
                        session.receive().__anext__(), timeout=INPUT_CHECK_SECONDS)
                except asyncio.TimeoutError:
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
                        _tool_responses(call, session_key, character, channel, on_tool))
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
                    await asyncio.wait_for(
                        session.send_tool_response(function_responses=work.result()),
                        timeout=SEND_TIMEOUT_SECONDS,
                    )
                    last_activity = time.monotonic()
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
        await session_body_for(config.assistant_model)
    except Exception:
        log.exception("Assistant session failed: character=%s", character.id)
    finally:
        await assistant_token_budget.settle(reservation, sum(spent) or estimate)
        store.record_usage(character.id, config.assistant_model, sum(spent) or estimate)
    reply = " ".join(" ".join(text).split())
    log.info("Assistant reply: question_chars=%s tool_calls=%s reply_chars=%s input_tokens=%s",
             len(question), calls, len(reply), sum(spent) or estimate)
    return reply
