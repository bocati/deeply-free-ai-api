import copy
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

from dotenv import load_dotenv

load_dotenv()

# Anchor every relative state path to the project, not to the caller's cwd.
ROOT = Path(__file__).resolve().parents[1]

PRODUCT_NAME = "Deeply free AI API"

# Built-in upstream settings, used when models.json is absent. deepaicode only.
DEFAULT_UPSTREAM_NAME = "DeepAI"
DEFAULT_UPSTREAM_BASE_URL = "https://api.deepai.org/deepai_code"

# Lane version the current desktop client presents (`X-DeepAI-Code-Theos`). The
# upstream reports the lane it expects in every `/theos` answer (`lane_version`),
# and it does not reject a stale value on chat calls, but staying current means a
# future lane gate cannot silently demote this proxy to the legacy path.
DEFAULT_LANE_VERSION = "9"

# Request image budgets, mirroring the desktop client's own limits
# (@deepseek-ai/dsh-llm-pi-ai config): a hard per-image encoded-byte cap, an
# aggregate cap for the whole request, and a retained-image count bound. Images
# beyond a budget are replaced by a short text placeholder instead of being sent,
# because one oversized image costs the whole request on some providers.
DEFAULT_REQUEST_IMAGE_MAX_BYTES = 1024 * 1024
DEFAULT_REQUEST_IMAGES_TOTAL_BYTES = 20 * 1024 * 1024
DEFAULT_REQUEST_IMAGE_MAX_COUNT = 20

# The lane's own image budget: prompt tokens grow with pixel area up to a plateau and
# stop there, so a larger image costs upload time without reaching the model. The
# plateau is arithmetic from the desktop client's tokeniser, which is shipped in the
# app bundle (`@deepseek-ai/dsh-ptc-runtime-node`): PATCH_SIZE 14, DOWNSAMPLE_RATIO 3,
# MAX_IMAGE_TOKENS 1024 — so 1024 tokens x (14*3)^2 px = 1_806_336 px. Images are
# scaled to this budget instead of being dropped; `detail: "low"` asks for the
# 512x512 copy (262_144 px) the client itself uses for the cheap path.
DEFAULT_REQUEST_IMAGE_MAX_PIXELS = 1024 * (14 * 3) ** 2
DEFAULT_REQUEST_IMAGE_LOW_DETAIL_PIXELS = 512 * 512
# An agent re-sends the whole conversation every turn, images included, and the lane
# charges each copy. Only the newest image is what the turn is about, so older copies
# are kept at the cheap budget (0 keeps every image at full size).
DEFAULT_REQUEST_IMAGE_HISTORY_PIXELS = 512 * 512

# Extracted file text is inlined into the prompt, so it is capped too. The desktop
# client caps one turn's provider input at 120_000 chars
# (`PROVIDER_SEND_TURN_MAX_INPUT_CHARS`), which is the useful upper bound here.
DEFAULT_FILE_TEXT_MAX_CHARS = 120_000

# Prepended to attested chat requests whose client sent no system message: the lane
# sends reasoning text only with one, and image turns are refused without it.
DEFAULT_IMAGE_SYSTEM_PREAMBLE = "You are a helpful assistant."

# Version the desktop client reports (`v=` in the beacon, `v` in the proof payload).
DEFAULT_APP_VERSION = "0.3.59"

# Awakening: how often the pool is re-booted (a check-in nonce lives 600 s), how many
# keys boot at once, and the stagger between starting them.
DEFAULT_AWAKEN_INTERVAL_SECONDS = 600
DEFAULT_AWAKEN_CONCURRENCY = 2
DEFAULT_AWAKEN_DELAY_MS = 250

# Models whose upstream route rejects (or silently mishandles) an assistant turn
# that has no `reasoning_content`. Mirrors the desktop client's
# REASONING_REPLAY_MODELS list; models.json may add more through the
# `requiresReasoningContentOnAssistantMessages` per-model compat flag.
DEFAULT_REASONING_REPLAY_MODELS = frozenset(
    {
        "deepseek-v4.1-flash",
        "deepseek-v4.1-flash-fast",
        "deepai-cyber",
        "mimo-2.6-flash",
        "mimo-2.6-pro",
        "glm-5.3",
        "glm-5.3-flash",
        "kimi-k3",
        "kimi-k3.1-pro",
        "minimax-m3",
        "minimax-m3.1-flash",
    }
)

