from __future__ import annotations

import base64
import json
import logging
import math
import re
import uuid
from datetime import datetime, timedelta, timezone
from array import array
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import ROOT, config
from .gemini import embed
from .memory_index import VectorIndex
from .store import store
from .store_schema import is_judgment_framing

log = logging.getLogger("aira.memory")
LEGACY_SESSION_KEY = "legacy:unattributed"
# Only a handful of rooms are warm at once; a session's vectors leave memory when it is evicted.
MAX_WARM_SESSIONS = 8
_semantic_indexes: dict[str, VectorIndex] = {}
_semantic_order: list[str] = []
_episode_indexes: dict[str, VectorIndex] = {}
_episode_order: list[str] = []


def _cache_key(session_key: str) -> str:
    """A warm index belongs to one database and one session."""
    return f"{store.instance_id}:{session_key}"


def _warm(indexes: dict[str, VectorIndex], order: list[str], session_key: str) -> VectorIndex | None:
    """The index for this session, loading it once and evicting the coldest when needed."""
    if session_key in indexes:
        if session_key in order:
            order.remove(session_key)
        order.append(session_key)
        return indexes[session_key]
    index = VectorIndex()
    indexes[session_key] = index
    order.append(session_key)
    while len(order) > MAX_WARM_SESSIONS:
        oldest = order.pop(0)
        indexes.pop(oldest, None)
    return index


def _semantic_payload(row: dict) -> dict:
    try:
        metadata = json.loads(row.get("metadata_json") or "{}")
    except (ValueError, TypeError):
        metadata = {}
    return {"text": row["text"], "user_id": row["user_id"], "timestamp": row["timestamp"],
            "session_key": row["session_key"], "metadata": metadata}


def semantic_index(session_key: str) -> VectorIndex:
    """Every memory of one session, loaded once and kept in memory."""
    index = _warm(_semantic_indexes, _semantic_order, _cache_key(session_key))
    if len(index):
        return index
    for row in store.db.execute(
            "SELECT * FROM semantic_memories WHERE session_key=?", (session_key,)).fetchall():
        item = dict(row)
        try:
            vector = unpack_vector(item["embedding_json"])
        except (ValueError, TypeError):
            continue
        payload = _semantic_payload(item)
        index.add(item["id"], vector, payload, facets={
            "user": str(item["user_id"] or ""),
            "usable": "no" if is_boilerplate(payload["text"]) else "yes"})
    return index


def episode_index(session_key: str) -> VectorIndex:
    index = _warm(_episode_indexes, _episode_order, _cache_key(session_key))
    if len(index):
        return index
    for row in store.db.execute(
            "SELECT * FROM episodic_memories WHERE session_key=?", (session_key,)).fetchall():
        item = dict(row)
        try:
            vector = unpack_vector(item["embedding_json"])
        except (ValueError, TypeError):
            continue
        try:
            participants = json.loads(item.get("participants_json") or "[]")
        except (ValueError, TypeError):
            participants = []
        index.add(item["id"], vector, {
            "text": item["text"], "session_key": item["session_key"], "date": item["date"],
            "period": item["period"], "start_time": item["start_time"],
            "end_time": item["end_time"], "participants": participants,
            "created_at": item["created_at"]},
            facets={"usable": "no" if is_boilerplate(item["text"]) else "yes"})
    return index



def pack_vector(vector: list[float] | array) -> str:
    """Store an embedding as base64 float32: a third of the bytes and no parsing per row."""
    return "b32:" + base64.b64encode(array("f", vector).tobytes()).decode("ascii")


def unpack_vector(value: str) -> list[float]:
    """Read either the packed form or the older JSON form."""
    if value.startswith("b32:"):
        packed = array("f")
        packed.frombytes(base64.b64decode(value[4:]))
        return list(packed)
    return json.loads(value)


def _vector_json(vector: list[float]) -> str:
    values = [float(value) for value in vector]
    if not values or not all(math.isfinite(value) for value in values):
        raise ValueError("Embedding vector is empty or contains non-finite values")
    return json.dumps(values, separators=(",", ":"))


def _cosine_similarity(left: list[float], right: list[float]) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    norm_left = math.sqrt(sum(a * a for a in left))
    norm_right = math.sqrt(sum(b * b for b in right))
    if not norm_left or not norm_right:
        return 0.0
    return max(-1.0, min(1.0, dot / (norm_left * norm_right)))


