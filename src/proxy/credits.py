from __future__ import annotations

import json
import logging
from typing import Any, Dict

import httpx

from src.config import Settings
from src.proxy.deepai_headers import build_upstream_headers

log = logging.getLogger(__name__)


def _extract_error_message(status: int, body_bytes: bytes) -> str:
    try:
        data = json.loads(body_bytes.decode("utf-8", errors="replace"))
    except Exception:
        text = body_bytes.decode("utf-8", errors="replace").strip()
        return text[:200] if text else f"HTTP {status}"
    if isinstance(data, dict):
        err = data.get("error") if isinstance(data.get("error"), dict) else data
        if isinstance(err, dict):
            msg = err.get("message") or err.get("detail") or err.get("error")
            code = err.get("code") or err.get("type")
            if msg and code:
                return f"{msg} ({code})"
            if msg:
                return str(msg)
        msg = data.get("message")
        if msg:
            return str(msg)
    return f"HTTP {status}"


def fetch_key_theos_credits(settings: Settings, api_key: str, timeout_s: float = 12.0) -> Dict[str, Any]:
    """Fetch Theos credits/quota info for a single upstream API key.

    Uses GET {upstream.base_url}/theos with the same static upstream headers as proxying.
    Returns a JSON-serializable dict; never includes the API key.
    """
    base = (settings.upstream.base_url or "").rstrip("/")
    url = base + "/theos"
    headers: Dict[str, str] = build_upstream_headers(
        settings.upstream.static_headers, api_key, lane=settings.lane_version
    )
    headers.setdefault("Accept", "application/json")

    timeout = httpx.Timeout(connect=5.0, read=timeout_s, write=5.0, pool=5.0)
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            resp = client.get(url, headers=headers)
            body = resp.content
            status = resp.status_code
    except httpx.RequestError as e:
        log.warning("Theos credits fetch request error: %s", type(e).__name__)
        return {"ok": False, "error": f"request_failed: {type(e).__name__}"}

    if status >= 400:
        return {"ok": False, "status": status, "error": _extract_error_message(status, body)}

    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except Exception:
        return {"ok": False, "status": status, "error": "invalid_json_response"}

    if not isinstance(data, dict):
        return {"ok": False, "status": status, "error": "unexpected_response_type"}

    # Common fields observed in reverse-engineered clients: balance, granted, refresh_at, check_in, etc.
    out: Dict[str, Any] = {"ok": True, "status": status}
    for k in ("balance", "granted", "refresh_at", "expires_at", "daily_allowance", "remaining", "used"):
        if k in data:
            out[k] = data.get(k)
    check_in = data.get("check_in")
    if isinstance(check_in, dict):
        ci = {}
        for k in ("refresh_at", "next_at", "claimed", "eligible"):
            if k in check_in:
                ci[k] = check_in.get(k)
        if ci:
            out["check_in"] = ci
    # If nothing recognizable extracted, include raw keys summary minimally
    if len(out) <= 2:
        out["raw"] = data
    return out
