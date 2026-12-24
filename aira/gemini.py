from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from pathlib import Path

from google import genai
from google.genai import types

from .config import config
from .token_budget import (
    estimate_live_request_tokens, live_token_budget, usage_metrics, usage_tpm_tokens,
)
from .debug_dump import debug_dump

log = logging.getLogger("aira.gemini")
# google-genai's Live context manager otherwise waits up to 10 seconds for the
# audio playback turn to finish closing, even after generation_complete.
LIVE_CLOSE_TIMEOUT_SECONDS = 0.1


def shorten_live_close_timeout(session) -> None:
    websocket = getattr(session, "_ws", None)
    if websocket is not None:
        websocket.close_timeout = LIVE_CLOSE_TIMEOUT_SECONDS


_clients: dict[str, genai.Client] = {}
_live_clients: dict[str, genai.Client] = {}
_model_input_limits: dict[str, int] = {}
_key_state = {"gemini1": 0, "embedding2": 0}
try:
    _key_state.update(json.loads(config.key_state_file.read_text("utf-8")))
except (OSError, ValueError, TypeError):
    pass

def _save_key_state() -> None:
    config.key_state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = config.key_state_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(_key_state, indent=2) + "\n", encoding="utf-8")
    tmp.replace(config.key_state_file)


def _status(error: BaseException) -> int | None:
    for key in ("status_code", "status", "code"):
        value = getattr(error, key, None)
        if isinstance(value, int):
            return value
    response = getattr(error, "response", None)
    return getattr(response, "status_code", None)


def _keys(stage: str) -> list[str]:
    if stage == "gemini1":
        return config.gemini1_keys or config.gemini_keys
    if stage == "embedding2":
        return config.embedding_keys or config.gemini_keys
    raise ValueError(f"Unknown Gemini stage: {stage}")


def _key(stage: str) -> str:
    keys = _keys(stage)
    if not keys:
        raise RuntimeError("Gemini API key is missing; configure it in the /aira admin panel")
    index = int(_key_state.get(stage, 0)) % len(keys)
    return keys[index]


def _rotate(stage: str) -> None:
    _key_state[stage] = int(_key_state.get(stage, 0)) + 1
    _save_key_state()


def _client(stage: str) -> genai.Client:
    key = _key(stage)
    if key not in _clients:
        _clients[key] = genai.Client(api_key=key)
    return _clients[key]


def live_client(stage: str) -> genai.Client:
    """The Live (WebSocket) client, for a session that stays open across turns."""
    return _live_client(stage)


def _live_client(stage: str) -> genai.Client:
    """Gemini Live 3.8 is served on the v1beta Gemini API endpoint."""
    key = _key(stage)
    if key not in _live_clients:
        _live_clients[key] = genai.Client(
            api_key=key,
            http_options=types.HttpOptions(api_version="v1beta"),
        )
    return _live_clients[key]


async def _model_input_limit(client: genai.Client, model: str) -> int:
    """Read the model's real input-token limit once and cache it per process."""
    cached = _model_input_limits.get(model)
    if cached:
        return cached
    try:
        info = await client.aio.models.get(model=model)
        limit = int(getattr(info, "input_token_limit", 0) or 0)
        if limit > 0:
            _model_input_limits[model] = limit
            log.info("Gemini model context limit: model=%s input=%s output=%s",
                     model, limit, getattr(info, "output_token_limit", None))
            return limit
    except Exception as exc:
        log.warning("Could not read Gemini model input-token limit: model=%s error=%s",
                    model, type(exc).__name__)
    # Safe fallback if model metadata is temporarily unavailable.
    import os
    fallback = max(4096, int(os.environ.get("AIRA_CONTEXT_INPUT_LIMIT", "32768")))
    _model_input_limits[model] = fallback
    log.warning("Using fallback context limit: model=%s input=%s", model, fallback)
    return fallback


from .gemini_parsing import (
    _extract_object,
    _salvage_reply,
    current_time_block,
    normalize_color,
    thai_timestamp,
)

def _character_image_dir(character_id: str | None) -> Path:
    # Every character uses the same directory convention: images/<character_id>/.
    return config.images_dir / (character_id or "lily")


def _image_names(character_id: str | None = None) -> list[str]:
    extensions = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
    directory = _character_image_dir(character_id)
    if not directory.is_dir():
        return []
    return sorted(
        path.name for path in directory.iterdir()
        if path.is_file() and path.suffix.lower() in extensions
    )