def similarity_of(distance) -> float:
    if distance is None:
        return 0.0
    try:
        return float(distance)
    except (ValueError, TypeError):
        return 0.0


def _session_where(session_key: str) -> dict:
    return {"sessionKey": session_key}


async def save_memory(text: str, user_id: str, timestamp: str, session_key: str,
                      metadata: dict | None = None, memory_id: str | None = None) -> str:
    vector = await embed(text, "document")
    return save_memory_vector(text, vector, user_id, timestamp, session_key, metadata, memory_id)


def save_memory_vector(text: str, vector: list[float], user_id: str, timestamp: str,
                       session_key: str, metadata: dict | None = None, memory_id: str | None = None) -> str:
    ident = memory_id or str(uuid.uuid4())
    meta = {"userId": str(user_id) if user_id is not None else "", "timestamp": timestamp, "sessionKey": session_key, **(metadata or {})}
    warm = _semantic_indexes.get(_cache_key(session_key))
    if warm is not None:
        warm.add(ident, vector, {"text": text, "user_id": str(user_id) if user_id is not None else "",
                                 "timestamp": timestamp, "session_key": session_key,
                                 "metadata": meta},
                 facets={"user": str(user_id or ""),
                         "usable": "no" if is_boilerplate(text) else "yes"})
    store.db.execute("""INSERT INTO semantic_memories
        (id,text,embedding_json,user_id,timestamp,session_key,metadata_json)
        VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET text=excluded.text,embedding_json=excluded.embedding_json,
        user_id=excluded.user_id,timestamp=excluded.timestamp,session_key=excluded.session_key,
        metadata_json=excluded.metadata_json""",
        (ident, text, pack_vector(vector), str(user_id) if user_id is not None else None,
         timestamp, session_key, json.dumps(meta, ensure_ascii=False)))
    return ident


async def search_memories(text: str, session_key: str, limit: int = 8,
                          min_similarity: float | None = None) -> list[dict]:
    if limit <= 0:
        return []
    return search_memories_by_vector(await embed(text, "query"), session_key, limit, min_similarity)


def _semantic_rows(session_key: str | None = None, user_id: str | None = None) -> list[dict]:
    clauses, args = [], []
    if session_key:
        clauses.append("session_key=?"); args.append(session_key)
    if user_id:
        clauses.append("user_id=?"); args.append(str(user_id))
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    return [dict(row) for row in store.db.execute("SELECT * FROM semantic_memories" + where, args).fetchall()]


def has_memories(session_key: str) -> bool:
    """Whether the session has any long-term memory a turn should embed a query for."""
    for table in ("semantic_memories", "episodic_memories"):
        row = store.db.execute(
            f"SELECT 1 FROM {table} WHERE session_key=? LIMIT 1", (session_key,),
        ).fetchone()
        if row:
            return True
    return False


def search_memories_by_vector(vector: list[float], session_key: str, limit: int = 8,
                              min_similarity: float | None = None,
                              user_id: str | None = None) -> list[dict]:
    if limit <= 0:
        return []
    facets = {"usable": "yes"}
    if user_id is not None:
        facets["user"] = str(user_id)
    rows = []
    for score, ident, payload in semantic_index(session_key).search(vector, facets=facets):
        if min_similarity is not None and score < min_similarity:
            continue
        rows.append({"id": ident, "text": payload["text"], "metadata": payload["metadata"],
                     "timestamp": payload["timestamp"], "user_id": payload["user_id"],
                     "session_key": payload["session_key"], "score": score})
        if len(rows) >= limit:
            break
    return rows


# A memory is only worth keeping when it says something about the world. The
# character describing its own availability ("standing by", "I am here") or a
# sentence that merely reports who said what both come straight back out of the
# model as a canned line, so they never enter the store.
SELF_PRESENCE = re.compile(
    r"พร้อมรับคำสั่ง|อยู่ตรงนี้|แจ้งให้คุณทราบว่า|ฉันพร้อม|ยินดีช่วยเหลือ|รอคำสั่ง|"
    r"พร้อมให้บริการ|ปฏิบัติหน้าที่อยู่|standing by|here for you|at your service", re.I)
REPORTING_VERB = re.compile(r"^(?:แจ้ง|บอก|ตอบ|ถาม|กล่าว|พูด|รายงาน)")


def _normalize(text: str) -> str:
    return re.sub(r"[\s,.!?…\"'()\[\]]+", "", str(text or "")).lower()


