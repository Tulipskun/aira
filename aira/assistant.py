"""Gemini-chan: the assistant in the room, not one of the cast.

She answers questions about the code, the docs and the conversation itself. She
runs on the tool-capable Live model, so she looks things up herself on one open
connection and answers from what she found. Her allowance is separate, so her
turns never take a turn away from the characters.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import tarfile
import time
import zipfile
from pathlib import Path

from google.genai import types

from . import gemini, permissions

from .config import ROOT, config
from .store import store
from .token_budget import assistant_token_budget, estimate_tokens, usage_tpm_tokens

log = logging.getLogger("aira.assistant")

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
READ_LIMIT_LINES = 300
LIST_LIMIT_FILES = 200
IGNORED_WORKSPACE_DIRS = {".git", ".aira", ".venv", "venv", "node_modules", "__pycache__",
                          ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build"}
VISIBLE_HIDDEN_DIRS = {".github"}
SEARCH_RESULT_LIMIT = 20
SEARCH_FILE_LIMIT = 300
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
    "2. สำรวจโปรเจกต์ด้วย list_files ก่อนอ่านไฟล์ ใช้ read_file อ่านเป็นช่วงเมื่อไฟล์ยาว "
    "และใช้ edit_file หรือ write_file เมื่อต้องแก้จริง\n"
    "3. หลังแก้ไฟล์ให้อ่านกลับเพื่อตรวจผล ห้ามอ้างว่าทดสอบผ่านถ้ายังไม่ได้รันการทดสอบจริง\n"
    "4. ค้นข้อมูลภายนอกด้วย web_search และ curl เมื่อจำเป็น\n"
    "5. ตอบจากผลที่ได้จริง ไม่เดา ไม่แต่งเลขบรรทัด ไม่กุผลลัพธ์\n"
    "6. รายงานเป็นภาษาไทย กระชับ: ทำอะไรไป ผลเป็นอย่างไร ใส่โค้ดใน ``` เมื่อจำเป็น\n"
    "7. จัดการงานค้างด้วย update_task เฉพาะเมื่อมีหลักฐานจริง และห้ามปิดงานว่า completed หากยังไม่ได้ตรวจ\n"
    "8. ถ้าทำไม่ได้หรือไม่พบข้อมูล ให้บอกตรง ๆ พร้อมสิ่งที่ลองแล้ว "
    "ถ้าคำสั่งถูกปฏิเสธหรือเครื่องมือไม่มี ให้หยุดแล้วรายงานสาเหตุ ไม่ต้องลองซ้ำหลายวิธี\n"
    "\n"
    "สภาพแวดล้อม:\n"
    "- ทุก tool ไฟล์ (read_file, write_file, edit_file, unpack, pack) ทำงานใน workspace เดียวเท่านั้น\n"
    "- ออกนอก workspace ไม่ได้ ไม่มี shell ไม่มี bash\n"
    "- เข้าถึงอินเทอร์เน็ตได้ผ่าน web_search และ curl เท่านั้น"
)

DECLARATIONS = [
    types.FunctionDeclaration(
        name="read_file",
        description="อ่านไฟล์ข้อความใน workspace",
        parameters={"type": "object",
                    "properties": {"path": {"type": "string",
                                            "description": "พาธเทียบจากราก workspace"},
                                   "start_line": {"type": "integer", "minimum": 1},
                                   "end_line": {"type": "integer", "minimum": 1}},
                    "required": ["path"]}),
    types.FunctionDeclaration(
        name="list_files",
        description="สำรวจรายชื่อไฟล์ใน workspace โดยไม่เปิดไฟล์",
        parameters={"type": "object",
                    "properties": {"path": {"type": "string", "description": "โฟลเดอร์เทียบจาก workspace (เว้นว่างเพื่อเริ่มจากราก)"},
                                   "recursive": {"type": "boolean"},
                                   "limit": {"type": "integer", "minimum": 1, "maximum": 200}},
                    "required": []}),
    types.FunctionDeclaration(
        name="write_file",
        description="เขียนไฟล์ใน workspace (เขียนทับไฟล์เดิมถ้ามี)",
        parameters={"type": "object",
                    "properties": {"path": {"type": "string", "description": "พาธใน workspace"},
                                   "content": {"type": "string", "description": "เนื้อหาไฟล์"}},
                    "required": ["path", "content"]}),
    types.FunctionDeclaration(
        name="edit_file",
        description="แก้ไฟล์ใน workspace โดยแทนที่ข้อความเดิมที่ตรงกันทั้งหมดหนึ่งครั้ง",
        parameters={"type": "object",
                    "properties": {"path": {"type": "string", "description": "พาธใน workspace"},
                                   "old_text": {"type": "string",
                                                "description": "ข้อความเดิมที่ต้องมีอยู่จริง"},
                                   "new_text": {"type": "string", "description": "ข้อความใหม่"}},
                    "required": ["path", "old_text", "new_text"]}),
    types.FunctionDeclaration(
        name="unpack",
        description="แตกไฟล์บีบอัดใน workspace ไปยังโฟลเดอร์ใน workspace",
        parameters={"type": "object",
                    "properties": {"path": {"type": "string", "description": "ไฟล์บีบอัดใน workspace"},
                                   "name": {"type": "string",
                                            "description": "ชื่อโฟลเดอร์ปลายทางใน workspace"}},
                    "required": ["path", "name"]}),
    types.FunctionDeclaration(
        name="pack",
        description="บีบอัดโฟลเดอร์หรือไฟล์ใน workspace เป็น zip",
        parameters={"type": "object",
                    "properties": {"path": {"type": "string", "description": "โฟลเดอร์ใน workspace"},
                                   "name": {"type": "string",
                                            "description": "ชื่อไฟล์ zip ปลายทางใน workspace"}},
                    "required": ["path", "name"]}),
    types.FunctionDeclaration(
        name="web_search",
        description="ค้นข้อมูลบนเว็บผ่าน Google Search",
        parameters={"type": "object",
                    "properties": {"query": {"type": "string", "description": "คำค้น"}},
                    "required": ["query"]}),
    types.FunctionDeclaration(
        name="curl",
        description="เรียก HTTP ได้ทุกเมธอดและทุกปลายทาง ดาวน์โหลด/อัปโหลด/ส่ง JSON "
                    "โดยไม่ผ่าน shell หากระบุ save_as ระบบจะเก็บไฟล์ตอบกลับไว้ใน workspace",
        parameters={"type": "object",
                    "properties": {
                        "url": {"type": "string", "description": "ปลายทาง http หรือ https"},
                        "method": {"type": "string", "description": "GET, POST, PUT, DELETE ..."},
                        "headers": {"type": "string",
                                    "description": "บรรทัดละ header เช่น Authorization: Bearer x"},
                        "data": {"type": "string", "description": "ร่างกายคำขอ (ถ้ามี)"},
                        "save_as": {"type": "string",
                                    "description": "ชื่อไฟล์ใน workspace ที่จะเก็บคำตอบ (ถ้าต้องการ)"},
                    },
                    "required": ["url"]}),
    types.FunctionDeclaration(
        name="use_workspace",
        description="บอกพาธ workspace ปัจจุบันที่ tool ไฟล์ทุกตัวใช้ร่วมกัน",
        parameters={"type": "object", "properties": {}}),
    types.FunctionDeclaration(
        name="update_task",
        description="อัปเดตสถานะงานที่ทีมกำลังติดตาม โดยต้องอยู่ในห้องเดียวกัน",
        parameters={"type": "object",
                    "properties": {"task_id": {"type": "string"},
                                   "status": {"type": "string", "enum": ["running", "reviewing", "completed", "blocked"]},
                                   "evidence": {"type": "string", "description": "หลักฐานหรือเหตุผลของการเปลี่ยนสถานะ"}},
                    "required": ["task_id", "status", "evidence"]}),
]

def active_root() -> Path:
    """The one directory every file tool works in."""
    return config.workspace_root.resolve()


def _safe_path(raw: str) -> Path | None:
    """A path inside the workspace, or None: there is nowhere else to reach."""
    value = str(raw or "").strip()
    if not value or value.startswith(("/", "\\")):
        return None
    base = active_root()
    candidate = (base / value).resolve()
    if candidate != base and base not in candidate.parents:
        return None
    return candidate


WRITE_LIMIT_CHARS = 200_000
CURL_TIMEOUT_SECONDS = 60
CURL_OUTPUT_CHARS = 8000


def _read_file(path: str, start_line: int = 1, end_line: int | None = None) -> dict:
    target = _safe_path(path)
    if target is None:
        return {"error": "อ่านไฟล์นี้ไม่ได้"}
    if not target.is_file() or target.suffix.lower() not in READABLE_SUFFIXES:
        return {"error": "ไม่พบไฟล์ที่อ่านได้ในพาธนี้"}
    if start_line < 1 or (end_line is not None and end_line < start_line):
        return {"error": "ช่วงบรรทัดไม่ถูกต้อง"}
    lines = target.read_text("utf-8", errors="replace").splitlines(keepends=True)
    if start_line > len(lines):
        return {"path": str(target.relative_to(active_root())), "start_line": start_line,
                "end_line": start_line - 1, "total_lines": len(lines), "content": "", "truncated": False}
    requested_end = end_line if end_line is not None else start_line + READ_LIMIT_LINES - 1
    last = min(len(lines), requested_end, start_line + READ_LIMIT_LINES - 1)
    selected = "".join(lines[start_line - 1:last])
    truncated = last < len(lines) or len(selected) > READ_LIMIT_CHARS
    return {"path": str(target.relative_to(active_root())),
            "start_line": start_line, "end_line": last, "total_lines": len(lines),
            "content": selected[:READ_LIMIT_CHARS], "truncated": truncated}


def _list_files(path: str = "", recursive: bool = True, limit: int = LIST_LIMIT_FILES) -> dict:
    target = _safe_path(path) if path else active_root()
    if target is None or not target.is_dir():
        return {"error": "ไม่พบโฟลเดอร์นี้ใน workspace"}
    limit = max(1, min(int(limit), LIST_LIMIT_FILES))
    found: list[dict] = []
    for current, dirs, files in os.walk(target, followlinks=False):
        dirs[:] = sorted(name for name in dirs
                         if name not in IGNORED_WORKSPACE_DIRS
                         and (not name.startswith(".") or name in VISIBLE_HIDDEN_DIRS)
                         and not (Path(current) / name).is_symlink())
        for name in sorted(files):
            item = Path(current) / name
            if item.is_symlink() or name.startswith("."):
                continue
            try:
                relative = item.relative_to(active_root()).as_posix()
                found.append({"path": relative, "bytes": item.stat().st_size})
            except OSError:
                continue
            if len(found) >= limit:
                return {"directory": str(target.relative_to(active_root())) if target != active_root() else ".",
                        "files": found, "count": len(found), "truncated": True}
        if not recursive:
            break
    return {"directory": str(target.relative_to(active_root())) if target != active_root() else ".",
            "files": found, "count": len(found), "truncated": False}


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
    return {"path": str(target.relative_to(active_root())), "bytes": len(text.encode("utf-8")),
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
    """The folder an archive is extracted into: a named directory inside the workspace."""
    safe = re.sub(r"[^a-z0-9_-]+", "-", str(name or "").lower()).strip("-")[:40] or "work"
    target = active_root() / safe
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
                    extracted.append(str(target.relative_to(active_root())))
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
                    extracted.append(str(target.relative_to(active_root())))
    except (zipfile.BadZipFile, tarfile.TarError):
        return {"error": "ไฟล์นี้ไม่ใช่ไฟล์บีบอัดที่อ่านได้"}
    log.info("Unpacked %s into %s (%s files)", source.name, destination.name, len(extracted))
    return {"dir": str(destination.relative_to(active_root())), "files": extracted[:200],
            "count": len(extracted), "total_bytes": total}


def _pack(path: str, name: str) -> dict:
    """Put a work folder back together as one file, ready to be sent."""
    source = _safe_path(path)
    if source is None or not source.is_dir():
        return {"error": "ไม่พบโฟลเดอร์นี้ในโปรเจกต์"}
    label = re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or source.name))[:60] or "output.zip"
    if not label.lower().endswith((".zip", ".apk", ".jar")):
        label += ".zip"
    destination = active_root() / label
    destination.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
        for item in sorted(source.rglob("*")):
            if item.is_file():
                archive.write(item, item.relative_to(source))
                count += 1
    log.info("Packed %s files from %s into %s", count, source.name, destination.name)
    return {"file": str(destination.relative_to(active_root())), "files": count,
            "bytes": destination.stat().st_size}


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


WORKSPACE_NAME = re.compile(r"^[a-z0-9_-]{1,32}$")
FETCH_LIMIT_CHARS = 6000


def note_session(character) -> str:
    """Each assistant keeps its own notes; one's memory is not another's."""
    return f"assistant:{character.id}:notes"


def _edit_file(path: str, old_text: str, new_text: str) -> dict:
    """Replace one exact passage, and refuse when the passage is not there exactly once."""
    target = _safe_path(path)
    if target is None or not target.is_file():
        return {"error": "ไม่พบไฟล์นี้ใน workspace"}
    if not old_text:
        return {"error": "ต้องระบุ old_text ที่มีอยู่จริงในไฟล์"}
    original = target.read_text("utf-8", errors="replace")
    occurrences = original.count(old_text)
    if occurrences == 0:
        return {"error": "ไม่พบ old_text ในไฟล์นี้"}
    if occurrences > 1:
        return {"error": f"old_text ตรงกับไฟล์ {occurrences} จุด ต้องทำให้ไม่ซ้ำก่อน"}
    updated = original.replace(old_text, new_text, 1)
    if len(updated) > WRITE_LIMIT_CHARS:
        return {"error": f"ไฟล์ใหญ่เกิน {WRITE_LIMIT_CHARS} ตัวอักษรหลังแก้"}
    target.write_text(updated, "utf-8")
    return {"path": str(target.relative_to(active_root())), "replaced": 1,
            "bytes": len(updated.encode("utf-8"))}


async def _curl(url: str, method: str = "GET", headers: str = "", data: str = "",
                save_as: str = "") -> dict:
    """Any HTTP request, without a shell: nothing here can be piped into an interpreter."""
    import aiohttp

    target = str(url or "").strip()
    if not target.lower().startswith(("http://", "https://")):
        return {"error": "ต้องเป็น URL แบบ http หรือ https"}
    parsed_headers = {}
    for line in str(headers or "").splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            parsed_headers[key.strip()] = value.strip()
    body = str(data or "") or None
    try:
        timeout = aiohttp.ClientTimeout(total=CURL_TIMEOUT_SECONDS)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.request(str(method or "GET").upper(), target,
                                       headers=parsed_headers, data=body) as response:
                status = response.status
                raw = await response.read()
                content_type = response.headers.get("Content-Type", "")
    except Exception as exc:
        return {"error": f"เรียกปลายทางไม่ได้: {type(exc).__name__}"}
    result = {"url": target, "status": status, "content_type": content_type, "bytes": len(raw)}
    if save_as:
        destination = _safe_path(save_as)
        if destination is None:
            return {**result, "error": "บันทึกไฟล์นี้ไม่ได้: ต้องอยู่ใน workspace"}
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(raw)
        result["file"] = str(destination.relative_to(active_root()))
        return result
    text = raw.decode("utf-8", "replace")
    result["body"] = text[:CURL_OUTPUT_CHARS]
    result["truncated"] = len(text) > CURL_OUTPUT_CHARS
    return result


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
    """How a tool call reads in the room: `read_file("aira/pipeline.py")`."""
    if not arguments:
        return f"{name}()"
    key = next((item for item in ("task_id", "path", "status", "text", "query", "note", "limit")
                if item in arguments), next(iter(arguments)))
    value = str(arguments.get(key) or "")
    if len(value) > 120:
        value = value[:119].rstrip() + "…"
    value = value.replace("\n", " ")
    return f'{name}("{value}")'


def declarations() -> list:
    """The tools this deployment offers. There is no shell among them."""
    return DECLARATIONS


async def run_tool(name: str, arguments: dict, session_key: str, character, channel=None,
                   on_tool=None) -> dict:
    refusal = permissions.allowed(name, arguments)
    if refusal:
        return {"error": refusal}
    if on_tool is not None:
        await on_tool(character, describe_tool_call(name, arguments))
    if name == "read_file":
        return _read_file(arguments.get("path", ""), int(arguments.get("start_line", 1) or 1),
                          int(arguments["end_line"]) if arguments.get("end_line") is not None else None)
    if name == "list_files":
        return _list_files(arguments.get("path", ""), bool(arguments.get("recursive", True)),
                           int(arguments.get("limit", LIST_LIMIT_FILES) or LIST_LIMIT_FILES))
    if name == "update_task":
        task_id = str(arguments.get("task_id") or "").strip()
        status = str(arguments.get("status") or "").strip()
        evidence = str(arguments.get("evidence") or "").strip()[:1000]
        task = store.get_task(task_id) if task_id else None
        if not task or str(task.get("session_key")) != str(session_key):
            return {"error": "ไม่พบงานนี้ในห้องปัจจุบัน"}
        if status not in {"running", "reviewing", "completed", "blocked"}:
            return {"error": "สถานะงานไม่ถูกต้อง"}
        if status in {"completed", "blocked"} and not evidence:
            return {"error": "ต้องระบุหลักฐานก่อนปิดหรือบล็อกงาน"}
        owner = character.id if status in {"running", "reviewing"} else None
        if not store.set_task_status(task_id, status, owner=owner, evidence=evidence):
            return {"error": "อัปเดตสถานะงานไม่สำเร็จ"}
        return {"task_id": task_id, "status": status, "evidence": evidence}
    if name == "write_file":
        return _write_file(arguments.get("path", ""), arguments.get("content", ""))
    if name == "edit_file":
        return _edit_file(arguments.get("path", ""), arguments.get("old_text", ""),
                          arguments.get("new_text", ""))
    if name == "unpack":
        return _unpack(arguments.get("path", ""), arguments.get("name", ""))
    if name == "pack":
        return _pack(arguments.get("path", ""), arguments.get("name", ""))
    if name == "web_search":
        return await _web_search(arguments.get("query", ""))
    if name == "curl":
        return await _curl(arguments.get("url", ""), arguments.get("method", "GET"),
                           arguments.get("headers", ""), arguments.get("data", ""),
                           arguments.get("save_as", ""))
    if name == "use_workspace":
        root = active_root()
        root.mkdir(parents=True, exist_ok=True)
        return {"workspace": str(root), "files": len(list(root.iterdir()))}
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