def _normalize_image(value: str | None, character_id: str | None = None) -> str:
    if not value or value.strip().lower() in {"none", "no_image", "null"}:
        return ""
    value = Path(value.strip()).name
    return value if value in _image_names(character_id) else ""



def _image_descriptions(character_id: str | None = None) -> dict[str, str]:
    """What the manifest says each frame shows."""
    manifest = _character_image_dir(character_id) / "manifest.json"
    if not manifest.is_file():
        return {}
    try:
        data = json.loads(manifest.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(key): str(value) for key, value in data.items()} if isinstance(data, dict) else {}


def _image_catalog_prompt(character_id: str | None = None,
                          exclude: tuple[str, ...] = ()) -> str:
    """The frames with what each one shows, minus those just used.

    A list of file names gave the model only the word in the name to choose by, so a calm reply
    kept landing on the same calm frame.
    """
    described = _image_descriptions(character_id)
    names = [name for name in _image_names(character_id) if name not in exclude]
    if not names:
        names = _image_names(character_id)
    entries = [f"- {name}: {described.get(name, '(ไม่มีคำอธิบาย)')}" for name in names]
    return "\n".join(entries) if entries else "(ไม่มีรูปภาพให้ใช้ — ส่ง none เสมอ)"


def _live_parts(input_parts: list[dict]):
    import base64
    parts = []
    for item in input_parts:
        kind = item.get("type")
        if kind == "text":
            parts.append(types.Part.from_text(text=str(item.get("text", ""))))
        elif kind == "image":
            data = item.get("data")
            if isinstance(data, str):
                data = base64.b64decode(data)
            if data:
                parts.append(types.Part.from_bytes(data=data, mime_type=item.get("mime_type") or "image/jpeg"))
    return parts


