from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional, Tuple

from src.config import (
    SWAPPABLE_403_CODE,
    SWAPPABLE_403_MESSAGE,
    SWAPPABLE_403_STATUS,
    SWAPPABLE_403_TYPE,
)

# Upstream capacity rejection: 409 {"error":{"code":"session_busy"}} + Retry-After.
# It means "no free slot right now", not a failure: the request must be retried after
# the advertised delay instead of being surfaced to the client.
SESSION_BUSY_STATUS = 409
SESSION_BUSY_CODE = "session_busy"
RETRY_AFTER_DEFAULT_SECONDS = 2.0
RETRY_AFTER_MAX_SECONDS = 30.0
RETRY_AFTER_MIN_SECONDS = 0.25


def _try_parse_json_bytes(data: bytes) -> Optional[Any]:
    try:
        return json.loads(data.decode("utf-8", errors="replace"))
    except Exception:
        return None


def _error_candidates(payload: Any) -> list[dict]:
    if not isinstance(payload, dict):
        return []
    candidates = [payload]
    err = payload.get("error")
    if isinstance(err, dict):
        candidates.append(err)
    return candidates


def is_swappable_403(status_code: int, body_bytes: bytes) -> bool:
    """Return True when the error indicates credits/quota exhaustion and another key should be tried.

    Includes the exact DeepAI machine_required 403 and common "not enough credits/quota" signals.
    Deterministic only: caller must try keys in DB order.
    """
    payload = _try_parse_json_bytes(body_bytes)
    candidates = _error_candidates(payload)

    # Exact known DeepAI case
    if status_code == SWAPPABLE_403_STATUS:
        for obj in candidates:
            if (
                obj.get("code") == SWAPPABLE_403_CODE
                and obj.get("type") == SWAPPABLE_403_TYPE
                and obj.get("message") == SWAPPABLE_403_MESSAGE
            ):
                return True

    # Generic credit/quota exhaustion signals
    if status_code not in {402, 403, 429}:
        return False

    hay_parts: list[str] = []
    for obj in candidates:
        for key in ("code", "type", "message", "detail", "error"):
            val = obj.get(key)
            if isinstance(val, str):
                hay_parts.append(val)
    if not hay_parts and isinstance(payload, str):
        hay_parts.append(payload)
    if not hay_parts:
        hay_parts.append(body_bytes.decode("utf-8", errors="replace"))

    hay = " ".join(hay_parts).lower()
    # Balance-specific only. A generic `429 rate limit exceeded` is capacity, not
    # quota: matching it here sent the turn through every key in the pool before
    # returning the same 429, and did it again on the next request.
    markers = (
        "insufficient",
        "not enough credits",
        "out of credits",
        "no credits",
        "quota",
        "balance",
        "theos",
        "machine_required",
        "daily limit",
    )
    return any(m in hay for m in markers)


def is_capacity_busy(status_code: int, body_bytes: bytes) -> bool:
    """Return True for the upstream 409 session_busy capacity rejection."""
    if status_code != SESSION_BUSY_STATUS:
        return False
    payload = _try_parse_json_bytes(body_bytes)
    for obj in _error_candidates(payload):
        if obj.get("code") == SESSION_BUSY_CODE or obj.get("type") == SESSION_BUSY_CODE:
            return True
    return False


def _raw_retry_after(headers: Any) -> Optional[str]:
    if headers is None:
        return None
    try:
        raw = headers.get("retry-after")
    except Exception:
        raw = None
    if raw is not None:
        return str(raw)
    try:
        for k, v in headers.items():
            if str(k).lower() == "retry-after":
                return str(v)
    except Exception:
        pass
    return None


def retry_after_seconds(
    headers: Any = None,
    default: float = RETRY_AFTER_DEFAULT_SECONDS,
    cap: float = RETRY_AFTER_MAX_SECONDS,
    minimum: float = RETRY_AFTER_MIN_SECONDS,
) -> float:
    """Delay to wait before retrying, taken from Retry-After (seconds or HTTP date)."""
    raw = _raw_retry_after(headers)
    seconds: Optional[float] = None
    if raw is not None and raw.strip():
        raw = raw.strip()
        try:
            seconds = float(raw)
        except ValueError:
            try:
                seconds = parsedate_to_datetime(raw).timestamp() - time.time()
            except Exception:
                seconds = None
    if seconds is None:
        seconds = default
    return max(minimum, min(cap, seconds))