def _char_grams(text: str, size: int = 4) -> set[str]:
    compact = _normalize(text)
    if len(compact) < size:
        return {compact} if compact else set()
    return {compact[index:index + size] for index in range(len(compact) - size + 1)}


def overlap_ratio(first: str, second: str, size: int = 4) -> float:
    """How much two Thai sentences say the same thing, without spaces to split on."""
    left, right = _char_grams(first, size), _char_grams(second, size)
    if not left or not right:
        return 0.0
    return len(left & right) / min(len(left), len(right))


MEMORY_FRAMING = re.compile(r"^(?:ฉัน)?(?:จำได้ว่า|จำได้|รู้ว่า|ฉันรู้ว่า|ฉันจำได้ว่า)")


def _restates_dialogue(text: str) -> bool:
    """A summary of who answered whom is episode material, not a memory.

    "จำได้ว่าคุณฟาริสบอกว่าชอบชา" is a memory about a person; "เรมตอบกลับคุณยูตะ
    ว่า..." is only a retelling of the transcript line that is already on screen.
    """
    compact = re.sub(r"\s+", " ", str(text or "").strip())
    if not compact or ":" in compact[:4] or compact.startswith(("-", "*")):
        return False
    if MEMORY_FRAMING.match(compact):
        return False
    for marker in ("ตอบกลับ", "ตอบว่า", "บอกว่า", "กล่าวว่า", "ถามว่า", "แจ้งว่า"):
        position = compact.find(marker)
        if 0 < position < 40:
            return True
    return False


def is_boilerplate(text: str) -> bool:
    """A line that is not a fact worth recalling: availability talk, a retelling of
    the dialogue, or a verdict on someone's intent or manners. Records already in
    the store that match are marked unusable, so they stop being retrieved."""
    compact = re.sub(r"\s+", " ", str(text or "").strip())
    return (bool(SELF_PRESENCE.search(compact)) or _restates_dialogue(compact)
            or is_judgment_framing(compact))


def worth_remembering(text: str, existing: list[str] | None = None) -> bool:
    compact = re.sub(r"\s+", " ", str(text or "").strip())
    if len(_normalize(compact)) < 12:
        return False
    if is_boilerplate(compact):
        return False
    for other in existing or []:
        # A reworded copy of a memory already held adds no fact; it only makes
        # that one framing louder every time it is retrieved.
        if overlap_ratio(compact, other) >= 0.6:
            return False
    return True


async def is_duplicate_memory(vector: list[float], session_key: str,
                              user_id: str | None = None) -> dict | None:
    found = search_memories_by_vector(vector, session_key, 1, user_id=user_id)
    return found[0] if found and found[0]["score"] >= config.memory_dedupe_similarity else None


async def ingest_memory_background(text: str, user_id: str, timestamp: str, session_key: str) -> None:
    """Embed and persist a semantic memory without blocking the Discord reply pipeline."""
    if not text or not text.strip():
        return
    known = [row["text"] for row in _semantic_rows(session_key=session_key, user_id=user_id)]
    if not worth_remembering(text, known):
        log.info("Memory rejected as boilerplate or a restatement: %s", text[:60])
        return
    try:
        vector = await embed(text, "document")
        duplicate = await is_duplicate_memory(vector, session_key, user_id=user_id)
        if duplicate:
            log.info("Skipped duplicate memory for user %s, score=%.2f", user_id, duplicate["score"])
            return
        save_memory_vector(
            text, vector, user_id, timestamp, session_key,
            {"eventTimestamp": timestamp, "createdAt": datetime.now(timezone.utc).isoformat()},
        )
    except Exception:
        log.exception("Memory ingestion failed for user %s", user_id)


async def persist_episode_background(session_key: str, history_session_key: str | None = None,
                                      character_id: str | None = None) -> None:
    """Build and persist one character's episode from the shared room history."""
    try:
        args = (session_key,) if history_session_key is None and character_id is None else (
            session_key, history_session_key, character_id
        )
        episode = await build_recent_episode(*args)
        if episode:
            await save_episode(episode)
    except Exception:
        log.exception("Episode persistence failed for character memory %s", session_key)


def _local_parts(timestamp: str) -> tuple[str, int]:
    try:
        dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(ZoneInfo(config.timezone))
    except (ValueError, TypeError):
        dt = datetime.now(ZoneInfo(config.timezone))
    return dt.strftime("%Y-%m-%d"), dt.hour