async def _create_live_response(stage: str, input_parts: list[dict], system_instruction: str,
                                response_schema: dict | None = None,
                                debug_context: dict | None = None,
                                max_output_tokens: int | None = None,
                                temperature: float | None = None,
                                model: str | None = None,
                                thinking_level: str | None = None,
                                budget=None) -> str:
    key_attempts = 0
    retry = 0
    attempt = 0
    max_keys = max(1, len(_keys(stage)))
    chosen_model = model or config.gemini1_model
    ledger = budget or live_token_budget
    if thinking_level is None and chosen_model == config.gemini1_model:
        thinking_level = config.cast_thinking_level
    content_parts = _live_parts(input_parts)
    if response_schema:
        system_instruction = "\n\n".join([
            system_instruction,
            "ส่งคำตอบเป็น JSON ที่ถูกต้องเท่านั้น ห้ามใส่ Markdown หรือข้อความนอก JSON และต้องทำตาม JSON Schema นี้:",
            json.dumps(response_schema, ensure_ascii=False, separators=(",", ":")),
        ])
    # Aira opens one Live connection per generated turn. Compression protects
    # the Live session when a large seeded context approaches the model window;
    # cross-turn resumption is intentionally not enabled here because every
    # Aira call already seeds its own authoritative transcript and memories.
    # Reusing a prior handle while resending that transcript would duplicate
    # conversation state and can corrupt character continuity.
    # The room's whole transcript is sent, so compression only ever steps in at the
    # model's own window: the cast reads exactly the messages a member reads.
    limit_probe = _live_client(stage)
    model_input_limit = await _model_input_limit(limit_probe, chosen_model)
    compression_trigger = model_input_limit
    live_config = types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        output_audio_transcription=types.AudioTranscriptionConfig(),
        system_instruction=system_instruction,
        generation_config=(types.GenerationConfig(temperature=temperature)
                           if temperature is not None else None),
        thinking_config=(types.ThinkingConfig(thinking_level=thinking_level)
                         if thinking_level else None),
        context_window_compression=types.ContextWindowCompressionConfig(
            trigger_tokens=compression_trigger,
            sliding_window=types.SlidingWindow(target_tokens=int(compression_trigger * 0.9)),
        ),
    )
    while key_attempts < max_keys:
        client = _live_client(stage)
        attempt += 1
        debug_meta = {
            "stage": stage, "model": chosen_model, "api": "live", "api_version": "v1beta",
            "response_modalities": ["AUDIO"], "output_audio_transcription": True,
            "attempt": attempt, "userId": (debug_context or {}).get("user_id"),
            "userName": (debug_context or {}).get("user_name"),
            "turnId": (debug_context or {}).get("turn_id"),
        }
        debug_dump({**debug_meta, "event": "request", "payload": {
            "system_instruction": system_instruction,
            "parts": [{"text": p.text} if p.text is not None else {"mime_type": p.inline_data.mime_type} for p in content_parts],
        }})
        # TPM is input-token throughput. Do not reserve output/thinking tokens here.
        estimate = estimate_live_request_tokens(system_instruction, content_parts, output_reserve=0)
        input_limit = await _model_input_limit(client, chosen_model)
        context_budget = max(1, int(input_limit * 0.95))
        if estimate > context_budget:
            raise ValueError(
                f"Gemini input estimate ({estimate}) exceeds the safe context budget "
                f"({context_budget}/{input_limit}); trim conversation history or attachments"
            )
        reservation = await ledger.reserve(estimate, label=stage)
        usage_tokens = None
        usage_detail = None
        try:
            output = []
            async with client.aio.live.connect(model=chosen_model, config=live_config) as session:
                shorten_live_close_timeout(session)
                await session.send_client_content(
                    turns=types.Content(role="user", parts=content_parts),
                    turn_complete=True,
                )
                async with asyncio.timeout(120):
                    async for message in session.receive():
                        metadata = getattr(message, "usage_metadata", None)
                        if metadata is not None:
                            usage_detail = usage_metrics(metadata)
                            current_input = usage_tpm_tokens(metadata)
                            if current_input is not None:
                                usage_tokens = current_input
                        server_content = getattr(message, "server_content", None)
                        if server_content:
                            transcription = getattr(server_content, "output_transcription", None)
                            transcript_text = getattr(transcription, "text", None) if transcription else None
                            if transcript_text:
                                output.append(transcript_text)
                            else:
                                model_turn = getattr(server_content, "model_turn", None)
                                for part in (getattr(model_turn, "parts", None) or []) if model_turn else []:
                                    if getattr(part, "text", None):
                                        output.append(part.text)
                        if server_content and getattr(server_content, "turn_complete", False):
                            break
            await ledger.settle(reservation, usage_tokens)
            result = "".join(output).strip()
            debug_dump({**debug_meta, "event": "response", "text": result,
                        "estimated_tokens": estimate, "usage_tokens": usage_tokens})
            usage_detail = usage_detail or {}
            log.info(
                "Gemini Live usage: stage=%s model=%s input_tpm=%s estimated_input=%s "
                "output=%s thinking=%s tool_input=%s cached=%s total=%s "
                "context_estimate=%s/%s remaining_tpm=%s/%s",
                stage, chosen_model, usage_tokens if usage_tokens is not None else "unreported",
                estimate, usage_detail.get("output", "unreported"),
                usage_detail.get("thinking", "unreported"),
                usage_detail.get("tool_input", "unreported"),
                usage_detail.get("cached", "unreported"),
                usage_detail.get("total", "unreported"), estimate, input_limit,
                ledger.available_tokens(), ledger.capacity,
            )
            if not result:
                raise RuntimeError("Gemini Live completed without a text response")
            return result
        except Exception as exc:
            status = _status(exc)
            await ledger.settle(
                reservation, 0 if status == 429 and usage_tokens is None else usage_tokens,
            )
            debug_dump({**debug_meta, "event": "error", "error": {
                "name": type(exc).__name__, "status": status, "message": str(exc),
            }})
            if status == 429 and key_attempts + 1 < max_keys:
                _rotate(stage)
                key_attempts += 1
                continue
            if status and 500 <= status <= 599 and retry < 3:
                await asyncio.sleep(0.25 * (2 ** retry) + random.random() * 0.1)
                retry += 1
                continue
            raise
    raise RuntimeError(f"All API keys rate limited for {stage}")


async def generate_text(stage: str, prompt: str, system_instruction: str,
                        media_parts: list[dict] | None = None, schema: dict | None = None,
                        debug_context: dict | None = None) -> str:
    """Run one live turn."""
    parts = [{"type": "text", "text": prompt}, *(media_parts or [])]
    return await _create_live_response(
        stage, parts, system_instruction, response_schema=schema,
        debug_context=debug_context,
    )


