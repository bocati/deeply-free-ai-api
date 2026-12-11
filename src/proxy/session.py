"""Per-key desktop-client session: check-in, attestation and provisioning.

The lane trusts a client by its check-in chain: a `/theos` call carrying
`X-DeepAI-Code-Proof` returns a nonce, and every following call must present a proof
minted over (nonce, sha256(body)). Without that chain a request is served unattested —
text still works, but short turns lose reasoning text and images become a 3-token
placeholder.

This module keeps one session per pooled key:

* `nonce_for` — the current check-in nonce, refreshed before it expires (600 s).
* `proof_for` — the `X-DeepAI-Code-Proof` value for one exact request body.
* `provision` — the desktop app's own startup/session handshake for one key
  (privacy preferences, usage summary, model catalogue, a check-in chain, a
  `session_turn` registration as the viewing client), followed by an attested vision
  probe that records whether the lane actually hands this client the pixels.
* `vision_status` / `set_vision_status` — the measured verdict, persisted in
  `data/key_sessions.json` so the dashboard and key ordering survive a restart.
* `establish` / `ensure_established` — replay the app's start-up handshake; the lane
  publishes reasoning text only for a key whose account completed it.
* `reasoning_capability` / `measure_reasoning` — whether this key publishes reasoning
  text, measured with an attested probe and persisted beside the vision verdict.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from src.config import Settings
from src.proxy import attest
from src.proxy.deepai_headers import build_upstream_headers, deepai_instance_id

log = logging.getLogger(__name__)

SESSION_STORE_FILE = Path(__file__).resolve().parents[2] / "data" / "key_sessions.json"

# A nonce is valid for 600 s upstream; the desktop client refreshes at *half* the
# lifetime (`markAge() < checkIn.seconds * 1000 / 2` in its own account loop), which keeps
# its chain ahead of the server's view of it. Match that cadence: a nonce that has been
# sitting for longer is treated as due for renewal.
NONCE_TTL_SECONDS = 300.0

# Check-ins run inline on chat turns, so they must be cheap: one keep-alive connection
# for the process, a short timeout, and no retry storm while the lane is unhappy.
CHECK_IN_TIMEOUT_SECONDS = 10.0
CHECK_IN_BACKOFF_SECONDS = 60.0

# The app's start-up handshake (account calls, three chained check-ins and a
# `session_turn`) is what makes the lane treat a key as the desktop client. The lane
# remembers that per key, so one success is reused for hours; the process cache only
# saves the repeated calls after a restart.
ESTABLISH_TTL_SECONDS = 6 * 3600.0

# One short chat proves whether the account really publishes reasoning text. It is
# cached in the same per-key store as the vision verdict.
REASONING_PROBE_MODEL = "deepseek-v4.1-flash"
REASONING_PROBE_TIMEOUT_SECONDS = 60.0
REASONING_PROBE_RETRY_SECONDS = 300.0
REASONING_VERDICT_TTL_SECONDS = 24 * 3600.0

USER_AGENT = "node"


@dataclass
class _Session:
    nonce: Optional[str] = None
    nonce_refreshed_at: float = 0.0
    chain_length: int = 0
    # monotonic deadline before which a refused/failed check-in is not retried
    retry_at: float = 0.0


_SESSIONS: Dict[str, _Session] = {}
# sha256(api_key)[:16] -> monotonic time the desktop handshake last succeeded.
_ESTABLISHED: Dict[str, float] = {}
# sha256(api_key)[:16] -> monotonic deadline before which a failed probe is not retried.
_REASONING_PROBE_RETRY_AT: Dict[str, float] = {}
# One lock per key: two chat turns for the same key must never check in in parallel,
# because both would chain from the same nonce and fork the lane's session.
_SESSION_LOCKS: Dict[str, threading.RLock] = {}
_LOCK = threading.Lock()
_STARTED_AT = time.monotonic()
_STORE: Optional[Dict[str, Dict[str, Any]]] = None
_HTTP: Optional[httpx.Client] = None
_SAVE_LOCK = threading.Lock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _uptime_seconds() -> int:
    return int(time.monotonic() - _STARTED_AT)


def _headers(settings: Settings, api_key: str) -> Dict[str, str]:
    headers = build_upstream_headers(
        settings.upstream.static_headers, api_key, lane=settings.lane_version
    )
    headers["Content-Type"] = "application/json"
    # The lane only runs its image pipeline for the desktop client's own user agent.
    headers["User-Agent"] = USER_AGENT
    return headers


def _base(settings: Settings) -> str:
    return settings.upstream.base_url.rstrip("/")


def _api_base(settings: Settings) -> str:
    """The control origin (account endpoints live one level above the model base)."""
    base = _base(settings)
    if base.endswith("/deepai_code"):
        return base[: -len("/deepai_code")]
    return base


# --- attestation -------------------------------------------------------------


def _http() -> httpx.Client:
    """One keep-alive client for check-ins and verification calls."""
    global _HTTP
    with _LOCK:
        if _HTTP is None:
            _HTTP = httpx.Client(
                timeout=CHECK_IN_TIMEOUT_SECONDS, follow_redirects=False
            )
        return _HTTP


def close_http() -> None:
    """Release pooled connections (shutdown, tests)."""
    global _HTTP
    with _LOCK:
        client, _HTTP = _HTTP, None
    if client is not None:
        try:
            client.close()
        except Exception:
            pass


def _session_lock(api_key: str) -> threading.RLock:
    """The per-key check-in lock (created on first use)."""
    with _LOCK:
        lock = _SESSION_LOCKS.get(api_key)
        if lock is None:
            lock = threading.RLock()
            _SESSION_LOCKS[api_key] = lock
        return lock


def _check_in(settings: Settings, api_key: str) -> Optional[str]:
    """One `/theos` call that mints the next nonce, serialised per key."""
    if not attest.available():
        return None
    with _session_lock(api_key):
        return _check_in_locked(settings, api_key)


def _check_in_locked(settings: Settings, api_key: str) -> Optional[str]:
    """The check-in body; the caller holds this key's session lock."""
    with _LOCK:
        session = _SESSIONS.setdefault(api_key, _Session())
        previous = session.nonce
    machine = build_upstream_headers(
        settings.upstream.static_headers, api_key, lane=settings.lane_version
    ).get("X-DeepAI-Code-Machine", "")
    instance = deepai_instance_id()
    version = getattr(settings, "deepai_app_version", "0.3.59")
    check_in_tag = attest.tag_for(
        {
            "n": previous or "",
            "a": hashlib.sha256(api_key.encode()).hexdigest(),
            "m": machine,
            "i": instance,
            "v": version,
        }
    )
    if check_in_tag is None:
        return None
    headers = _headers(settings, api_key)
    headers["X-DeepAI-Code-Beacon"] = f"v={version};up={_uptime_seconds()};pi=1;focus=1"
    headers["X-DeepAI-Code-Proof"] = check_in_tag
    if previous:
        headers["X-DeepAI-Code-Check-In"] = previous
    try:
        response = _http().get(f"{_base(settings)}/theos", headers=headers)
    except (httpx.HTTPError, OSError) as exc:
        log.info("Check-in failed for key %s: %s", api_key[:8], type(exc).__name__)
        _back_off(api_key)
        return None
    if response.status_code >= 400:
        log.info("Check-in refused for key %s (status %s)", api_key[:8], response.status_code)
        _back_off(api_key)
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    nonce = ((payload.get("check_in") or {}) if isinstance(payload, dict) else {}).get("nonce")
    if not isinstance(nonce, str) or not nonce:
        return None
    with _LOCK:
        session = _SESSIONS.setdefault(api_key, _Session())
        session.nonce = nonce
        session.nonce_refreshed_at = time.monotonic()
        session.chain_length += 1
    return nonce


