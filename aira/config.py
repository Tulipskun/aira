from __future__ import annotations
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
SETTINGS_PATH = ROOT / ".aira" / "settings.json"

_settings_cache: dict | None = None
_settings_seen: tuple[str, int, int] | None = None


def _settings_fingerprint() -> tuple[str, int, int] | None:
    """The file identity and its last change: a swapped file is never the same cache entry."""
    try:
        stat = SETTINGS_PATH.stat()
    except OSError:
        return None
    return (str(SETTINGS_PATH), stat.st_mtime_ns, stat.st_size)


def _load_panel_settings() -> dict:
    """Parse the settings file only after it has actually changed on disk."""
    global _settings_cache, _settings_seen
    fingerprint = _settings_fingerprint()
    if _settings_cache is not None and fingerprint == _settings_seen:
        return _settings_cache
    if fingerprint is None:
        _settings_cache, _settings_seen = {}, None
        return _settings_cache
    try:
        loaded = json.loads(SETTINGS_PATH.read_text("utf-8"))
        value = loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        value = {}
    _settings_cache, _settings_seen = value, fingerprint
    return _settings_cache


def _setting(key: str, default): return _load_panel_settings().get(key, default)
def _model_setting(key: str, default: str, legacy_defaults: tuple[str, ...]) -> str:
    value = str(_setting(key, default)).strip()
    return default if value in legacy_defaults else value
def _split_keys(value) -> list[str]:
    if isinstance(value, list): return [str(x).strip() for x in value if str(x).strip()]
    return [x.strip() for x in str(value or "").split(",") if x.strip()]
