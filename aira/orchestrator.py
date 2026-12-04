from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import gemini
from .characters import load_character_prompt
from .config import config
from .store import store

log = logging.getLogger("aira.orchestrator")

ORCHESTRATOR_SCHEMA = {
    "type": "object",
    "properties": {
        "speaker_id": {"type": "string", "description": "ตัวละครหนึ่งคนที่ควรพูดต่อ หรือสตริงว่างเมื่อควรจบบทสนทนา"},
        "reason": {"type": "string"},
    },
    "required": ["speaker_id", "reason"],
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


SCENE_SCHEMA = {
    "type": "object",
    "properties": {
        "speaker_id": {"type": "string", "description": "ตัวละครที่จะพูดเปิดฉาก"},
        "topic": {"type": "string", "description": "เรื่องที่ฉากนี้จะพูดถึง"},
        "tone": {"type": "string", "description": "อารมณ์ของฉาก เช่น ขบขัน อบอุ่น ตื่นเต้น"},
        "beats": {
            "type": "array",
            "items": {"type": "string"},
            "description": "ลำดับเหตุการณ์ในฉาก 2-4 ข้อ ว่าใครจะทำหรือเสนออะไรก่อนหลัง",
        },
    },
    "required": ["speaker_id", "topic", "tone", "beats"],
}

SCENE_INSTRUCTION = """คุณคือนักเขียนบทของห้อง Discord ที่มีตัวละคร AI หลายคนและมนุษย์ที่แวะมาคุย
ห้องเงียบมานาน และถึงเวลาที่ตัวละครจะเริ่มฉากใหม่กันเอง

ห้องนี้ดำเนินชีวิตต่อเนื่อง ไม่ใช่เริ่มวันใหม่ทุกครั้งที่เงียบ
- ถ้าวันนี้มีฉากมาแล้วในรายการ scenes_today ให้เล่นต่อจากชีวิตของห้องวันนี้
  ห้ามทักทายซ้ำ ห้ามเริ่มบทสนทนาด้วยการทักทายถ้าวันนี้ทักไปแล้ว
- recent_topics บอกว่าห้องเคยเล่นเรื่องอะไรไปแล้วและนานแค่ไหน: ยิ่ง hours_ago น้อยยิ่งซ้ำง่าย
  ให้น้ำหนักความใหม่เอง — เรื่องที่เพิ่งเล่นเมื่อไม่กี่ชั่วโมงควรห่างออกไปมากกว่าเรื่องของเมื่อวาน
  ไม่มีรายการต้องห้ามตายตัว ให้ตัดสินจากน้ำหนักนั้น
- เรื่องที่เคยจบแล้ว (เช่น ชงชาให้กันแล้ว) ให้ถือว่าจบแล้ว ไม่ต้องรื้อกลับมา
- beats ที่เอ่ยถึงตัวละครอื่น ให้สะกดชื่อตาม address ของคนนั้น (family_name/given_name/nickname)
  เลือกรูปที่ตรงกับความสนิทของคู่นั้นตามธรรมเนียมญี่ปุ่น ห้ามเขียนชื่อใหม่เอง
- aliases มีไว้ให้รู้ว่าข้อความพูดถึงใครเท่านั้น ไม่ใช่ชื่อที่ room เรียก ห้ามหยิบมาใช้ในบท

หน้าที่ของคุณคือแต่งโครงเรื่องของฉากนี้ ไม่ใช่เขียนบทพูด:
- เลือกเรื่องที่เข้ากับเวลาของวัน บุคลิก ความสัมพันธ์ และสิ่งที่ตัวละครรู้หรือจำได้
- ให้ฉากมีเหตุผลให้ตัวละครได้คุยกันจริง เช่น ความเห็นต่าง การชวนทำอะไร การเล่าเรื่องที่เพิ่งเจอ
- ต้องเป็นเรื่องที่เดินต่อได้จริง ไม่ใช่การชื่นชมกันไปมา
- beats คือลำดับเหตุการณ์สั้น ๆ ว่าใครเสนอหรือทำอะไรก่อนหลัง 2-4 ข้อ
- ไม่ต้องกำหนดว่าตัวละครจะพูดคำไหน: นั่นเป็นงานของตัวละคร
- ห้ามเขียนบทสนทนา ห้ามยกคำพูดของมนุษย์หรือตัวละครขึ้นมาใหม่

ต้องแต่งฉากให้เล่นได้เสมอ: speaker_id ต้องเป็นหนึ่งในตัวละครในรายชื่อ ห้ามเว้นว่าง

ตอบ JSON ตาม schema เท่านั้น"""


def _today() -> str:
    return datetime.now(ZoneInfo(config.timezone)).date().isoformat()


def _topic_recency(scenes: list[dict] | None) -> list[dict]:
    """Each topic the room has staged, with its age in hours, newest first.

    The age is the whole point: a topic used an hour ago is stale in a way one from yesterday is
    not, and the playwright can weigh that itself instead of being given a list of forbidden words.
    """
    now = datetime.now(timezone.utc)
    state = []
    for scene in scenes or []:
        topic = " ".join(str(scene.get("topic") or "").split())
        if not topic:
            continue
        hours = None
        try:
            moment = datetime.fromisoformat(str(scene.get("created_at") or "").replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            hours = round((now - moment).total_seconds() / 3600, 1)
        except ValueError:
            pass
        state.append({"topic": topic[:160], "speaker_id": str(scene.get("speaker_id") or ""),
                      "hours_ago": hours})
    return state


def _scene_state(characters: Iterable, history: list[dict], by_id: dict, quiet_minutes: float,
                 part_of_day: str, scenes_today: list[dict] | None = None) -> dict:
    return {
        "quiet_minutes": round(float(quiet_minutes), 1),
        "part_of_day": part_of_day,
        "scenes_today": [
            {"topic": str(scene.get("topic") or ""),
             "speaker_id": str(scene.get("speaker_id") or "")}
            for scene in (scenes_today or [])
        ],
        "characters": [
            {
                "id": str(item.id),
                "name": str(item.name),
                "role": str(getattr(item, "role", "") or ""),
            # The play mentions people by the name the room may actually say.
            "address": {
                "family_name": str(getattr(item, "family_name", "") or ""),
                "given_name": str(getattr(item, "given_name", "") or ""),
                "nickname": str(getattr(item, "nickname", "") or ""),
            },
                "personality": load_character_prompt(item),
                "character_relationships": store.get_character_pair_relationships(str(item.id)),
            }
            for item in characters
        ],
        "transcript": _transcript(history, by_id),
    }


async def orchestrate_scene(characters: Iterable, history: list[dict], *, quiet_minutes: float,
                            part_of_day: str, scenes_today: list[dict] | None = None,
                            superseded=None) -> dict:
    """The playwright's part: invent the scene, never the lines."""
    cast = list(characters)
    by_id = {str(item.id): item for item in cast}
    if not cast:
        raise RuntimeError("There is no character to play a scene")
    state = _scene_state(cast, history, by_id, quiet_minutes, part_of_day, scenes_today)
    schema = {
        **SCENE_SCHEMA,
        "properties": {
            **SCENE_SCHEMA["properties"],
            "speaker_id": {
                **SCENE_SCHEMA["properties"]["speaker_id"],
                "enum": list(by_id),
            },
        },
    }
    result = await gemini.generate_json(
        "gemini1",
        "สถานะห้องก่อนเริ่มฉาก:\n"
        + json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        + "\nแต่งฉากถัดไปของห้องนี้",
        SCENE_INSTRUCTION,
        schema=schema,
        debug_context={"turn_id": "orchestrator:scene", "user_id": "", "user_name": "ห้องแชท"},
        retry_guard=superseded,
    )
    if not isinstance(result, dict):
        raise RuntimeError("The playwright returned no scene")
    speaker_id = str(result.get("speaker_id") or "").strip()
    speaker = by_id.get(speaker_id)
    if speaker is None:
        log.error("The playwright chose an unknown speaker: %s", speaker_id)
        raise RuntimeError("The playwright chose a speaker who is not in the cast")
    beats = [str(beat).strip() for beat in (result.get("beats") or []) if str(beat).strip()]
    scene = {
        "topic": str(result.get("topic") or "").strip(),
        "tone": str(result.get("tone") or "").strip(),
        "beats": beats,
    }
    log.info("Playwright wrote a scene: speaker=%s topic=%s beats=%s",
             speaker_id, scene["topic"][:80], len(beats))
    return {"speaker": speaker, "scene": scene}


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
    superseded=None,
    session_key: str = "",
    scenes_today: list[dict] | None = None,
) -> dict:
    """AI owns every conversational speaker decision; local code only validates the cast ID."""
    cast = list(characters)
    by_id = {str(item.id): item for item in cast}
    if not cast:
        return {"speaker": None, "reason": "ไม่มีตัวละครที่เปิดใช้งาน"}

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
        "incoming": {
            "user": str((incoming or {}).get("user") or ""),
            "text": str((incoming or {}).get("text") or ""),
            "is_bot": bool((incoming or {}).get("is_bot")),
            "ambient": bool((incoming or {}).get("ambient")),
            "media_summary": str((incoming or {}).get("media_summary") or ""),
            "reply_to_message_id": str((incoming or {}).get("reply_to_message_id") or ""),
            "speakers": list((incoming or {}).get("speakers") or []),
        } if incoming else None,
        "recent_topics": _topic_recency(
            scenes_today if scenes_today is not None
            else store.scenes_today(session_key, _today()) if session_key else None),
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
        return {"speaker": None, "reason": "orchestrator returned an unknown speaker"}

    decision = {
        "speaker": speaker,
        "reason": str(result.get("reason") or "").strip(),
    }
    log.info("AI conversation orchestration: mode=%s speaker=%s previous=%s reason=%s",
             mode, speaker_id or "none", previous_speaker_id, decision["reason"][:180])
    return decision