def _back_off(api_key: str) -> None:
    """Do not hammer `/theos` from every chat turn while it is failing."""
    with _LOCK:
        _SESSIONS.setdefault(api_key, _Session()).retry_at = (
            time.monotonic() + CHECK_IN_BACKOFF_SECONDS
        )


def nonce_for(settings: Settings, api_key: str) -> Optional[str]:
    """Current check-in nonce for a key, refreshed when it is about to expire."""
    with _LOCK:
        session = _SESSIONS.get(api_key)
        if session and session.nonce and (time.monotonic() - session.nonce_refreshed_at) < NONCE_TTL_SECONDS:
            return session.nonce
        if session and time.monotonic() < session.retry_at:
            # Recently refused: answer immediately unattested instead of stalling the turn.
            return None
    # Two turns used to check in at the same time, both chaining from the same nonce;
    # the lane then saw a forked chain and dropped the attested path. Serialise per key
    # and re-read the cache, so the waiter uses the fresh nonce without a second call.
    with _session_lock(api_key):
        with _LOCK:
            session = _SESSIONS.get(api_key)
            if session and session.nonce and (time.monotonic() - session.nonce_refreshed_at) < NONCE_TTL_SECONDS:
                return session.nonce
            if session and time.monotonic() < session.retry_at:
                return None
        return _check_in_locked(settings, api_key)