SWAPPABLE_403_STATUS = 403
SWAPPABLE_403_CODE = "machine_required"
SWAPPABLE_403_TYPE = "machine_required"
SWAPPABLE_403_MESSAGE = "Free daily Theos are not available right now. Restart DeepAI Code to try again."


@dataclass
class UpstreamConfig:
    name: str
    base_url: str
    api: str
    static_headers: Dict[str, str] = field(default_factory=dict)
    compat: Dict[str, Any] = field(default_factory=dict)
    models: list = field(default_factory=list)


@dataclass
class Settings:
    db_path: Path
    host: str
    port: int
    debug: bool
    models_json_path: Path
    dashboard_token: Optional[str]
    upstream: UpstreamConfig
    # Waitress worker threads. Every SSE turn holds one for its whole duration, so this
    # is the concurrency ceiling for simultaneous streams, not a CPU thread count.
    worker_threads: int = 16
    # Hard ceiling for any request body; keeps one POST from exhausting memory.
    max_request_bytes: int = 96 * 1024 * 1024
    # Attachments older than this are swept; 0 keeps them forever.
    attachment_ttl_seconds: int = 7 * 24 * 3600
    # How long the proxy may absorb upstream 409 session_busy capacity waits
    # (Retry-After polling) before handing the busy response back to the client.
    upstream_busy_max_wait_seconds: float = 120.0
    # Lane version presented on every upstream call (see DEFAULT_LANE_VERSION).
    lane_version: str = DEFAULT_LANE_VERSION
    # Request-shaping limits applied before forwarding a chat body.
    request_image_max_bytes: int = DEFAULT_REQUEST_IMAGE_MAX_BYTES
    request_image_max_pixels: int = DEFAULT_REQUEST_IMAGE_MAX_PIXELS
    request_image_low_detail_pixels: int = DEFAULT_REQUEST_IMAGE_LOW_DETAIL_PIXELS
    request_image_history_pixels: int = DEFAULT_REQUEST_IMAGE_HISTORY_PIXELS
    request_images_total_bytes: int = DEFAULT_REQUEST_IMAGES_TOTAL_BYTES
    request_image_max_count: int = DEFAULT_REQUEST_IMAGE_MAX_COUNT
    file_text_max_chars: int = DEFAULT_FILE_TEXT_MAX_CHARS
    # Fetch remote http(s) image URLs once and inline them as data URLs. The lane
    # only ever sees `image_url` with a data URL from its own client, and a fetch
    # here also bounds the bytes we hand upstream.
    inline_remote_images: bool = True
    remote_image_timeout_seconds: float = 10.0
    # Vision reaches the model only for some accounts, so a request that carries
    # images tries the keys measured to receive pixels first (one probe per key per
    # process, cached). See src/proxy/vision.py.
    vision_key_routing: bool = True
    # The lane's image pipeline needs a system message on the request; a client that
    # sends none gets this one prepended to image turns.
    image_system_preamble: str = DEFAULT_IMAGE_SYSTEM_PREAMBLE
    # Version string the desktop client reports in its beacon and proof payloads.
    deepai_app_version: str = DEFAULT_APP_VERSION
    # Awakening lane: boot every pooled key under its own device identity, on a
    # repeating timer that starts at startup (src/proxy/awaken.py).
    awaken_enabled: bool = True
    awaken_interval_seconds: int = DEFAULT_AWAKEN_INTERVAL_SECONDS
    awaken_concurrency: int = DEFAULT_AWAKEN_CONCURRENCY
    awaken_delay_ms: int = DEFAULT_AWAKEN_DELAY_MS
    awaken_machine_style: str = "uuidv4"
    awaken_skip_models: bool = False
    # How often the background pass re-measures per-key vision (0 disables).
    vision_refresh_seconds: int = 86400
    # Where `POST /v1/files` keeps uploads so `file_id` references can be resolved.
    attachments_dir: Optional[Path] = None
    # Assistant turns on these models carry replayed reasoning text.
    replay_reasoning_models: frozenset = DEFAULT_REASONING_REPLAY_MODELS
    # Print the reasoning text the upstream returned (the response is unaffected).
    # Useful to confirm that an attested turn really carried reasoning; set
    # LOG_REASONING=false to keep it out of the server log.
    log_reasoning: bool = False
    reasoning_log_max_chars: int = 4000
    # Reasoning text is account-bound: only a key the lane knows as the desktop app
    # publishes it. Route a reasoning turn to the keys measured to publish text first,
    # in database order, and never reorder when no key is known.
    reasoning_key_routing: bool = True
    # Keep the reasoning text the lane sent for each assistant message and replay it as
    # `reasoning_content` on the next turn. Without it the lane stops reasoning for the
    # rest of a conversation (upstream measurement; unverified offline).
    reasoning_replay_cache: bool = True
    # Replay the desktop app's start-up handshake (three chained check-ins and a
    # session_turn) before an attested reasoning turn. The lane remembers the result.
    reasoning_session_bootstrap: bool = True