def episode_period(timestamp: str) -> str:
    _, hour = _local_parts(timestamp)
    if 5 <= hour < 12: return "morning"
    if 12 <= hour < 17: return "afternoon"
    if 17 <= hour < 22: return "evening"
    return "night"


def episode_id(session_key: str, start_time: str) -> str:
    value = (session_key + "\0" + start_time).encode("utf-16-le")
    hash_value = 2166136261
    for index in range(0, len(value), 2):
        code_unit = value[index] | (value[index + 1] << 8)
        hash_value ^= code_unit
        hash_value = (hash_value * 16777619) & 0xFFFFFFFF
    return "episode-" + format(hash_value, "08x")


def temporal_query(text: str, now: datetime | None = None) -> dict:
    now = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(config.timezone))
    lowered = text.casefold()
    patterns = [
        (r"เมื่อเช้า|ตอนเช้า|เช้านี้|this morning", "morning", 0),
        (r"เมื่อบ่าย|ตอนบ่าย|บ่ายนี้|this afternoon", "afternoon", 0),
        (r"เมื่อเย็น|ตอนเย็น|เย็นนี้|this evening", "evening", 0),
        (r"เมื่อคืน|ตอนกลางคืน|last night", "night", -1),
        (r"คืนนี้|tonight", "night", 0),
        (r"เมื่อวาน|วานนี้|yesterday", None, -1),
        (r"วันนี้|today", None, 0),
    ]
    for pattern, period, offset in patterns:
        if re.search(pattern, lowered):
            date = (now.date() + timedelta(days=offset)).isoformat()
            return {"date": date, **({"period": period} if period else {})}
    return {}


def build_episode(summaries: list[dict], session_key: str) -> dict | None:
    usable = sorted((item for item in summaries if str(item.get("summary") or "").strip()),
                    key=lambda item: item["timestamp"])
    if not usable: return None
    selected = [usable[-1]]
    gap = config.episode_gap_minutes * 60
    for current in reversed(usable[:-1]):
        first = selected[0]
        if _local_parts(current["timestamp"])[0] != _local_parts(first["timestamp"])[0]:
            break
        if episode_period(current["timestamp"]) != episode_period(first["timestamp"]): break
        t1 = datetime.fromisoformat(current["timestamp"].replace("Z", "+00:00"))
        t2 = datetime.fromisoformat(first["timestamp"].replace("Z", "+00:00"))
        if (t2 - t1).total_seconds() > gap: break
        selected.insert(0, current)
    first, last = selected[0], selected[-1]
    return {"id": episode_id(session_key, first["timestamp"]),
            "text": " ".join(item["summary"].strip() for item in selected),
            "session_key": session_key, "date": _local_parts(last["timestamp"])[0],
            "period": episode_period(last["timestamp"]), "start_time": first["timestamp"],
            "end_time": last["timestamp"],
            "participants": list(dict.fromkeys(item.get("user_id") for item in selected if item.get("user_id"))),
            "created_at": datetime.now(timezone.utc).isoformat()}


def save_episode_vector(episode: dict, vector: list[float]) -> None:
    warm = _episode_indexes.get(_cache_key(episode["session_key"]))
    if warm is not None:
        warm.add(episode["id"], vector, {
            "text": episode["text"], "session_key": episode["session_key"],
            "date": episode["date"], "period": episode["period"],
            "start_time": episode["start_time"], "end_time": episode["end_time"],
            "participants": episode.get("participants", []),
            "created_at": episode.get("created_at", "")},
                 facets={"usable": "no" if is_boilerplate(episode["text"]) else "yes"})
    store.db.execute("""INSERT INTO episodic_memories
        (id,text,embedding_json,session_key,date,period,start_time,end_time,participants_json,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET text=excluded.text,embedding_json=excluded.embedding_json,
        session_key=excluded.session_key,date=excluded.date,period=excluded.period,
        start_time=excluded.start_time,end_time=excluded.end_time,
        participants_json=excluded.participants_json,created_at=excluded.created_at""",
        (episode["id"], episode["text"], pack_vector(vector), episode["session_key"],
         episode["date"], episode["period"], episode["start_time"], episode["end_time"],
         json.dumps(episode.get("participants", [])), episode.get("created_at", "")))