# Failed handshakes are remembered briefly: without this, a key whose lane refuses
# the chain re-ran all seven calls inside every turn, serialising the pool.
_ESTABLISH_RETRY_AT: Dict[str, float] = {}
_ESTABLISH_RETRY_SECONDS = 120.0


def body_digest(body: bytes) -> str:
    """sha256 of the exact request body the proof signs; compute once per request."""
    return hashlib.sha256(body).hexdigest()


def proof_for(
    settings: Settings, api_key: str, body: bytes = b"", *, digest: Optional[str] = None
) -> Optional[str]:
    """`X-DeepAI-Code-Proof` for one exact request body, or None when unattested.

    Pass `digest` when the caller already hashed the body, so a rotation pass over
    N keys hashes it once instead of N times.
    """
    if not attest.available():
        return None
    nonce = nonce_for(settings, api_key)
    if not nonce:
        return None
    return attest.tag_for({"n": nonce, "b": digest or body_digest(body)})


def _account_urls(settings: Settings) -> Tuple[Tuple[str, str], ...]:
    """The account endpoints the desktop app touches at start-up."""
    base = _base(settings)
    api_base = base[: -len("/deepai_code")] if base.endswith("/deepai_code") else base
    return (
        ("/privacy-preferences/get", f"{api_base}/privacy-preferences/get"),
        ("/get_usage_summary", f"{api_base}/get_usage_summary"),
        ("/deepai_code/models", f"{base}/models"),
    )


def establish(settings: Settings, api_key: str) -> Dict[str, Any]:
    """Replay the desktop app's start-up handshake for one key.

    The lane publishes reasoning text (and encodes image pixels) only for a client it
    knows as the desktop app. The account calls, three chained check-ins and a
    `session_turn` are what the app does at launch, and they are what makes the lane
    treat this key's account as that client. A success is cached in-process for
    `ESTABLISH_TTL_SECONDS`; the lane itself remembers the result longer.
    """
    steps: List[Dict[str, str]] = []
    helper = attest.find_helper()
    steps.append(
        {
            "step": "attest helper",
            "status": "ok" if helper is not None else "failed",
            "detail": str(helper) if helper is not None else "not found (install Desktop app)",
        }
    )
    if helper is None:
        return {"ok": False, "steps": steps, "reason": "attest_helper_missing"}

    for path, url in _account_urls(settings):
        ok, detail = _get(settings, api_key, url)
        steps.append({"step": path, "status": "ok" if ok else "failed", "detail": detail})

    check_ins_ok = 0
    for name, detail in check_in_chain(settings, api_key, rounds=3):
        ok = not detail.startswith("failed") and "refused" not in detail
        check_ins_ok += 1 if ok else 0
        steps.append({"step": name, "status": "ok" if ok else "failed", "detail": detail})

    session_id = str(uuid.uuid4())
    turn_ok, turn_detail = _post(
        settings,
        api_key,
        "/session_turn",
        {
            "session_id": session_id,
            "user_id": f"user_{hashlib.sha256(api_key.encode()).hexdigest()[:32]}",
            "message": {
                "id": f"message:{hashlib.sha256(session_id.encode()).hexdigest()}",
                "role": "user",
                "content": "hello",
            },
        },
    )
    steps.append(
        {
            "step": "session_turn (viewing client)",
            "status": "ok" if turn_ok else "failed",
            "detail": turn_detail,
        }
    )

    # The app chains three check-ins before its session_turn; a partial chain is not
    # the state the lane remembers as the desktop client, so it must not be cached.
    ok = turn_ok and check_ins_ok == 3
    if ok:
        with _LOCK:
            _ESTABLISHED[_entry_key(api_key)] = time.monotonic()
    return {"ok": ok, "steps": steps, "session_id": session_id}


