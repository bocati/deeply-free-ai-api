"""Which pooled keys actually receive image pixels.

The lane does not encode an attached image for every caller. Given the same model, the
same canonical `image_url` body and the same account, a request either pays for the
pixels (a 640x200 PNG costs ~200 extra prompt tokens and the model reads the digits) or
it pays 3 tokens for a text placeholder and the model answers that it cannot see the
image. The prerequisites are `User-Agent: node`, a system message on image turns (see
:mod:`src.proxy.deepai_headers` and :mod:`src.proxy.normalize`) and a checked-in, attested
client session (:mod:`src.proxy.session`); even with all three the lane decides per
account, so whether the pixels arrive has to be measured per key rather than assumed.

Measuring is cheap and exact: send the same tiny chat twice, once without and once with
an image, and compare `usage.prompt_tokens`. A key that sees the image pays for it
(tens of tokens and up); one that does not pays 3. The probe carries the check-in proof
when a helper is available — an unattested probe measures the anonymous path and would
report every key as blind.

This module only *orders* keys — a request with images tries the keys known to see
images first, then everything else in DB order. Without a known vision key the order is
untouched, so nothing changes for text-only pools. A verdict stored by the dashboard's
Provision button (or a previous probe) is used as-is; unknown keys are measured once per
process.

The probe replicates the desktop client's shape, since the answer only shows when the
request looks like one: `User-Agent: node`, a system message and the proof tag.
"""

from __future__ import annotations

import base64
import json
import logging
import struct
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

import httpx

from src.proxy import session
from src.proxy.deepai_headers import build_upstream_headers

log = logging.getLogger(__name__)

# The probe image is 320x160: big enough that a vision-capable account reports tens
# of image tokens, small enough to cost nothing on the pool.
_PROBE_IMAGE_WIDTH = 320
_PROBE_IMAGE_HEIGHT = 160

# A blind account charges ~3 prompt tokens for an image part (a placeholder); a
# seeing account charges by area. Anything above this is pixels, not a placeholder.
VISION_TOKEN_MIN_DELTA = 25

_PROBE_TEXT = "Reply with the single word: ok"
# The desktop client's hosted model: cheap and available to every account.
DEFAULT_PROBE_MODEL = "deepseek-v4.1-flash"
# Vision accounts refuse image turns without a system message, so the probe carries one.
_PROBE_SYSTEM = "You are a helpful assistant."

# api_key -> True when the account sees images, False when it does not.
_VISION_CACHE: Dict[str, bool] = {}
# api_key -> monotonic deadline before which an inconclusive probe is not repeated.
_PROBE_RETRY_AT: Dict[str, float] = {}
_CACHE_LOCK = threading.Lock()

# A probe costs two tiny requests (plus a check-in), so a request never sweeps the whole
# pool: it measures at most this many unknown keys and leaves the rest for later turns.
PROBE_KEYS_PER_REQUEST = 4
# An inconclusive probe (refusal, capacity, timeout) is not repeated for this long.
PROBE_RETRY_SECONDS = 300.0

# Two tiny probes per key: short timeouts keep a slow lane from stalling a live turn.
PROBE_TIMEOUT_SECONDS = 10.0


