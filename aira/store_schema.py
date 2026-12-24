from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from .relationships import is_bond

MAX_FACTS = 40
# A character sometimes echoes the prompt's "no relationship yet" placeholder back
# as its answer; storing it would later look like a real feeling.
RELATIONSHIP_PLACEHOLDERS = {
    "ยังไม่เคยสร้างความสัมพันธ์", "ยังไม่มีข้อมูลความสัมพันธ์", "ไม่มีการเปลี่ยนแปลง",
    "ไม่เปลี่ยนแปลง", "เหมือนเดิม", "ไม่มี", "ไม่ระบุ", "ไม่มีอะไรเปลี่ยน",
}
MAX_NICKNAMES = 8
USER_PREFIX = "user:"
GROUP_PREFIX = "group:"
LEGACY_SESSION_KEY = "legacy:unattributed"

LEGACY_BOND_DESCRIPTIONS = {
    "stranger": "เราเพิ่งเริ่มรู้จักกัน ยังอยู่ในช่วงทำความรู้จัก",
    "acquaintance": "เราเริ่มคุ้นเคยกันในฐานะคนรู้จัก",
    "friend": "เรามีความเป็นเพื่อนและพูดคุยกันได้อย่างสบายใจ",
    "close_friend": "เราสนิทและไว้ใจกันมากขึ้น",
    "crush": "มีความรู้สึกพิเศษและความสนใจเชิงโรแมนติกที่กำลังก่อตัว",
    "lover": "เราเคยตกลงคบหากันในฐานะคนรัก",
    "soulmate": "เรามีความผูกพันลึกซึ้งและเคยตกลงเป็นคู่ชีวิต",
    "enemy": "เราเคยมีความขัดแย้งและความไม่ไว้วางใจกัน",
    "sibling": "เราเคยตกลงผูกพันกันแบบพี่น้อง",
    "family": "เราเคยตกลงผูกพันกันแบบครอบครัว",
}


# A character's verdict on another person's intent or manners ("he keeps disturbing
# my work", "she is being rude") is a feeling from one turn, not a fact about that
# person. Stored as memory or as the relationship, it is retrieved next turn as if
# it were true and the character scolds again, so the framing feeds itself. Memory
# and relationship records therefore hold observable facts and shared history only;
# judgments like these never enter them, and records already holding them are not
# read back.
JUDGMENT_FRAMING = re.compile(
    r"รบกวน|ก่อกวน|เวลาทำงาน|มีงานอื่นต้องทำ|ปล่อยให้.{0,12}ทำงาน|"
    r"เสียมารยาท|ไร้มารยาท|ไม่มีมารยาท|ไร้สาระ|กวนประสาท|กวนเวลา|"
    r"เรียกร้องความสนใจ|เซ้าซี้|ปั่นหัว|ละลาบละล้วง|น่ารำคาญ|"
    r"ไม่มีธุระ|ธุระสำคัญ|เรื่องสำคัญจริง|พื้นที่นี้มีไว้สำหรับ|"
    r"กรุณาหยุด|หยุดพฤติกรรม|พูดจาเหลวไหล|เหลวไหล")


def is_judgment_framing(text: str | None) -> bool:
    """Whether a record is a verdict on someone's intent or manners, not a fact."""
    return bool(JUDGMENT_FRAMING.search(str(text or "")))


def real_relationship(value: str | None) -> str:
    """Return the text only when it says something about the relationship."""
    text = str(value or "").strip()
    if not text or len(text) > 1200:
        return ""
    if text.rstrip(" .!") in RELATIONSHIP_PLACEHOLDERS:
        return ""
    if is_judgment_framing(text):
        return ""
    return text


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def user_session_key(user_id: str) -> str:
    return USER_PREFIX + str(user_id)


def group_session_key(channel_id: str) -> str:
    return GROUP_PREFIX + str(channel_id)


def _json_array(raw: Any) -> list:
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, str):
        return []
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return []
    return value if isinstance(value, list) else []


def _normalize_facts(raw: Any, timestamp: str = "") -> list[dict]:
    result = []
    for item in _json_array(raw):
        if isinstance(item, str):
            text = item.strip()
            if text:
                result.append({"text": text, "timestamp": timestamp, "status": "confirmed"})
        elif isinstance(item, dict):
            text = str(item.get("text") or "").strip()
            if text:
                result.append({
                    "text": text,
                    "timestamp": str(item.get("timestamp") or ""),
                    "status": "historical" if item.get("status") == "historical" else "confirmed",
                })
    return result