def ensure_established(settings: Settings, api_key: str) -> bool:
    """Establish this key's desktop session once per process (cached, never raises)."""
    if not getattr(settings, "reasoning_session_bootstrap", True):
        return False
    if not attest.available():
        return False
    digest = _entry_key(api_key)
    with _LOCK:
        at = _ESTABLISHED.get(digest)
        retry_at = _ESTABLISH_RETRY_AT.get(digest, 0.0)
    if at is not None and (time.monotonic() - at) < ESTABLISH_TTL_SECONDS:
        return True
    if retry_at > time.monotonic():
        # A failed handshake is remembered: without this, every turn for a key whose
        # lane refuses the chain re-ran all seven calls inside the request.
        return False
    with _session_lock(api_key):
        with _LOCK:
            at = _ESTABLISHED.get(digest)
            retry_at = _ESTABLISH_RETRY_AT.get(digest, 0.0)
        if at is not None and (time.monotonic() - at) < ESTABLISH_TTL_SECONDS:
            return True
        if retry_at > time.monotonic():
            return False
        try:
            report = establish(settings, api_key)
        except Exception as exc:  # a bootstrap must never fail a turn
            with _LOCK:
                _ESTABLISH_RETRY_AT[digest] = time.monotonic() + _ESTABLISH_RETRY_SECONDS
            log.info(
                "Desktop session bootstrap failed for key %s: %s",
                digest[:8],
                type(exc).__name__,
            )
            return False
        if not report.get("ok"):
            with _LOCK:
                _ESTABLISH_RETRY_AT[digest] = time.monotonic() + _ESTABLISH_RETRY_SECONDS
            log.info(
                "Desktop session bootstrap for key %s left the key unattested (%s)",
                digest[:8],
                report.get("reason") or "handshake incomplete",
            )
            return False
        # `establish` already cached it; repeat here so a caller that substitutes the
        # handshake (tests, a future lighter bootstrap) gets the same once-per-process
        # behaviour.
        with _LOCK:
            _ESTABLISHED[digest] = time.monotonic()
        return True


def check_in_chain(settings: Settings, api_key: str, rounds: int = 3) -> List[Tuple[str, str]]:
    """Run `rounds` chained check-ins (the app's steady state) and report each result."""
    steps: List[Tuple[str, str]] = []
    for index in range(1, rounds + 1):
        nonce = _check_in(settings, api_key)
        steps.append(
            (
                f"check-in #{index}",
                f"nonce {nonce[:8]}" if nonce else "refused",
            )
        )
        if nonce is None:
            break
    return steps


# --- provisioning ------------------------------------------------------------


def _get(settings: Settings, api_key: str, url: str, timeout: float = 20.0) -> Tuple[bool, str]:
    headers = _headers(settings, api_key)
    try:
        response = _http().get(url, headers=headers)
    except (httpx.HTTPError, OSError) as exc:
        return False, type(exc).__name__
    return response.status_code < 400, f"HTTP {response.status_code}"