def _tiny_png() -> bytes:
    """A deterministic grey checkerboard PNG, encoded without external deps."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    raw = b""
    for y in range(_PROBE_IMAGE_HEIGHT):
        row = b"\x00"  # filter: none
        for x in range(_PROBE_IMAGE_WIDTH):
            value = 0x60 if ((x // 16) + (y // 16)) % 2 else 0xC8
            row += bytes((value, value, value))
        raw += row

    header = struct.pack(
        ">IIBBBBB", _PROBE_IMAGE_WIDTH, _PROBE_IMAGE_HEIGHT, 8, 2, 0, 0, 0
    )
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


_PROBE_DATA_URL = "data:image/png;base64," + base64.b64encode(_tiny_png()).decode()


def body_has_images(body: bytes, payload: Optional[dict] = None) -> bool:
    """True when a normalized chat body still carries an image part.

    `payload` lets a caller that already parsed the body reuse its tree instead of
    decoding the same bytes again.
    """
    if payload is None:
        try:
            payload = json.loads(body.decode("utf-8", errors="replace") or "{}")
        except Exception:
            return False
    if not isinstance(payload, dict):
        return False
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return False
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") in {
                "image_url",
                "image",
                "input_image",
                "image_base64",
            }:
                return True
    return False


def body_model(body: bytes, payload: Optional[dict] = None) -> Optional[str]:
    """The `model` field of a chat body, reusing `payload` when the caller has it."""
    if payload is None:
        try:
            payload = json.loads(body.decode("utf-8", errors="replace") or "{}")
        except Exception:
            return None
    if not isinstance(payload, dict):
        return None
    model = payload.get("model")
    return model if isinstance(model, str) and model else None


def forget(key: str) -> None:
    with _CACHE_LOCK:
        _VISION_CACHE.pop(key, None)
        _PROBE_RETRY_AT.pop(key, None)


def clear_cache() -> None:
    """Reset probed capabilities (used by tests)."""
    with _CACHE_LOCK:
        _VISION_CACHE.clear()
        _PROBE_RETRY_AT.clear()


def cached_capability(key: str) -> Optional[bool]:
    with _CACHE_LOCK:
        return _VISION_CACHE.get(key)


def _prompt_tokens(
    client: httpx.Client,
    url: str,
    headers: Dict[str, str],
    model: str,
    with_image: bool,
    api_key: str = "",
    settings=None,
) -> Optional[int]:
    content: List[Dict[str, Any]] = [{"type": "text", "text": _PROBE_TEXT}]
    if with_image:
        content.append({"type": "image_url", "image_url": {"url": _PROBE_DATA_URL}})
    body = {
        "model": model,
        "stream": False,
        "max_tokens": 1,
        "messages": [
            {"role": "system", "content": _PROBE_SYSTEM},
            {"role": "user", "content": content},
        ],
    }
    if settings is not None and api_key:
        # A probe that is not attested measures the anonymous path, which never sees
        # pixels — it would report every key as blind.
        raw = json.dumps(body, separators=(",", ":")).encode()
        proof = session.proof_for(settings, api_key, raw)
        if proof:
            headers = {**headers, "X-DeepAI-Code-Proof": proof}
        response = client.post(url, headers=headers, content=raw)
    else:
        response = client.post(url, headers=headers, json=body)
    if response.status_code >= 400:
        return None
    try:
        payload = response.json()
    except Exception:
        return None
    usage = payload.get("usage") or {}
    value = usage.get("prompt_tokens")
    return int(value) if isinstance(value, (int, float)) else None


def probe_capability(
    base_url: str,
    api_key: str,
    model: str,
    static_headers: Optional[Dict[str, str]] = None,
    lane: str = "",
    timeout: float = PROBE_TIMEOUT_SECONDS,
    settings=None,
) -> Optional[bool]:
    """Measure whether this key's client session receives image pixels.

    Returns None when the probes cannot answer (upstream refused them), which leaves
    the key where the database put it.
    """
    url = base_url.rstrip("/") + "/chat/completions"
    headers = build_upstream_headers(static_headers or {}, api_key, lane=lane) if lane else (
        build_upstream_headers(static_headers or {}, api_key)
    )
    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            # Both probes at once: the measurement is two round trips that do not depend
            # on each other, and this one runs on the background timer as well as lazily.
            with ThreadPoolExecutor(max_workers=2) as pool:
                plain_call = pool.submit(
                    _prompt_tokens, client, url, headers, model, False, api_key, settings
                )
                seeing_call = pool.submit(
                    _prompt_tokens, client, url, headers, model, True, api_key, settings
                )
                plain = plain_call.result()
                seeing = seeing_call.result()
    except (httpx.HTTPError, OSError) as exc:
        log.info("Vision probe failed for key %s: %s", api_key[:8], type(exc).__name__)
        return None
    if plain is None or seeing is None:
        return None
    delta = seeing - plain
    capable = delta >= VISION_TOKEN_MIN_DELTA
    log.info(
        "Vision probe: key %s pays %+d prompt tokens for the probe image -> %s",
        api_key[:8],
        delta,
        "images are encoded" if capable else "images become a placeholder",
    )
    with _CACHE_LOCK:
        _VISION_CACHE[api_key] = capable
    return capable


def capability(
    base_url: str,
    api_key: str,
    model: str,
    static_headers: Optional[Dict[str, str]] = None,
    lane: str = "",
    settings=None,
    probe: bool = True,
) -> Optional[bool]:
    """This key's vision verdict: stored, cached, or measured when `probe` is allowed.

    The checks below are cheap (memory, then a small JSON store), so callers decide the
    ordering for free and only spend probes on keys that were never measured.
    """
    stored = session.vision_status(api_key)
    if stored is not None:
        return stored
    known = cached_capability(api_key)
    if known is not None:
        return known
    if not probe:
        return None
    with _CACHE_LOCK:
        retry_at = _PROBE_RETRY_AT.get(api_key, 0.0)
    if time.monotonic() < retry_at:
        return None
    verdict = probe_capability(base_url, api_key, model, static_headers, lane, settings=settings)
    if verdict is None:
        # Do not re-probe an unreachable key on every image turn.
        with _CACHE_LOCK:
            _PROBE_RETRY_AT[api_key] = time.monotonic() + PROBE_RETRY_SECONDS
        return None
    # Persist so a restart (and the dashboard) starts from what was already measured.
    session.set_vision_status(api_key, verdict)
    return verdict


def _verdict_is_stale(api_key: str, ttl_seconds: float) -> bool:
    entry = session.vision_entry(api_key)
    if entry.get("vision") is None:
        return True
    if ttl_seconds <= 0:
        return False
    checked_at = entry.get("checked_at")
    if not isinstance(checked_at, str):
        return True
    try:
        checked = datetime.fromisoformat(checked_at).timestamp()
    except ValueError:
        return True
    return (time.time() - checked) >= ttl_seconds


def measure(
    settings,
    keys: Iterable[Tuple[Any, str]],
    ttl_seconds: float = 86400.0,
    concurrency: int = 3,
    client=None,
) -> Dict[str, int]:
    """Measure keys whose vision verdict is missing or older than `ttl_seconds`.

    Runs on the background lane timer (`src/proxy/awaken.py`), so a live image turn never
    pays for a probe and a newly added key is classified before anyone sends an image.
    `keys` is `(key_id, api_key)` pairs; the return value is a small count summary.
    """
    base_url = settings.upstream.base_url
    static_headers = settings.upstream.static_headers
    lane = settings.lane_version
    model = DEFAULT_PROBE_MODEL

    pairs = [(key_id, api_key) for key_id, api_key in keys]
    todo = [pair for pair in pairs if _verdict_is_stale(pair[1], ttl_seconds)]
    summary = {
        "checked": 0,
        "capable": 0,
        "blind": 0,
        "unknown": 0,
        "skipped": len(pairs) - len(todo),
    }
    if not todo:
        return summary

    def probe(item: Tuple[Any, str]) -> Optional[bool]:
        _key_id, api_key = item
        return probe_capability(base_url, api_key, model, static_headers, lane, settings=settings)

    workers = max(1, min(int(concurrency) or 1, len(todo)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(probe, todo))
    for (key_id, api_key), verdict in zip(todo, results):
        summary["checked"] += 1
        if verdict is None:
            summary["unknown"] += 1
            continue
        summary["capable" if verdict else "blind"] += 1
        # probe_capability caches in-process; persist for the next start and the dashboard.
        session.set_vision_status(api_key, verdict)
    if summary["checked"]:
        log.info(
            "Vision measured for %s key(s): %s see images, %s do not, %s unknown",
            summary["checked"],
            summary["capable"],
            summary["blind"],
            summary["unknown"],
        )
    return summary


def order_for_vision(
    records: Iterable[Any],
    capability_of,
    max_workers: int = 8,
    probe_budget: int = PROBE_KEYS_PER_REQUEST,
) -> List[Any]:
    """Stable order with vision-capable keys first.

    `capability_of(record, probe)` must answer from memory/store when `probe` is False,
    so the first pass costs nothing. Only when no key is known to see images are up to
    `probe_budget` unmeasured keys probed (concurrently), and never the whole pool at
    once: a live turn must not wait for sixteen probes. The database order is preserved
    inside each group and returned unchanged when no key sees images.
    """
    ordered = list(records)
    if not ordered:
        return ordered

    verdicts: Dict[int, Optional[bool]] = {}
    pending: List[Any] = []
    for record in ordered:
        try:
            verdict = capability_of(record, False)
        except Exception:
            verdict = None
        if verdict is None:
            pending.append(record)
        else:
            verdicts[id(record)] = verdict

    if pending and not any(verdicts.values()) and probe_budget > 0:
        budget = pending[:probe_budget]
        with ThreadPoolExecutor(max_workers=min(max_workers, len(budget))) as pool:
            futures = {pool.submit(capability_of, record, True): record for record in budget}
            for future, record in futures.items():
                try:
                    verdicts[id(record)] = future.result()
                except Exception:  # a probe must never fail the request
                    verdicts[id(record)] = None

    if not any(verdicts.values()):
        return ordered
    seeing = [record for record in ordered if verdicts.get(id(record))]
    rest = [record for record in ordered if not verdicts.get(id(record))]
    return seeing + rest
