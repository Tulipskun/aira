from __future__ import annotations

import json
import logging
from collections.abc import Iterable

from . import gemini
from .characters import load_character_prompt
from .store import store

log = logging.getLogger("aira.orchestrator")

ORCHESTRATOR_SCHEMA = {
    "type": "object",
    "properties": {
        "speaker_id": {"type": "string", "description": "ตัวละครหนึ่งคนที่ควรพูดต่อ หรือสตริงว่างเมื่อควรจบบทสนทนา"},
        "reason": {"type": "string"},
        "resume_context": {"type": "string", "description": "ประเด็นที่ควรพูดต่อหลังห้องเงียบ"},
    },
    "required": ["speaker_id", "reason", "resume_context"],
}

ORCHESTRATOR_INSTRUCTION = """คุณคือ Conversation Orchestrator ของห้อง Discord ที่มีมนุษย์และตัวละคร AI หลายคน
คุณไม่ใช่ตัวละคร และห้ามเขียนบทสนทนาแทนตัวละคร หน้าที่เดียวของคุณคือควบคุมวงสนทนาและเลือกผู้พูดถัดไป

ทุกครั้งต้องประเมินบทสนทนาทั้งหมดใหม่จากบริบทจริง ไม่ใช้คะแนน threshold, กฎหมุนเวียน,
ลำดับเงียบ, การสุ่ม หรือการเลือกคนสำรอง

เลือกตัวละครที่เหมาะจะพูดเพียงหนึ่งคนต่อการตัดสินใจ:
- ดูว่าใครถูกพูดด้วย ใครมีเหตุผลจะสนใจ มีความเห็น มีอารมณ์ หรือมีความสัมพันธ์กับประเด็นนั้น
- คำนึงถึงจังหวะ บทบาท บุคลิก ความสัมพันธ์ และสิ่งที่ตัวละครแต่ละคนเพิ่งพูด
- ไม่เลือกคนเพียงเพราะเงียบมานาน ไม่ต้องกระจายบทพูดให้เท่า ๆ กัน
- อย่าให้ตัวละครหลายคนพูดพร้อมกันหรือพูดซ้ำความเห็นเดิม
- ตัวละครที่เพิ่งพูดไม่ควรตอบตัวเอง ให้พิจารณาคนอื่นหรือจบบทสนทนา
- หากยังมีประเด็นที่ตัวละครควรโต้ตอบ ถามกลับ แย้ง หรือเสริม ให้เลือกผู้พูดที่เหมาะสม
- เมื่อบทสนทนาจบ ไม่มีอะไรเพิ่ม หรือการพูดต่อจะเป็นการยืดบทสนทนา ให้คืน speaker_id เป็นสตริงว่าง
- เมื่อเป็นข้อความจากมนุษย์ ให้พิจารณาความต้องการของมนุษย์เป็นสำคัญ หากเป็นคำถามหรือการชวนคุยที่ควรได้รับคำตอบ ให้เลือกคนที่เหมาะสม อย่าปล่อยเงียบเพียงเพราะไม่มีตัวละครสมัครใจ
- เมื่อเป็นการเปิดบทสนทนาหลังห้องเงียบ ให้เลือกคนเฉพาะเมื่อมีเหตุผลเป็นธรรมชาติจริง ๆ
- ห้ามสร้างบทพูด ห้ามแก้ข้อความ ห้ามตัดสินใจแทนตัวละครว่าจะพูดอย่างไร

ตอบ JSON ตาม schema เท่านั้น"""


def _transcript(history: list[dict], characters: dict[str, object]) -> str:
    lines = []
    for row in history:
        text = " ".join(str(row.get("text") or "").split())
        if not text:
            continue
        if row.get("role") == "model":
            character_id = str(row.get("character_id") or "")
            character = characters.get(character_id)
            name = getattr(character, "name", None) or str(row.get("user_name") or character_id or "ตัวละคร")
        else:
            name = str(row.get("user_name") or "ผู้ใช้")
        lines.append(f"{name}: {text}")
    return "\n".join(lines)


async def orchestrate_speaker(
    characters: Iterable,
    history: list[dict],
    *,
    mode: str,
    incoming: dict | None = None,
    previous_speaker_id: str = "",
    idle_minutes: float = 0.0,
    idle_reason: str = "",
    superseded=None,
) -> dict:
    """AI owns every conversational speaker decision; local code only validates the cast ID."""
    cast = list(characters)
    by_id = {str(item.id): item for item in cast}
    if not cast:
        return {"speaker": None, "reason": "ไม่มีตัวละครที่เปิดใช้งาน", "resume_context": ""}

    roster = [
        {
            "id": str(item.id),
            "name": str(item.name),
            "aliases": list(getattr(item, "aliases", ()) or ()),
            "role": str(getattr(item, "role", "") or ""),
            "personality": load_character_prompt(item),
            "character_relationships": store.get_character_pair_relationships(str(item.id)),
        }
        for item in cast
    ]
    state = {
        "mode": mode,
        "previous_speaker_id": previous_speaker_id,
        "idle_minutes": round(float(idle_minutes), 1),
        "idle_reason": idle_reason,
        "incoming": {
            "user": str((incoming or {}).get("user") or ""),
            "text": str((incoming or {}).get("text") or ""),
            "is_bot": bool((incoming or {}).get("is_bot")),
            "ambient": bool((incoming or {}).get("ambient")),
            "media_summary": str((incoming or {}).get("media_summary") or ""),
            "reply_to_message_id": str((incoming or {}).get("reply_to_message_id") or ""),
            "speakers": list((incoming or {}).get("speakers") or []),
        } if incoming else None,
        "characters": roster,
        "transcript": _transcript(history, by_id),
    }
    prompt = (
        "สถานะวงสนทนาและข้อมูลสำหรับตัดสินใจ:\n"
        + json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        + "\nเลือกผู้พูดถัดไปหนึ่งคน หรือคืนค่าว่างเพื่อจบ/ไม่เปิดบทสนทนา"
    )
    schema = {
        **ORCHESTRATOR_SCHEMA,
        "properties": {
            **ORCHESTRATOR_SCHEMA["properties"],
            "speaker_id": {
                **ORCHESTRATOR_SCHEMA["properties"]["speaker_id"],
                "enum": [*by_id, ""],
            },
        },
    }
    result = await gemini.generate_json(
        "gemini1", prompt, ORCHESTRATOR_INSTRUCTION,
        schema=schema,
        debug_context={
            "turn_id": f"orchestrator:{mode}",
            "user_id": str((incoming or {}).get("user_id") or ""),
            "user_name": str((incoming or {}).get("user") or ""),
        },
        retry_guard=superseded,
    )
    if not isinstance(result, dict):
        raise RuntimeError("Conversation orchestrator returned no structured decision")

    speaker_id = str(result.get("speaker_id") or "").strip()
    speaker = by_id.get(speaker_id) if speaker_id else None
    if speaker_id and speaker is None:
        log.error("Orchestrator returned an unknown speaker ID: mode=%s speaker=%s",
                  mode, speaker_id)
        return {"speaker": None, "reason": "orchestrator returned an unknown speaker", "resume_context": ""}

    decision = {
        "speaker": speaker,
        "reason": str(result.get("reason") or "").strip(),
        "resume_context": str(result.get("resume_context") or "").strip(),
    }
    log.info("AI conversation orchestration: mode=%s speaker=%s previous=%s reason=%s",
             mode, speaker_id or "none", previous_speaker_id, decision["reason"][:180])
    return decision