def _load_models_json(path: Path) -> tuple[UpstreamConfig, dict, frozenset]:
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    providers = data.get("providers") or {}
    provider = providers.get("deepai") or (next(iter(providers.values())) if providers else {})
    headers = dict(provider.get("headers") or {})
    # Runtime upstream key comes from local DB pool per-attempt
    headers.pop("Api-Key", None)
    headers.pop("Authorization", None)
    upstream = UpstreamConfig(
        name=provider.get("name", "DeepAI"),
        base_url=(provider.get("baseUrl") or "").rstrip("/"),
        api=provider.get("api", "openai-completions"),
        static_headers=headers,
        compat=provider.get("compat") or {},
        models=provider.get("models") or [],
    )
    # Per-model compat is where models.json declares the reasoning replay rule;
    # the catalogue id alone is not enough once a deployment renames entries.
    replay: set[str] = set(DEFAULT_REASONING_REPLAY_MODELS)
    for model in upstream.models:
        if not isinstance(model, dict):
            continue
        compat = model.get("compat") or {}
        model_id = model.get("id")
        if model_id and compat.get("requiresReasoningContentOnAssistantMessages") is True:
            replay.add(str(model_id))
    return upstream, data, frozenset(replay)


def _default_upstream() -> UpstreamConfig:
    """Upstream config used when models.json is not present."""
    return UpstreamConfig(
        name=DEFAULT_UPSTREAM_NAME,
        base_url=DEFAULT_UPSTREAM_BASE_URL,
        api="openai-completions",
        # Lane version and instance id are supplied by src/proxy/deepai_headers.py.
        static_headers={},
        compat={"supportsDeveloperRole": False, "sendSessionAffinityHeaders": True},
        models=[],
    )


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(float(raw)))
    except ValueError:
        return default


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def load_settings() -> Settings:
    models_path = Path(os.getenv("MODELS_JSON_PATH", "models.json"))
    if not models_path.is_absolute():
        models_path = ROOT / models_path
    replay_models = DEFAULT_REASONING_REPLAY_MODELS
    if models_path.exists():
        upstream, _raw, replay_models = _load_models_json(models_path)
        if not upstream.base_url:
            raise RuntimeError("Upstream baseUrl missing in models.json")
    else:
        # models.json is optional; the built-in defaults below are equivalent.
        upstream = _default_upstream()

    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    try:
        busy_budget = float(os.getenv("UPSTREAM_BUSY_MAX_WAIT_SECONDS", "") or 120.0)
    except ValueError:
        busy_budget = 120.0

    lane_version = (os.getenv("DEEPAI_LANE_VERSION") or DEFAULT_LANE_VERSION).strip() or DEFAULT_LANE_VERSION

    # State lives under the repository root, keyed off this file, so the server
    # behaves the same whichever directory it is started from (`.env` is already
    # resolved that way by python-dotenv).
    data_dir = ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_file = data_dir / "deeply_free_ai_api.db"

    attachments_dir = data_dir / "files"
    attachments_dir.mkdir(parents=True, exist_ok=True)

    return Settings(
        db_path=db_file,
        max_request_bytes=_env_int("MAX_REQUEST_BYTES", 96 * 1024 * 1024, minimum=1024),
        attachment_ttl_seconds=_env_int("ATTACHMENT_TTL_SECONDS", 7 * 24 * 3600, minimum=0),
        host=host,
        port=port,
        debug=os.getenv("DEBUG", "false").lower() in {"1", "true", "yes", "on"},
        models_json_path=models_path,
        dashboard_token=os.getenv("DASHBOARD_TOKEN") or None,
        upstream=upstream,
        upstream_busy_max_wait_seconds=max(0.0, busy_budget),
        lane_version=lane_version,
        request_image_max_bytes=_env_int(
            "REQUEST_IMAGE_MAX_BYTES", DEFAULT_REQUEST_IMAGE_MAX_BYTES, minimum=1024
        ),
        request_image_max_pixels=_env_int(
            "REQUEST_IMAGE_MAX_PIXELS", DEFAULT_REQUEST_IMAGE_MAX_PIXELS, minimum=0
        ),
        request_image_low_detail_pixels=_env_int(
            "REQUEST_IMAGE_LOW_DETAIL_PIXELS", DEFAULT_REQUEST_IMAGE_LOW_DETAIL_PIXELS, minimum=0
        ),
        request_image_history_pixels=_env_int(
            "REQUEST_IMAGE_HISTORY_PIXELS", DEFAULT_REQUEST_IMAGE_HISTORY_PIXELS, minimum=0
        ),
        request_images_total_bytes=_env_int(
            "REQUEST_IMAGES_TOTAL_BYTES", DEFAULT_REQUEST_IMAGES_TOTAL_BYTES, minimum=1024
        ),
        request_image_max_count=_env_int(
            "REQUEST_IMAGE_MAX_COUNT", DEFAULT_REQUEST_IMAGE_MAX_COUNT, minimum=1
        ),
        file_text_max_chars=_env_int(
            "FILE_TEXT_MAX_CHARS", DEFAULT_FILE_TEXT_MAX_CHARS, minimum=200
        ),
        inline_remote_images=_env_bool("INLINE_REMOTE_IMAGES", True),
        remote_image_timeout_seconds=_env_float("REMOTE_IMAGE_TIMEOUT_SECONDS", 10.0, minimum=1.0),
        vision_key_routing=_env_bool("VISION_KEY_ROUTING", True),
        image_system_preamble=(
            os.getenv("IMAGE_SYSTEM_PREAMBLE") or DEFAULT_IMAGE_SYSTEM_PREAMBLE
        ).strip(),
        deepai_app_version=(os.getenv("DEEPAI_APP_VERSION") or DEFAULT_APP_VERSION).strip()
        or DEFAULT_APP_VERSION,
        awaken_enabled=_env_bool("AWAKEN_ENABLED", True),
        awaken_interval_seconds=_env_int("AWAKEN_INTERVAL_SECONDS", DEFAULT_AWAKEN_INTERVAL_SECONDS),
        awaken_concurrency=_env_int("AWAKEN_CONCURRENCY", DEFAULT_AWAKEN_CONCURRENCY),
        awaken_delay_ms=_env_int("AWAKEN_DELAY_MS", DEFAULT_AWAKEN_DELAY_MS),
        awaken_machine_style=(os.getenv("AWAKEN_MACHINE_STYLE") or "uuidv4").strip().lower()
        or "uuidv4",
        awaken_skip_models=_env_bool("AWAKEN_SKIP_MODELS", False),
        vision_refresh_seconds=_env_int("VISION_REFRESH_SECONDS", 86400, minimum=0),
        attachments_dir=attachments_dir,
        replay_reasoning_models=replay_models,
        log_reasoning=_env_bool("LOG_REASONING", False),
        reasoning_log_max_chars=_env_int("REASONING_LOG_MAX_CHARS", 4000, minimum=0),
        reasoning_replay_cache=_env_bool("REASONING_REPLAY_CACHE", True),
        reasoning_key_routing=_env_bool("REASONING_KEY_ROUTING", True),
        reasoning_session_bootstrap=_env_bool("REASONING_SESSION_BOOTSTRAP", True),
        worker_threads=_env_int("WAITRESS_THREADS", 16, minimum=1),
    )