async def embed(text: str, task: str = "query") -> list[float]:
    if task == "query":
        prompt = f"task: search result | query: {text}"
    elif task == "document":
        prompt = f"title: none | text: {text}"
    else:
        raise ValueError(f"Unsupported embedding task: {task}")
    attempts = len(_keys("embedding2"))
    last_error = None
    for _ in range(attempts):
        client = _client("embedding2")
        try:
            result = await client.aio.models.embed_content(
                model=config.embedding_model,
                contents=prompt,
                config=types.EmbedContentConfig(output_dimensionality=config.embedding_dimension),
            )
            embeddings = getattr(result, "embeddings", None) or []
            values = getattr(embeddings[0], "values", None) if embeddings else None
            if not values:
                raise RuntimeError("Gemini Embedding returned no vector")
            return list(values)
        except Exception as exc:
            last_error = exc
            if _status(exc) != 429:
                raise
            _rotate("embedding2")
    raise RuntimeError("All Gemini Embedding API keys were rate-limited") from last_error





EMOTION_INSTRUCTION = (
    "อ่านบทพูดที่ตัวละครนี้พูดไปแล้ว ประกอบกับสถานการณ์ที่มันเกิดขึ้น แล้วเลือกภาพสีหน้า\n"
    "ที่เข้าที่สุดกับ 'สิ่งที่บทพูดนี้กำลังตอบสนอง' ไม่ใช่อารมณ์ที่คำศัพท์บอกอย่างเดียว:\n"
    "ถ้าคำพูดปลอบคนที่กำลังแย่ ภาพที่ยิ้มกว้างหรือถือไอศกรีมสนุก ๆ คือภาพที่ไม่ตรงสถานการณ์\n"
    "คำอธิบายของแต่ละภาพบอกสิ่งที่เห็นในภาพ ซึ่งอาจเป็นท่าทางหรือของในมือ ไม่ใช่ชื่ออารมณ์ — "
    "ให้อนุมานว่าภาพนั้นเข้ากับสิ่งที่บทพูดกำลังตอบสนองหรือเปล่า\n"
    "เลือกจากรายการที่ให้เท่านั้น และเลือกเฉพาะเมื่อภาพนั้นตรงกับสถานการณ์ของบทพูดนี้อย่างชัดเจนจริง ๆ เท่านั้น "
    "ถ้าไม่แน่ใจหรือเป็นบทพูดทั่วไปที่ไม่ได้เกี่ยวกับภาพไหนเป็นพิเศษ ให้ตอบ none — ปกติหลายเทิร์นจึงไม่มีภาพ\n"
    "ตอบ JSON เท่านั้น: {\"mood\": \"อารมณ์สั้น ๆ ภาษาไทย 1-3 คำ\", "
    "\"color\": \"สี HEX 6 หลักที่เข้ากับอารมณ์\", \"image\": \"ชื่อไฟล์จากรายการ หรือ none\"}\n"
)


def _pick_image(value, character_id: str | None, exclude: tuple[str, ...]) -> str:
    """The frame the model chose, or no frame at all.

    Swapping in whichever frame had gone unused longest is what put a cheerful face on a sad
    moment: the substitute was chosen for its age, not for what it shows.
    """
    chosen = _normalize_image(str(value or ""), character_id)
    return chosen if chosen and chosen not in exclude else ""


async def describe_emotion(text: str, character_id: str, model: str | None = None,
                           exclude: tuple[str, ...] = (),
                           replying_to: str = "") -> dict:
    """What a reply feels like, read off the reply itself.

    The Live model answers with speech, not with fields, so the emotion and the frame are
    chosen afterwards by a small text model from the catalogue of frames she has.
    """
    spoken = str(text or "").strip()
    if not spoken:
        return {"mood": "", "color": None, "image": ""}
    if not _image_names(character_id):
        # No frames exist yet: the image system stays off rather than spending a
        # model call choosing from an empty catalogue. Adding frames to
        # images/<character_id>/ turns it back on.
        return {"mood": "", "color": None, "image": ""}
    chosen_model = str(model or config.emotion_model or "").strip()
    if not chosen_model or "lite" in chosen_model.lower() or "flash" in chosen_model.lower():
        return {"mood": "", "color": None, "image": ""}
    catalog = _image_catalog_prompt(character_id, exclude)
    client = _live_client("gemini1")
    situation = []
    if replying_to:
        situation.append("บทพูดนี้ตอบสนองต่อ:\n" + " ".join(replying_to.split())[:600])
    prompt = "\n".join([
        EMOTION_INSTRUCTION,
        "ภาพที่ใช้ได้:\n" + catalog,
        *situation,
        "บทพูดของตัวละคร:\n" + spoken[:1500],
    ])
    try:
        response = await asyncio.wait_for(
            client.aio.models.generate_content(
                model=chosen_model,
                contents=prompt,
                config=types.GenerateContentConfig(response_mime_type="application/json")),
            timeout=20.0)
        parsed = _extract_object(response.text or "") or {}
    except Exception:
        log.warning("Emotion read failed; the character keeps its own colour", exc_info=True)
        return {"mood": "", "color": None, "image": ""}
    return {
        "mood": str(parsed.get("mood") or "").strip()[:60],
        "color": normalize_color(parsed.get("color")),
        "image": _pick_image(parsed.get("image"), character_id, exclude),
    }