def _post(settings: Settings, api_key: str, path: str, body: Dict[str, Any], timeout: float = 20.0) -> Tuple[bool, str]:
    raw = json.dumps(body, separators=(",", ":")).encode()
    headers = _headers(settings, api_key)
    proof = proof_for(settings, api_key, raw)
    if proof:
        headers["X-DeepAI-Code-Proof"] = proof
    try:
        response = _http().post(f"{_base(settings)}{path}", headers=headers, content=raw)
    except (httpx.HTTPError, OSError) as exc:
        return False, type(exc).__name__
    detail = f"HTTP {response.status_code}"
    if response.status_code in (200, 202, 204):
        return True, detail
    return False, detail


def provision(settings: Settings, api_key: str, model: Optional[str] = None) -> Dict[str, Any]:
    """Replicate the desktop app's sign-in handshake for one key, then measure vision.

    Returns a JSON-serialisable report: `steps` (what was sent and what came back),
    `vision` (True/False/None) and `checked_at`. The verdict is what the dashboard shows
    and what key ordering uses.
    """
    from src.proxy import vision  # local import: vision imports this module

    boot = establish(settings, api_key)
    steps: List[Dict[str, str]] = boot["steps"]
    if boot.get("reason") == "attest_helper_missing":
        return {
            "ok": False,
            "vision": None,
            "checked_at": _now_iso(),
            "steps": steps,
            "reason": "attest_helper_missing",
        }

    base = _base(settings)
    session_id = boot.get("session_id") or str(uuid.uuid4())
    verdict = vision.probe_capability(
        base,
        api_key,
        model or vision.DEFAULT_PROBE_MODEL,
        settings.upstream.static_headers,
        settings.lane_version,
        settings=settings,
    )
    steps.append(
        {
            "step": "vision probe",
            "status": "ok" if verdict is not None else "failed",
            "detail": {
                True: "lane encodes image pixels",
                False: "lane returns a text placeholder",
                None: "inconclusive",
            }[verdict],
        }
    )
    if verdict is not None:
        set_vision_status(api_key, verdict, check_ins=_chain_length(api_key))

    return {
        "ok": verdict is True,
        "vision": verdict,
        "checked_at": _now_iso(),
        "session_id": session_id,
        "steps": steps,
    }


# --- reasoning capability ----------------------------------------------------


def probe_reasoning(
    settings: Settings,
    api_key: str,
    model: str = REASONING_PROBE_MODEL,
) -> Optional[bool]:
    """Measure whether this key's account publishes reasoning text.

    The probe is a short reasoned chat with `reasoning_effort: high`, which is the
    desktop app's own default for its hosted DeepSeek model. A capable account returns
    `reasoning` and/or `reasoning_details`; an incapable one only counts reasoning
    tokens. Returns None when the lane refuses the probe.
    """
    if not ensure_established(settings, api_key):
        return None
    body = {
        "model": model,
        "stream": False,
        "max_tokens": 256,
        "reasoning_effort": "high",
        "messages": [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "What is 19 times 23? Think it through."},
        ],
    }
    raw = json.dumps(body, separators=(",", ":")).encode()
    headers = _headers(settings, api_key)
    proof = proof_for(settings, api_key, raw)
    if proof:
        headers["X-DeepAI-Code-Proof"] = proof
    try:
        response = httpx.post(
            f"{_base(settings)}/chat/completions",
            headers=headers,
            content=raw,
            timeout=REASONING_PROBE_TIMEOUT_SECONDS,
        )
    except (httpx.HTTPError, OSError) as exc:
        log.info("Reasoning probe failed for key %s: %s", api_key[:8], type(exc).__name__)
        return None
    if response.status_code >= 400:
        log.info("Reasoning probe refused for key %s (status %s)", api_key[:8], response.status_code)
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    from src.proxy import reasoning as reasoning_module  # local import: no cycle at load

    text = reasoning_module.message_reasoning_text(payload)
    verdict = bool(text.strip())
    set_reasoning_status(api_key, verdict, model=model)
    log.info(
        "Reasoning probe: key %s %s reasoning text (%s chars, model=%s)",
        api_key[:8],
        "publishes" if verdict else "does not publish",
        len(text),
        model,
    )
    return verdict


