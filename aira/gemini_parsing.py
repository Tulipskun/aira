from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .config import config
from .store import utc_now

NO_PAD_BEFORE = set(" *_([{<") | {chr(34), chr(39), "“", "‘", "»"}
NO_PAD_AFTER = set(" *_)]{}>.,:;!?/") | {chr(34), chr(39), "’", "”", "«"}
THAI_SCRIPT = re.compile(r"[\u0E00-\u0E7F]")

NAMED_COLORS = {
    "red": "ED4245", "blue": "3498DB", "green": "57F287", "yellow": "FEE75C",
    "pink": "E91E63", "purple": "9B59B6", "orange": "E67E22", "white": "FFFFFF",
    "black": "000000", "grey": "95A5A6", "gray": "95A5A6", "cyan": "1ABC9C",
    "teal": "11806A", "gold": "F1C40F", "navy": "34495E",
    "แดง": "ED4245", "ชมพู": "E91E63", "ม่วง": "9B59B6", "ฟ้า": "3498DB",
    "น้ำเงิน": "34495E", "เขียว": "1F8B4C", "เหลือง": "F1C40F", "ส้ม": "E67E22",
    "ขาว": "FFFFFF", "ดำ": "2C2F33", "เทา": "95A5A6", "คราม": "206694",
}


def thai_timestamp(timestamp: str | None) -> str:
    if not timestamp:
        return ""
    try:
        value = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        local = value.astimezone(ZoneInfo(config.timezone))
        return local.isoformat(timespec="seconds")
    except (ValueError, TypeError):
        return timestamp


def current_time_block() -> str:
    return f"<current_time>{thai_timestamp(utc_now())}</current_time>"


def _partner(name: str) -> str:
    clean = " ".join((name or "เพื่อน").split())[:40].strip()
    return clean or "เพื่อน"


def fill_partner(text: str, name: str | None) -> str:
    who = _partner(name or "")
    pieces = text.split("{{partner}}")
    if len(pieces) == 1:
        return text
    result = pieces[0]
    for tail in pieces[1:]:
        after = tail[0] if tail else ""
        before = result[-1] if result else ""
        if before and before not in NO_PAD_BEFORE and who[0] not in NO_PAD_AFTER:
            if not (THAI_SCRIPT.search(before) and THAI_SCRIPT.search(who[0])):
                result += " "
        result += who
        if after and who[-1] not in NO_PAD_BEFORE and after not in NO_PAD_AFTER:
            if not (THAI_SCRIPT.search(who[-1]) and THAI_SCRIPT.search(after)):
                result += " "
        result += tail
    return result


def _extract_object(raw: str) -> dict | None:
    raw = (raw or "").strip()
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw, re.I)
    sources = [fenced.group(1)] if fenced else []
    sources.append(raw)
    decoder = json.JSONDecoder()
    for source in sources:
        start = source.find("{")
        while start >= 0:
            try:
                value, _ = decoder.raw_decode(source[start:])
                if isinstance(value, dict):
                    return value
            except ValueError:
                pass
            start = source.find("{", start + 1)
    return None


def _pick(obj: dict, *keys: str):
    for key in keys:
        if key in obj and obj[key] is not None:
            return obj[key]
    return None


def _to_bool(value) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        value = value.strip().casefold()
        if value in {"true", "yes", "ya", "1", "ตกลง", "ใช่", "ครับ", "ค่ะ"}:
            return True
        if value in {"false", "no", "0", "ไม่ใช่", "ไม่", "ปฏิเสธ", "ปฎิเสธ"}:
            return False
    return None


def normalize_color(value) -> int | None:
    if isinstance(value, int) and 0 <= value <= 0xFFFFFF:
        return value
    if not isinstance(value, str):
        return None
    raw = value.strip().lower()
    if not raw:
        return None
    named = NAMED_COLORS.get(raw.lstrip("#"))
    if named:
        return int(named, 16)
    rgb = re.fullmatch(
        r"rgba?\(\s*(\d{1,3})\s*[,\s]\s*(\d{1,3})\s*[,\s]\s*(\d{1,3})(?:\s*[,/]\s*[\d.]+)?\s*\)",
        raw,
    )
    if rgb:
        channels = [int(x) for x in rgb.groups()]
        if all(0 <= x <= 255 for x in channels):
            return (channels[0] << 16) | (channels[1] << 8) | channels[2]
        return None
    raw = raw.removeprefix("#").removeprefix("0x")
    if len(raw) == 3 and all(ch in "0123456789abcdef" for ch in raw):
        raw = "".join(ch * 2 for ch in raw)
    if len(raw) == 8 and all(ch in "0123456789abcdef" for ch in raw):
        raw = raw[:6]
    if len(raw) == 6 and all(ch in "0123456789abcdef" for ch in raw):
        return int(raw, 16)
    return None


def parse_reply(raw: str) -> dict:
    parsed = _extract_object(raw)
    if not parsed:
        return {"text": (raw or "").strip(), "summary": "", "mood": "", "color": None, "rps": None, "parsed": False}
    text = _pick(parsed, "Isla", "isla", "reply", "message", "text", "response")
    summary = _pick(parsed, "summery", "summary", "recap", "note", "memory")
    mood = _pick(parsed, "mood", "emotion", "feeling", "อารมณ์")
    color = _pick(parsed, "color")
    rps = _pick(parsed, "rps", "RPS")
    raw_relationships = _pick(parsed, "character_relationships", "relationships") or []
    relationships = []
    if isinstance(raw_relationships, list):
        for item in raw_relationships[:4]:
            if not isinstance(item, dict):
                continue
            target = str(item.get("target_character_id") or item.get("targetCharacterId") or "").strip()
            relationship = str(item.get("relationship") or "").strip()
            if target and relationship:
                relationships.append({"target_character_id": target, "relationship": relationship})
    return {
        "text": str(text or "").strip(),
        "summary": str(summary or "").strip(),
        "mood": str(mood or "").strip()[:60],
        "color": normalize_color(color),
        "rps": rps if rps in {"rock", "paper", "scissors"} else None,
        "relationships": relationships,
        "next_speaker_id": str(_pick(parsed, "next_speaker_id", "nextSpeakerId") or "").strip(),
        "parsed": True,
    }


def _salvage_reply(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    match = re.search(
        r'"(?:Isla|isla|reply|message|text|response|speech)"\s*:\s*"((?:[^"\\]|\\.)*)(?:"|$)',
        text,
    )
    if match:
        try:
            return json.loads(f'"{match.group(1)}"').strip()
        except ValueError:
            return match.group(1).replace("\\n", "\n").replace('\\"', '"').strip()
    return ""