_ISO_DT_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})"
)


def quota_refresh_at_epoch(body_bytes: bytes) -> Optional[float]:
    """Extract an authoritative quota refresh timestamp from an upstream error body.

    DeepAI returns refresh times in theos_insufficient / machine_bound messages, e.g.
    "... wait for your Theos to refresh at 2026-11-24T08:11:20+00:00." The proxy uses
    this only as a deterministic skip-until hint for that key (no heuristics).
    """
    payload = _try_parse_json_bytes(body_bytes)
    texts: list[str] = []
    for obj in _error_candidates(payload):
        for key in ("message", "detail", "refresh_at", "refreshAt"):
            val = obj.get(key)
            if isinstance(val, str):
                texts.append(val)
    if not texts:
        texts.append(body_bytes.decode("utf-8", errors="replace"))

    for text in texts:
        m = _ISO_DT_RE.search(text)
        if not m:
            continue
        raw = m.group(0).replace("Z", "+00:00")
        # Normalize +0000 to +00:00 for fromisoformat.
        if re.search(r"[+-]\d{4}$", raw):
            raw = raw[:-2] + ":" + raw[-2:]
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def upstream_error_summary(body_bytes: bytes, limit: int = 240) -> str:
    """Human-readable "code: message" for an upstream error body (no secrets in these)."""
    payload = _try_parse_json_bytes(body_bytes)
    for obj in _error_candidates(payload):
        message = obj.get("message") or obj.get("detail")
        code = obj.get("code") or obj.get("type")
        if message or code:
            text = f"{code}: {message}" if code and message else str(code or message)
            return text[:limit]
    return body_bytes.decode("utf-8", errors="replace").strip()[:limit]


def _dump_error(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()


def _text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _complete_error_object(value: object, fallback: dict | None = None) -> dict:
    """Fill the fields OpenAI clients read, keeping any upstream extras."""
    obj = value if isinstance(value, dict) else {}
    base = fallback or {}
    message = (
        _text(obj.get("message"))
        or _text(obj.get("detail"))
        or _text(base.get("message"))
        or _text(base.get("detail"))
    )
    error_type = _text(obj.get("type")) or _text(base.get("type")) or "upstream_error"
    code = _text(obj.get("code")) or _text(base.get("code")) or error_type
    return {
        **obj,
        "message": message or "Upstream error",
        "type": error_type,
        "code": code,
    }


def openai_error_body(body_bytes: bytes) -> Tuple[bytes, bool]:
    """Return a complete OpenAI error body and whether it was rewritten.

    OpenAI clients read `{"error": {"message", "type", "code"}}`. A complete body is
    passed through byte-identical; anything else is completed from `detail`/`message`
    or wrapped, so `error.message` is never missing.
    """
    payload = _try_parse_json_bytes(body_bytes)
    if isinstance(payload, dict):
        error = payload.get("error")
        if (
            isinstance(error, dict)
            and _text(error.get("message"))
            and _text(error.get("type"))
            and "code" in error
            and (error.get("code") is None or _text(error.get("code")))
        ):
            return body_bytes, False
        if isinstance(error, str):
            error = {"message": error, "type": "upstream_error", "code": "upstream_error"}
        elif not isinstance(error, dict):
            error = _complete_error_object(payload)
        else:
            error = _complete_error_object(error, payload)
        return _dump_error({"error": error}), True

    if isinstance(payload, str):
        message = payload.strip()
    elif payload is not None:
        message = json.dumps(payload, ensure_ascii=False)
    else:
        message = body_bytes.decode("utf-8", errors="replace").strip()
    if not message:
        return body_bytes, False
    wrapped = {
        "error": {"message": message, "type": "upstream_error", "code": "upstream_error"}
    }
    return _dump_error(wrapped), True


def build_exhausted_keys_error(attempted: int) -> Tuple[int, dict]:
    return 503, {
        "error": {
            "message": "Deeply free AI API: all configured API keys are unavailable (credits/quota exhausted).",
            "type": "all_keys_unavailable",
            "code": "all_keys_unavailable",
            "attempted_keys": attempted,
        }
    }


def build_no_keys_error() -> Tuple[int, dict]:
    return 503, {
        "error": {
            "message": "Deeply free AI API: no enabled API keys configured. Add keys via the dashboard.",
            "type": "no_api_keys_configured",
            "code": "no_api_keys_configured",
        }
    }