async def save_episode(episode: dict) -> None:
    """Store an episode summary, unless it only restates the last exchange again."""
    text = str(episode.get("text") or "")
    known = [row["text"] for row in store.db.execute(
        "SELECT text FROM episodic_memories WHERE session_key=? ORDER BY created_at DESC LIMIT 40",
        (episode["session_key"],)).fetchall()]
    if not text.strip() or not worth_remembering(text, known):
        log.info("Episode rejected as a restatement or duplicate: %s", text[:60])
        return
    save_episode_vector(episode, await embed(text, "document"))


async def build_recent_episode(session_key: str, history_session_key: str | None = None,
                               character_id: str | None = None) -> dict | None:
    history = store.get_history(50, history_session_key or session_key)
    summaries = [
        {"timestamp": row["timestamp"], "summary": row["summary"], "user_id": row["user_id"]}
        for row in history
        if row["role"] == "model" and row.get("summary")
        and (character_id is None or row.get("character_id") == character_id)
    ]
    episode = build_episode(summaries, session_key)
    if episode:
        start = datetime.fromisoformat(episode["start_time"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(episode["end_time"].replace("Z", "+00:00"))
        margin = timedelta(minutes=config.episode_gap_minutes)
        participants = []
        for row in history:
            if row.get("role") != "user" or not row.get("user_id"):
                continue
            try:
                stamp = datetime.fromisoformat(str(row["timestamp"]).replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
            except (ValueError, TypeError, KeyError):
                continue
            if start - margin <= stamp <= end + margin:
                participants.append(str(row["user_id"]))
        episode["participants"] = list(dict.fromkeys(participants))
    return episode


async def recall_episodes(vector: list[float], session_key: str, query_text: str,
                          user_id: str | None = None) -> list[dict]:
    if config.episode_max_results <= 0:
        return []
    temporal = temporal_query(query_text)

    def usable(payload: dict) -> bool:
        if user_id is not None and str(user_id) not in {str(value) for value in payload["participants"]}:
            return False
        if temporal.get("date") and payload["date"] != temporal["date"]:
            return False
        if temporal.get("period") and payload["period"] != temporal["period"]:
            return False
        return not is_boilerplate(payload["text"])

    episodes = []
    for score, ident, payload in episode_index(session_key).search(
            vector, predicate=usable, facets={"usable": "yes"}):
        if score < config.episode_min_similarity:
            continue
        episodes.append({"id": ident, "text": payload["text"], "session_key": payload["session_key"],
                         "date": payload["date"], "period": payload["period"],
                         "start_time": payload["start_time"], "end_time": payload["end_time"],
                         "participants": payload["participants"], "created_at": payload["created_at"],
                         "score": score})
        if len(episodes) >= config.episode_max_results:
            break
    return episodes


RESET_MARKER_NAME = "fresh-memory-v2"
RESET_TABLES = (
    "messages", "semantic_memories", "episodic_memories", "user_profiles",
    "character_relationships", "character_pair_relationships", "character_profile_updates",
    "scenes", "openings", "image_usage", "turn_state_applied", "relationships",
    "agent_relationships", "project_notes", "idle_wait", "idle_state", "idle_material",
)


def history_floor(runtime_dir=None) -> datetime | None:
    """The instant before which Discord channel lines belong to old memory and stay out."""
    runtime = Path(runtime_dir) if runtime_dir is not None else ROOT / ".aira"
    try:
        payload = json.loads((runtime / RESET_MARKER_NAME).read_text("utf-8"))
        stamp = datetime.fromisoformat(str(payload["reset_at"]).replace("Z", "+00:00"))
    except (OSError, ValueError, TypeError, KeyError):
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)


def reset_persistent_memory_once(runtime_dir=None) -> dict:
    """Erase all pre-v2 persistent conversation/memory state once on the next deployment."""
    import shutil

    runtime = Path(runtime_dir) if runtime_dir is not None else ROOT / ".aira"
    runtime.mkdir(parents=True, exist_ok=True)
    marker = runtime / RESET_MARKER_NAME
    if marker.exists():
        return {"reset": False, "reason": "already_reset"}
    reset_at = datetime.now(timezone.utc)

    counts = {}
    store.db.execute("PRAGMA secure_delete=ON")
    with store.transaction(immediate=True):
        existing = {row["name"] for row in store.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        for table in RESET_TABLES:
            if table in existing:
                counts[table] = int(store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                store.db.execute(f"DELETE FROM {table}")
            else:
                counts[table] = 0

    # Reclaim deleted SQLite pages and truncate any WAL containing old records.
    store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    store.db.execute("VACUUM")

    legacy_chroma = runtime / "chroma"
    if legacy_chroma.is_symlink() or legacy_chroma.is_file():
        legacy_chroma.unlink()
    elif legacy_chroma.exists():
        shutil.rmtree(legacy_chroma)
    (runtime / "chroma-migration-v1").write_text("intentionally-cleared\n", encoding="utf-8")

    thought_state = runtime / "gemini-thought-signatures.json"
    if thought_state.exists():
        thought_state.unlink()

    temporary = marker.with_suffix(".tmp")
    temporary.write_text(json.dumps({"version": 2, "reset_at": reset_at.isoformat()}) + "\n",
                         encoding="utf-8")
    try:
        temporary.chmod(0o600)
    except OSError:
        pass
    temporary.replace(marker)
    try:
        marker.chmod(0o600)
    except OSError:
        pass
    return {"reset": True, **counts}


async def migrate_memory_sessions() -> dict[str, int]:
    rows = store.db.execute("SELECT id,user_id FROM semantic_memories WHERE session_key IS NULL OR session_key=''").fetchall()
    for row in rows:
        key = f"user:{row['user_id']}" if row["user_id"] else LEGACY_SESSION_KEY
        store.db.execute("UPDATE semantic_memories SET session_key=? WHERE id=?", (key, row["id"]))
    count = int(store.db.execute("SELECT COUNT(*) FROM semantic_memories WHERE session_key IS NOT NULL AND session_key<>''").fetchone()[0])
    return {"backfilled": len(rows), "unattributed": sum(1 for row in rows if not row["user_id"]), "already_keyed": count - len(rows)}


def migrate_character_memory_sessions() -> dict[str, int]:
    """Assign legacy room memories to Lily before enforcing per-character namespaces."""
    migrated = {}
    for table in ("semantic_memories", "episodic_memories"):
        rows = store.db.execute(
            f"SELECT id,session_key FROM {table} WHERE session_key<>? AND session_key NOT LIKE '%:character:%'",
            (LEGACY_SESSION_KEY,),
        ).fetchall()
        for row in rows:
            store.db.execute(
                f"UPDATE {table} SET session_key=? WHERE id=?",
                (f"{row['session_key']}:character:lily", row["id"]),
            )
        migrated[table] = len(rows)
    return migrated


def _episode_rows() -> list[dict]:
    rows = []
    for item in store.db.execute("SELECT * FROM episodic_memories").fetchall():
        row = dict(item)
        participants = json.loads(row.get("participants_json") or "[]")
        rows.append({"id": row["id"], "text": row["text"], "user_id": ",".join(participants),
                     "participants": participants, "session_key": row["session_key"],
                     "timestamp": row["start_time"], "type": "episodic"})
    return rows


def _matches_memory_filter(row: dict, filt: dict) -> bool:
    if filt.get("session_key") and row.get("session_key") != filt["session_key"]: return False
    if filt.get("user_id"):
        user_id = str(filt["user_id"])
        if row.get("type") == "episodic":
            if user_id not in row.get("participants", []): return False
        elif str(row.get("user_id") or "") != user_id: return False
    return True


def count_memories(filter: dict | None = None) -> int:
    filt = filter or {}
    semantic = _semantic_rows(filt.get("session_key"), filt.get("user_id"))
    if filt.get("ids"): semantic = [row for row in semantic if row["id"] in set(filt["ids"])]
    episodes = [row for row in _episode_rows() if _matches_memory_filter(row, filt)]
    if filt.get("ids"): episodes = [row for row in episodes if row["id"] in set(filt["ids"])]
    return len(semantic) + len(episodes)


def list_memories(filter: dict | None = None) -> list[dict]:
    filt = filter or {}
    semantic = _semantic_rows(filt.get("session_key"), filt.get("user_id"))
    if filt.get("ids"): semantic = [row for row in semantic if row["id"] in set(filt["ids"])]
    rows = []
    for row in semantic:
        rows.append({"id": row["id"], "text": row["text"], "user_id": row["user_id"],
                     "session_key": row["session_key"], "timestamp": row["timestamp"], "type": "semantic"})
    rows.extend(row for row in _episode_rows() if _matches_memory_filter(row, filt)
                and (not filt.get("ids") or row["id"] in set(filt["ids"])))
    rows.sort(key=lambda row: str(row.get("timestamp") or ""), reverse=True)
    return rows[:int(filt.get("limit", 20))]


async def search_memories_text(query: str, limit: int = 10, session_key: str | None = None) -> list[dict]:
    if limit <= 0: return []
    vector = await embed(query, "query")
    candidates = _semantic_rows(session_key=session_key)
    rows = []
    for row in candidates:
        try: stored = json.loads(row["embedding_json"])
        except (ValueError, TypeError): continue
        rows.append({"id": row["id"], "text": row["text"], "user_id": row["user_id"],
                     "session_key": row["session_key"], "score": _cosine_similarity(vector, stored)})
    rows.sort(key=lambda row: row["score"], reverse=True)
    return rows[:limit]


def delete_memories(filter: dict | None = None) -> int:
    filt = filter or {}
    if not (filt.get("ids") or filt.get("user_id") or filt.get("session_key")):
        raise ValueError("delete_memories requires an ID, user_id or session_key; use clear_memories() for an explicit full clear")
    semantic = _semantic_rows(filt.get("session_key"), filt.get("user_id"))
    episode = [row for row in _episode_rows() if _matches_memory_filter(row, filt)]
    if filt.get("ids"):
        wanted = set(filt["ids"])
        semantic = [row for row in semantic if row["id"] in wanted]
        episode = [row for row in episode if row["id"] in wanted]
    for row in semantic: store.db.execute("DELETE FROM semantic_memories WHERE id=?", (row["id"],))
    for row in episode: store.db.execute("DELETE FROM episodic_memories WHERE id=?", (row["id"],))
    return len(semantic) + len(episode)


def clear_memories() -> int:
    count = count_memories()
    store.db.execute("DELETE FROM semantic_memories")
    store.db.execute("DELETE FROM episodic_memories")
    return count


def migrate_legacy_chroma() -> dict:
    """Best-effort one-time import; Chroma is optional and is never needed after migration."""
    marker = ROOT / ".aira" / "chroma-migration-v1"
    if marker.exists(): return {"migrated": 0, "skipped": True}
    legacy_path = ROOT / ".aira" / "chroma"
    if not legacy_path.exists(): return {"migrated": 0, "skipped": True}
    try:
        import chromadb
    except ImportError:
        log.warning("Legacy Chroma data remains untouched at %s; Chroma is not installed, SQLite memory starts empty", legacy_path)
        return {"migrated": 0, "skipped": True}
    client = chromadb.PersistentClient(path=str(legacy_path))
    migrated = 0
    names = {item.name if hasattr(item, "name") else str(item) for item in client.list_collections()}
    for old_name, table in ((config.chroma_collection, "semantic_memories"), (config.episode_collection, "episodic_memories")):
        if old_name not in names: continue
        collection = client.get_collection(old_name)
        total = collection.count()
        for offset in range(0, total, 250):
            batch = collection.get(limit=250, offset=offset, include=["documents", "metadatas", "embeddings"])
            ids = batch.get("ids") or []
            docs = batch.get("documents") or []
            metas = batch.get("metadatas") or []
            vectors = batch.get("embeddings")
            for index, ident in enumerate(ids):
                if vectors is None or index >= len(vectors) or vectors[index] is None: continue
                meta = metas[index] or {}
                text = docs[index] or ""
                if table == "semantic_memories":
                    save_memory_vector(text, list(vectors[index]), str(meta.get("userId") or ""),
                                       str(meta.get("timestamp") or ""), str(meta.get("sessionKey") or
                                       (f"user:{meta['userId']}" if meta.get("userId") else LEGACY_SESSION_KEY)),
                                       meta, ident)
                else:
                    participants = meta.get("participants", [])
                    if isinstance(participants, str): participants = participants.split(",") if participants else []
                    episode = {"id": ident, "text": text, "session_key": meta.get("sessionKey", LEGACY_SESSION_KEY),
                               "date": meta.get("date", ""), "period": meta.get("period", "night"),
                               "start_time": meta.get("startTime", ""), "end_time": meta.get("endTime", ""),
                               "participants": participants, "created_at": meta.get("createdAt", "")}
                    save_episode_vector(episode, list(vectors[index]))
                migrated += 1
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"migrated": migrated, "completed_at": datetime.now(timezone.utc).isoformat()}) + "\n", encoding="utf-8")
    marker.chmod(0o600)
    log.info("Imported %s legacy Chroma memories into SQLite; old Chroma files were retained", migrated)
    return {"migrated": migrated, "skipped": False}