def _salvage_character_reply(raw: str) -> dict | None:
    """Keep the reply text when the audio transcription stopped inside the JSON object."""
    reply = _salvage_reply(raw)
    if not reply:
        # The cut landed before any field value: the turn was plain speech, which is still
        # exactly what the character wanted to say. Anything that looks like JSON stays out.
        spoken = (raw or "").strip()
        if not spoken or "{" in spoken or "}" in spoken or len(spoken) > 400:
            return None
        log.warning("Salvaged a prose character answer: chars=%s", len(spoken))
        return {"reply": spoken, "summary": "", "memory": "", "relationship": "",
                "mood": "", "color": None, "image": ""}
    log.warning("Salvaged a truncated character answer: chars=%s raw_chars=%s", len(reply), len(raw or ""))
    return {"reply": reply, "summary": "", "memory": "", "relationship": "",
            "mood": "", "color": None, "image": ""}


def parse_character_reply(raw: str) -> dict | None:
    """The fields from the text a tool-using turn produced."""
    parsed = _extract_object(raw or "")
    if parsed is None:
        parsed = _salvage_character_reply(raw or "")
    if not parsed:
        return None
    return character_reply_fields(parsed)


def clean_reply_text(text: str) -> str:
    """Thai chat cleanup: drop ellipsis pauses and stray spaces between Thai words."""
    text = str(text or "")
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("…", "...")
    text = re.sub(r"\.{2,}", " ", text)
    text = re.sub(r"(?<=[\u0E00-\u0E7F])\s+(?=[\u0E00-\u0E7F])", "", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def character_reply_fields(parsed: dict) -> dict:
    """Turn the model's object into the fields the room stores, whoever produced it."""
    facts = []
    for item in (parsed.get("add_facts") or parsed.get("facts") or [])[:3]:
        if isinstance(item, dict):
            text = str(item.get("text") or "").strip()[:1000]
            owner = str(item.get("owner_user_id") or item.get("ownerUserId") or "").strip()
            if text and owner:
                facts.append({"text": text, "owner_user_id": owner,
                              "confirmed_by_owner": item.get("confirmed_by_owner", item.get("confirmedByOwner", False)) is True,
                              "replaces_fact": str(item.get("replaces_fact") or item.get("replacesFact") or "").strip()})
    raw_nicknames = parsed.get("add_nicknames") or parsed.get("nicknames") or []
    if isinstance(raw_nicknames, str):
        raw_nicknames = [raw_nicknames]
    nicknames = [str(item).strip()[:80] for item in raw_nicknames
                 if isinstance(item, str) and item.strip()][:8] if isinstance(raw_nicknames, list) else []
    rps = parsed.get("rps")
    return {"reply": clean_reply_text(str(parsed.get("reply") or "")),
            "reply_to": str(parsed.get("reply_to") or parsed.get("reply_to_message_id") or "").strip(),
            "summary": str(parsed.get("summary") or "").strip(),
            "memory": str(parsed.get("memory") or "").strip(),
            "relationship": str(parsed.get("relationship") or "").strip()[:1200],
            "facts": facts, "nicknames": nicknames,
            "mood": str(parsed.get("mood") or "").strip()[:60],
            "color": normalize_color(parsed.get("color")),
            # The face is not asked for here: the speaker picks it after the words exist.
            "image": "",
            "rps": rps if rps in {"rock", "paper", "scissors"} else None}