def _resolve_path(value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else (ROOT / path).resolve()
def _load_owner_id() -> str:
    try: return (ROOT / ".aira" / "owner.id").read_text("utf-8").strip()
    except OSError: return ""
def _env_keys(*names: str) -> list[str]:
    """Keys from the environment first: a secret kept out of a file cannot be read there."""
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return _split_keys(value)
    return []


def _keys_from(env_names: tuple[str, ...], setting_names: tuple[str, ...]) -> list[str]:
    from_env = _env_keys(*env_names)
    if from_env:
        return from_env
    for name in setting_names:
        value = _setting(name, [])
        if value:
            return _split_keys(value)
    return []


def _load_discord_token() -> str:
    value = os.environ.get("AIRA_DISCORD_TOKEN", "").strip()
    if value:
        return value
    try: return (ROOT / ".aira" / "discord.token").read_text("utf-8").strip()
    except OSError: return ""
@dataclass
class Config:
    discord_token: str = field(default_factory=_load_discord_token)
    owner_id: str = field(default_factory=_load_owner_id)
    chroma_collection: str = "aira_memories"
    episode_collection: str = "aira_episodes"
    response_channel_id: str = ""
    gemini_keys: list[str] = field(default_factory=lambda: _keys_from(
        ("AIRA_GEMINI_KEYS", "GEMINI_API_KEY"), ("geminiApiKeys",)))
    gemini1_keys: list[str] = field(default_factory=lambda: _keys_from(
        ("AIRA_GEMINI1_KEYS", "AIRA_GEMINI_KEYS", "GEMINI_API_KEY"),
        ("gemini1ApiKeys", "geminiApiKeys")))
    gemini2_keys: list[str] = field(default_factory=lambda: _keys_from(
        ("AIRA_GEMINI2_KEYS", "AIRA_GEMINI_KEYS", "GEMINI_API_KEY"),
        ("gemini2ApiKeys", "geminiApiKeys")))
    embedding_keys: list[str] = field(default_factory=lambda: _keys_from(
        ("AIRA_EMBEDDING_KEYS", "AIRA_GEMINI_KEYS", "GEMINI_API_KEY"),
        ("embeddingApiKeys", "geminiApiKeys")))
    gemini1_model: str = field(default_factory=lambda: _model_setting(
        "gemini1Model", "gemini-3.8-live-extended-thinking",
        ("gemini-3.1-flash-lite", "gemini-3.8-flash")))
    # The cast speaks on the thinking model, which only returns its JSON answer at
    # MEDIUM: at HIGH it finishes thinking after the turn closes and speaks prose.
    cast_thinking_level: str = field(default_factory=lambda: str(
        _setting("castThinkingLevel", "MEDIUM")))
    gemini2_model: str = field(default_factory=lambda: _model_setting("gemini2Model", "gemini-3.8-live", ("gemini-3.5-flash-lite", "gemini-3.8-flash")))
    decision_model: str = field(default_factory=lambda: str(_setting("decisionModel", "gemini-decision-1")))
    assistant_model: str = field(default_factory=lambda: str(
        _setting("assistantModel", "gemini-3.8-live")))
    # The emotion and the expression frame are read off a finished reply by a small
    # text model, because the Live model answers with speech rather than fields.
    emotion_model: str = field(default_factory=lambda: str(
        _setting("emotionModel", "gemini-3.5-flash-lite")))
    # Search runs on a model that can be given Google Search grounding.
    web_search_model: str = field(default_factory=lambda: str(
        _setting("webSearchModel", "gemini-2.5-flash-native-audio-latest")))
    embedding_model: str = field(default_factory=lambda: str(_setting("embeddingModel", "gemini-embedding-2")))
    embedding_dimension: int = field(default_factory=lambda: int(_setting("embeddingDimension", 768)))
    sqlite_path: Path = field(default_factory=lambda: _resolve_path(".aira/aira.db"))
    timezone: str = field(default_factory=lambda: str(_setting("timezone", "Asia/Bangkok")))
    health_port: int = 8091
    # Reading is level 1; file edits and task-state changes are level 2.
    # No permission level exposes a shell or arbitrary command execution.
    idle_chat: bool = field(default_factory=lambda: os.environ.get(
        "AIRA_IDLE_CHAT", "true").strip().lower() not in {"0", "false", "no"})
    permission_level: int = field(default_factory=lambda: int(
        os.environ.get("AIRA_PERMISSION_LEVEL", "3")))
    workspace_root: Path = field(default_factory=lambda: _resolve_path("workspace"))
    images_dir: Path = field(default_factory=lambda: _resolve_path("images"))
    image_base_url: str = field(default_factory=lambda: str(_setting(
        "imageBaseUrl", "https://raw.githubusercontent.com/Tulipskun/aira/main/images")).rstrip("/"))
    key_state_file: Path = field(default_factory=lambda: _resolve_path(".aira/gemini-key-state.json"))
    memory_max_results: int = field(default_factory=lambda: int(_setting("memoryMaxResults", 8)))
    memory_min_similarity: float = field(default_factory=lambda: float(_setting("memoryMinSimilarity", 0.6)))
    memory_dedupe_similarity: float = field(default_factory=lambda: float(_setting("memoryDedupeSimilarity", 0.92)))
    episode_max_results: int = field(default_factory=lambda: int(_setting("episodeMaxResults", 5)))
    episode_min_similarity: float = field(default_factory=lambda: float(_setting("episodeMinSimilarity", 0.55)))
    episode_gap_minutes: int = field(default_factory=lambda: int(_setting("episodeGapMinutes", 30)))
    debug_payload: bool = field(default_factory=lambda: bool(_setting("debugPayload", False)))
    debug_payload_file: Path = field(default_factory=lambda: _resolve_path(".aira/logs/gemini-payload.json"))
    def validate(self) -> None:
        if not self.discord_token: raise RuntimeError("Discord token is missing; start main.py and enter it in the console")
        self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        self.key_state_file.parent.mkdir(parents=True, exist_ok=True)
def load_settings() -> dict: return dict(_load_panel_settings())
def save_settings(settings: dict) -> None:
    global _settings_cache, _settings_seen
    path = SETTINGS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try: temporary.chmod(0o600)
    except OSError: pass
    temporary.replace(path)
    try: path.chmod(0o600)
    except OSError: pass
    # The bytes just written are the new truth; do not read the file back to learn them.
    _settings_cache = dict(settings)
    _settings_seen = _settings_fingerprint()

config = Config()