def reasoning_capability(
    settings: Settings,
    api_key: str,
    probe: bool = True,
) -> Optional[bool]:
    """This key's reasoning verdict: stored, hinted by vision, or measured.

    Reasoning and image pixels are both gated on the same app-account session. A key
    measured as seeing images is therefore treated as reasoning-capable without a
    second probe; the first chat that returns text records the real verdict.
    """
    stored = reasoning_status(api_key)
    if stored is not None:
        return stored
    if vision_status(api_key) is True:
        return True
    if not probe:
        return None
    with _LOCK:
        retry_at = _REASONING_PROBE_RETRY_AT.get(_entry_key(api_key), 0.0)
    if time.monotonic() < retry_at:
        return None
    verdict = probe_reasoning(settings, api_key)
    if verdict is None:
        with _LOCK:
            _REASONING_PROBE_RETRY_AT[_entry_key(api_key)] = (
                time.monotonic() + REASONING_PROBE_RETRY_SECONDS
            )
    return verdict


def _reasoning_is_stale(api_key: str, ttl_seconds: float) -> bool:
    entry = _load_store().get(_entry_key(api_key)) or {}
    if entry.get("reasoning") is None:
        return True
    if ttl_seconds <= 0:
        return False
    checked_at = entry.get("reasoning_at")
    if not isinstance(checked_at, str):
        return True
    try:
        checked = datetime.fromisoformat(checked_at).timestamp()
    except ValueError:
        return True
    return (time.time() - checked) >= ttl_seconds


def measure_reasoning(
    settings: Settings,
    keys: List[Tuple[int, str]],
    ttl_seconds: float = REASONING_VERDICT_TTL_SECONDS,
    concurrency: int = 2,
) -> Dict[str, int]:
    """Probe keys whose reasoning verdict is missing or stale (background pass).

    A newly added key, or an account that signs into the desktop app later, is
    classified before a live turn needs to wait for it. Keys whose vision verdict is
    already False are skipped: images and reasoning share the app-account gate, so a
    key that cannot see pixels cannot publish thinking either, and skipping them keeps
    the scan from forking their awakening check-in chains every start-up.
    """
    pairs = [(key_id, api_key) for key_id, api_key in keys]
    todo = [
        pair
        for pair in pairs
        if _reasoning_is_stale(pair[1], ttl_seconds)
        and vision_status(pair[1]) is not False
    ]
    summary = {
        "checked": 0,
        "capable": 0,
        "incapable": 0,
        "unknown": 0,
        "skipped": len(pairs) - len(todo),
    }
    if not todo or not attest.available():
        return summary

    def work(item: Tuple[int, str]) -> Optional[bool]:
        _key_id, api_key = item
        return probe_reasoning(settings, api_key)

    from concurrent.futures import ThreadPoolExecutor

    workers = max(1, min(int(concurrency) or 1, len(todo)))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="reasoning") as pool:
        results = list(pool.map(work, todo))
    for verdict in results:
        summary["checked"] += 1
        if verdict is None:
            summary["unknown"] += 1
        elif verdict:
            summary["capable"] += 1
        else:
            summary["incapable"] += 1
    if summary["checked"]:
        log.info(
            "Reasoning measured for %s key(s): %s publish text, %s do not, %s unknown",
            summary["checked"],
            summary["capable"],
            summary["incapable"],
            summary["unknown"],
        )
    return summary


# --- persisted verdicts ------------------------------------------------------


def _store_path() -> Path:
    return SESSION_STORE_FILE


def _load_store() -> Dict[str, Dict[str, Any]]:
    global _STORE
    with _LOCK:
        if _STORE is not None:
            return _STORE
        try:
            raw = _store_path().read_text(encoding="utf-8")
            data = json.loads(raw)
            _STORE = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            _STORE = {}
        return _STORE