def initialize_database(store: Any) -> None:
    """Create tables and run idempotent schema migrations for Store."""
    db = store.db
    db.execute("""CREATE TABLE IF NOT EXISTS agent_relationships(
        character_id TEXT NOT NULL,
        target_id TEXT NOT NULL,
        text TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(character_id, target_id)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS token_usage(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        day TEXT NOT NULL,
        character_id TEXT,
        model TEXT,
        tokens INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS project_notes(
        id TEXT PRIMARY KEY,
        project TEXT NOT NULL,
        text TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""")
    # The first words a character has been opening with, so a turn cannot start the same way twice.
    db.execute("""CREATE TABLE IF NOT EXISTS openings(
        character_id TEXT NOT NULL,
        session_key TEXT NOT NULL,
        opening TEXT NOT NULL,
        used_at TEXT NOT NULL,
        PRIMARY KEY(character_id, session_key, opening)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS messages(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        role TEXT NOT NULL CHECK(role IN ('user','model')),
        user_id TEXT, user_name TEXT, text TEXT NOT NULL, timestamp TEXT NOT NULL,
        file_name TEXT, summary TEXT, session_key TEXT, character_id TEXT
    )""")
    message_cols = store._columns("messages")
    for name, ddl in (
        ("summary", "TEXT"), ("session_key", "TEXT"), ("character_id", "TEXT"),
        ("discord_message_id", "TEXT"), ("reply_to_message_id", "TEXT"),
        ("media_summary", "TEXT"),
    ):
        if name not in message_cols:
            db.execute(f"ALTER TABLE messages ADD COLUMN {name} {ddl}")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS semantic_memories(
            id TEXT PRIMARY KEY, text TEXT NOT NULL, embedding_json TEXT NOT NULL,
            user_id TEXT, timestamp TEXT NOT NULL, session_key TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_semantic_session ON semantic_memories(session_key);
        CREATE INDEX IF NOT EXISTS idx_semantic_user ON semantic_memories(user_id);
        CREATE INDEX IF NOT EXISTS idx_semantic_timestamp ON semantic_memories(timestamp);
        CREATE TABLE IF NOT EXISTS episodic_memories(
            id TEXT PRIMARY KEY, text TEXT NOT NULL, embedding_json TEXT NOT NULL,
            session_key TEXT NOT NULL, date TEXT NOT NULL, period TEXT NOT NULL,
            start_time TEXT NOT NULL, end_time TEXT NOT NULL,
            participants_json TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_episodes_session ON episodic_memories(session_key);
        CREATE INDEX IF NOT EXISTS idx_episodes_date ON episodic_memories(date, period);
    """)
    db.execute("""CREATE TABLE IF NOT EXISTS image_usage(
        character_id TEXT NOT NULL,
        image TEXT NOT NULL,
        used_at TEXT NOT NULL
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_messages_timestamp ON messages(timestamp)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_messages_user_id ON messages(user_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_messages_session_key ON messages(session_key)")
    store._migrate_message_sessions()
    # One-time rename of the sole character from Isla to Lily: her stored history,
    # relationships, usages and memory namespaces all follow, so nothing is orphaned
    # under a character that no longer exists. Idempotent: after the first run no
    # 'isla' rows remain for these statements to touch.
    db.execute(
        "UPDATE messages SET character_id='lily', user_name='Lily' "
        "WHERE role='model' AND (character_id='isla' OR user_name='Isla')"
    )
    db.execute("UPDATE OR IGNORE openings SET character_id='lily' WHERE character_id='isla'")
    db.execute("DELETE FROM openings WHERE character_id='isla'")
    for table in ("token_usage", "image_usage"):
        db.execute(f"UPDATE {table} SET character_id='lily' WHERE character_id='isla'")
    for table in ("semantic_memories", "episodic_memories"):
        db.execute(
            f"UPDATE {table} SET session_key=REPLACE(session_key, ':character:isla', ':character:lily') "
            f"WHERE session_key LIKE '%:character:isla%'"
        )
    db.execute(
        "UPDATE messages SET character_id='lily' "
        "WHERE role='model' AND (user_name IS NULL OR user_name='') AND character_id IS NULL"
    )

    desired = {
        "user_id": "TEXT",
        "user_name": "TEXT NOT NULL DEFAULT ''",
        "nickname_json": "TEXT NOT NULL DEFAULT '[]'",
        "bond": "TEXT NOT NULL DEFAULT 'stranger'",
        "xp": "INTEGER NOT NULL DEFAULT 0",
        "flirt_count": "INTEGER NOT NULL DEFAULT 0",
        "approved_lover": "INTEGER NOT NULL DEFAULT 0",
        "approved_soulmate": "INTEGER NOT NULL DEFAULT 0",
        "approved_sibling": "INTEGER NOT NULL DEFAULT 0",
        "approved_family": "INTEGER NOT NULL DEFAULT 0",
        "facts_json": "TEXT NOT NULL DEFAULT '[]'",
    }
    if not store._columns("user_profiles"):
        db.execute("""CREATE TABLE user_profiles(
            user_id TEXT PRIMARY KEY, user_name TEXT NOT NULL DEFAULT '',
            nickname_json TEXT NOT NULL DEFAULT '[]', bond TEXT NOT NULL DEFAULT 'stranger',
            xp INTEGER NOT NULL DEFAULT 0, flirt_count INTEGER NOT NULL DEFAULT 0,
            approved_lover INTEGER NOT NULL DEFAULT 0, approved_soulmate INTEGER NOT NULL DEFAULT 0,
            approved_sibling INTEGER NOT NULL DEFAULT 0, approved_family INTEGER NOT NULL DEFAULT 0,
            facts_json TEXT NOT NULL DEFAULT '[]'
        )""")
    else:
        columns = store._columns("user_profiles")
        for name, ddl in desired.items():
            if name not in columns:
                add_ddl = "TEXT" if name == "user_id" else ddl
                db.execute(f"ALTER TABLE user_profiles ADD COLUMN {name} {add_ddl}")
        columns = store._columns("user_profiles")
        if "name" in columns:
            db.execute(
                "UPDATE user_profiles SET user_name=name "
                "WHERE (user_name='' OR user_name IS NULL) AND name IS NOT NULL"
            )
        if "nicknames_json" in columns:
            db.execute(
                "UPDATE user_profiles SET nickname_json=nicknames_json "
                "WHERE nickname_json='[]' AND nicknames_json IS NOT NULL AND nicknames_json<>'[]'"
            )
    if store._columns("relationships"):
        rel_cols = store._columns("relationships")
        name_col = "user_name" if "user_name" in rel_cols else "''"
        state_col = "state" if "state" in rel_cols else "'stranger'"
        xp_col = "xp" if "xp" in rel_cols else "0"
        rows = db.execute(
            f"SELECT user_id,{name_col} AS user_name,{state_col} AS state,{xp_col} AS xp FROM relationships"
        ).fetchall()
        for row in rows:
            bond = row["state"] if is_bond(row["state"]) else "stranger"
            db.execute(
                """INSERT INTO user_profiles(user_id,user_name,bond,xp)
                VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
                user_name=CASE WHEN user_profiles.user_name='' THEN excluded.user_name ELSE user_profiles.user_name END,
                bond=CASE WHEN user_profiles.bond='stranger' THEN excluded.bond ELSE user_profiles.bond END,
                xp=CASE WHEN user_profiles.xp=0 THEN excluded.xp ELSE user_profiles.xp END""",
                (row["user_id"], row["user_name"] or row["user_id"], bond, int(row["xp"] or 0)),
            )
        missing = db.execute(
            "SELECT COUNT(*) FROM relationships WHERE user_id NOT IN (SELECT user_id FROM user_profiles)"
        ).fetchone()[0]
        if not missing:
            db.execute("DROP TABLE relationships")

    db.execute("""CREATE TABLE IF NOT EXISTS character_relationships(
        character_id TEXT NOT NULL, user_id TEXT NOT NULL, relationship TEXT NOT NULL,
        updated_at TEXT NOT NULL, PRIMARY KEY(character_id,user_id))""")
    db.execute("UPDATE OR IGNORE character_relationships SET character_id='lily' WHERE character_id='isla'")
    db.execute("DELETE FROM character_relationships WHERE character_id='isla'")

    for row in db.execute("SELECT user_id,bond,xp FROM user_profiles").fetchall():
        if db.execute(
            "SELECT 1 FROM character_relationships WHERE character_id='lily' AND user_id=?",
            (row["user_id"],),
        ).fetchone():
            continue
        bond = row["bond"] if row["bond"] in LEGACY_BOND_DESCRIPTIONS else "stranger"
        if bond == "stranger" and int(row["xp"] or 0) == 0:
            continue
        db.execute(
            "INSERT INTO character_relationships(character_id,user_id,relationship,updated_at) VALUES('lily',?,?,?)",
            (row["user_id"], LEGACY_BOND_DESCRIPTIONS[bond], utc_now()),
        )

    db.execute("""CREATE TABLE IF NOT EXISTS turn_state_applied(
        session_key TEXT NOT NULL, user_id TEXT NOT NULL, event_timestamp TEXT NOT NULL,
        applied_at TEXT NOT NULL, PRIMARY KEY(session_key,user_id,event_timestamp))""")
    db.execute("""CREATE TABLE IF NOT EXISTS character_profile_updates(
        session_key TEXT NOT NULL, user_id TEXT NOT NULL, character_id TEXT NOT NULL,
        event_timestamp TEXT NOT NULL, applied_at TEXT NOT NULL,
        PRIMARY KEY(session_key,user_id,character_id,event_timestamp))""")
    # The Isla -> Lily rename for the tables created above (see the first half of
    # the rename next to the messages backfill). Runs before any new 'lily' rows
    # are seeded from legacy bonds on the next startup, and is a no-op afterwards.
    db.execute("UPDATE OR IGNORE character_profile_updates SET character_id='lily' WHERE character_id='isla'")
    db.execute("DELETE FROM character_profile_updates WHERE character_id='isla'")
    db.execute(
        "UPDATE turn_state_applied SET session_key=REPLACE(session_key, ':character:isla', ':character:lily') "
        "WHERE session_key LIKE '%:character:isla%'"
    )

    for row in db.execute("SELECT user_id,facts_json FROM user_profiles").fetchall():
        normalized = _normalize_facts(row["facts_json"])
        serial = json.dumps(normalized, ensure_ascii=False)
        if serial != (row["facts_json"] or "[]"):
            db.execute("UPDATE user_profiles SET facts_json=? WHERE user_id=?", (serial, row["user_id"]))