def _save_store() -> None:
    # The scan and live relays write verdicts from different threads. Serialise the
    # whole operation, snapshot under the data lock, and replace atomically so a
    # concurrent insert cannot raise mid-dump and a reader never sees half a file.
    path = _store_path()
    with _SAVE_LOCK:
        with _LOCK:
            snapshot = json.dumps(_STORE or {}, indent=2, sort_keys=True) + "\n"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(snapshot, encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            log.info("Could not persist key session verdicts to %s", path)


def _chain_length(api_key: str) -> int:
    with _LOCK:
        session = _SESSIONS.get(api_key)
        return session.chain_length if session else 0


def _entry_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


def vision_entry(api_key: str) -> Dict[str, Any]:
    """The stored vision record for a key (`vision`, `checked_at`), possibly empty."""
    return dict(_load_store().get(_entry_key(api_key)) or {})


def vision_status(api_key: str) -> Optional[bool]:
    """Last measured verdict for this key, or None when it was never measured."""
    entry = _load_store().get(_entry_key(api_key)) or {}
    value = entry.get("vision")
    return value if isinstance(value, bool) else None


def set_vision_status(api_key: str, value: Optional[bool], check_ins: Optional[int] = None) -> None:
    """Record a measured verdict (and how many check-ins produced it)."""
    store = _load_store()
    with _LOCK:
        entry: Dict[str, Any] = dict(store.get(_entry_key(api_key)) or {})
        entry.update({"vision": value, "checked_at": _now_iso()})
        if check_ins is not None:
            entry["check_ins"] = check_ins
        store[_entry_key(api_key)] = entry
    _save_store()


def reasoning_status(api_key: str) -> Optional[bool]:
    """Last measured reasoning verdict for this key, or None when never measured."""
    entry = _load_store().get(_entry_key(api_key)) or {}
    value = entry.get("reasoning")
    return value if isinstance(value, bool) else None


def set_reasoning_status(api_key: str, value: bool, model: Optional[str] = None) -> None:
    """Record that this key's account does or does not publish reasoning text."""
    store = _load_store()
    with _LOCK:
        entry: Dict[str, Any] = dict(store.get(_entry_key(api_key)) or {})
        entry["reasoning"] = bool(value)
        entry["reasoning_at"] = _now_iso()
        if model:
            entry["reasoning_model"] = model
        store[_entry_key(api_key)] = entry
    _save_store()


def session_summary(api_key: str) -> Dict[str, Any]:
    """What the dashboard shows for one key: measured vision/reasoning verdicts and when."""
    entry = _load_store().get(_entry_key(api_key)) or {}
    with _LOCK:
        session = _SESSIONS.get(api_key)
        chain = session.chain_length if session else 0
    return {
        "vision": entry.get("vision"),
        "reasoning": entry.get("reasoning"),
        "reasoning_at": entry.get("reasoning_at"),
        "checked_at": entry.get("checked_at"),
        "check_ins": chain or entry.get("check_ins") or 0,
        "attested": attest.available(),
    }


def forget(api_key: str) -> None:
    """Drop every in-memory and persisted trace of one key (called when it is deleted)."""
    global _STORE
    digest = _entry_key(api_key)
    with _LOCK:
        _SESSIONS.pop(api_key, None)
        _SESSION_LOCKS.pop(api_key, None)
        _ESTABLISHED.pop(digest, None)
        _ESTABLISH_RETRY_AT.pop(digest, None)
        _REASONING_PROBE_RETRY_AT.pop(digest, None)
    store = _load_store()
    if store.pop(digest, None) is not None:
        _save_store()


def clear() -> None:
    """Forget in-memory sessions and the cached verdict copy; the file stays (tests)."""
    global _STORE
    with _LOCK:
        _SESSIONS.clear()
        _SESSION_LOCKS.clear()
        _ESTABLISHED.clear()
        _REASONING_PROBE_RETRY_AT.clear()
        _STORE = None
