"""The awakening lane: boot every pooled key like the desktop app does, on a timer.

Each key owns a persistent device identity (`src.keys.profiles`), so the upstream sees a
different machine per account and can grant each one its own daily allowance instead of
sharing this machine's single grant. A boot is the app's own start-up sequence, minus the
attested vision path:

    GET /deepai_code/theos      allowance, daily grant state, next check-in nonce
    GET /get_usage_summary      is_authenticated / is_pro
    GET /deepai_code/models     the metered catalogue the client refreshes

Check-in nonces are chained between boots (a nonce is valid for 600 s), which is what
`X-DeepAI-Code-Check-In` carries, and `X-DeepAI-Code-Beacon` reports how long this client
has been running.

`Awakener` owns the 24/7 timer: it boots the pool on startup, waits `interval`, boots
again, and repeats. Its state is what the dashboard counts down from.

Mirrors `api.rs` + `main.rs` of the `deepai-awakener` tool.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import httpx

from src.config import Settings
from src.proxy.deepai_headers import DEFAULT_UPSTREAM_USER_AGENT
from src.proxy import vision
from src.keys.profiles import (
    BootRecord,
    GrantRecord,
    Profile,
    ProfileStore,
    fingerprint,
    utc_day,
)

log = logging.getLogger(__name__)

MAX_SMALL_BODY = 256 * 1024
MAX_CATALOG_BODY = 4 * 1024 * 1024
# A check-in nonce lives 600 s upstream; present it only while it is still valid.
NONCE_TTL_SECONDS = 540.0

_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
# Bundled, unmetered model the desktop client filters out of its own catalogue.
_SKIP_MODELS = frozenset({"gpt-oss-120b"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_check_in_nonce(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value)


def _amount_str(value: Any) -> str:
    """The lane returns amounts as strings or bare numbers; render both the same way."""
    if isinstance(value, bool) or value is None:
        return "-"
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return f"{value:.0f}" if float(value).is_integer() else repr(float(value))
    return str(value)


def _retry_after(response: httpx.Response) -> Optional[int]:
    raw = response.headers.get("retry-after")
    if not raw:
        return None
    try:
        return min(int(float(raw.strip())), 300)
    except ValueError:
        return None


def _error_code_message(body: bytes) -> Tuple[Optional[str], Optional[str]]:
    try:
        payload = json.loads(body)
    except ValueError:
        return None, None
    if not isinstance(payload, dict):
        return None, None
    error = payload.get("error")
    code = None
    message = None
    if isinstance(error, dict):
        code = error.get("code")
        message = error.get("message")
    elif isinstance(error, str):
        message = error
    code = code or payload.get("code")
    message = message or payload.get("message")
    return (
        str(code) if isinstance(code, (str, int)) else None,
        str(message) if isinstance(message, str) else None,
    )


class LaneFailure(Exception):
    """One lane call failed; the message is what the dashboard shows for the key."""

    def __init__(self, message: str, *, status: Optional[int] = None, retryable: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable


def _read_json(client: httpx.Client, url: str, headers: Dict[str, str], cap: int) -> Dict[str, Any]:
    try:
        response = client.get(url, headers=headers)
    except (httpx.HTTPError, OSError) as exc:
        raise LaneFailure(f"transport: {type(exc).__name__}", retryable=True) from exc
    body = response.content
    if len(body) > cap:
        raise LaneFailure(f"response exceeded {cap} bytes")
    if response.status_code >= 400:
        code, message = _error_code_message(body)
        retry_after = _retry_after(response)
        detail = f"HTTP {response.status_code}"
        if code:
            detail += f" {code}"
        if message:
            detail += f": {message}"
        if retry_after is not None:
            detail += f" (retry after {retry_after}s)"
        status = response.status_code
        raise LaneFailure(
            detail,
            status=status,
            retryable=status in (408, 429) or status >= 500,
        )
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise LaneFailure(f"decode: invalid JSON ({len(body)} bytes)") from exc
    if not isinstance(payload, dict):
        raise LaneFailure("decode: expected a JSON object")
    return payload


@dataclass
class BootOutcome:
    """What one key's boot produced."""

    index: int
    key_id: Optional[int]
    key: str
    fingerprint: str
    status: str
    balance: Optional[str] = None
    granted: Optional[str] = None
    refresh_at: Optional[str] = None
    check_in_seconds: Optional[int] = None
    is_pro: Optional[bool] = None
    models: Optional[int] = None
    metered_models: Optional[int] = None
    error: Optional[str] = None

    @property
    def booted(self) -> bool:
        return self.status.startswith("booted")

    def to_dict(self) -> Dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


# --- one key -----------------------------------------------------------------


def _beacon(settings: Settings, uptime_seconds: float) -> str:
    version = getattr(settings, "deepai_app_version", "0.3.59")
    return f"v={version};up={int(uptime_seconds)};pi=1"


def _boot_headers(
    settings: Settings,
    api_key: str,
    profile: Profile,
    check_in: Optional[str] = None,
) -> Dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        # The lane only runs its client paths for the desktop user agent.
        "User-Agent": DEFAULT_UPSTREAM_USER_AGENT,
        "Api-Key": api_key,
        # This key's own device identity, not this machine's.
        "X-DeepAI-Code-Instance": profile.instance_id,
        "X-DeepAI-Code-Machine": profile.machine_digest,
    }
    lane = getattr(settings, "lane_version", "") or None
    if lane:
        headers["X-DeepAI-Code-Theos"] = str(lane)
    if check_in:
        headers["X-DeepAI-Code-Check-In"] = check_in
    for name, value in (settings.upstream.static_headers or {}).items():
        headers.setdefault(name, value)
    return headers


def _valid_nonce(profile: Profile) -> Optional[str]:
    boot = profile.last_boot
    if boot is None or not _is_check_in_nonce(boot.check_in_nonce):
        return None
    observed = boot.check_in_at
    if observed is None:
        return None
    if time.time() - observed > NONCE_TTL_SECONDS:
        return None
    return boot.check_in_nonce


def _parse_catalog(payload: Dict[str, Any]) -> Tuple[int, int]:
    """(models, metered) after the client's own validation; raises when unusable."""
    models = payload.get("models")
    if not isinstance(models, list) or not models or len(models) > 100:
        raise LaneFailure("decode: invalid model catalog size in response")
    seen: set[str] = set()
    total = 0
    metered = 0
    for entry in models:
        if not isinstance(entry, dict):
            continue
        model_id = entry.get("id")
        if not isinstance(model_id, str) or not _MODEL_ID_RE.match(model_id):
            continue
        if model_id in _SKIP_MODELS or model_id in seen:
            continue
        seen.add(model_id)
        total += 1
        if _is_metered(entry):
            metered += 1
    if total == 0:
        raise LaneFailure("decode: invalid model catalog size in response")
    return total, metered


def _is_metered(entry: Dict[str, Any]) -> bool:
    """Mirrors the client's `hasMeteredRate ?? premier`."""
    rate = entry.get("theosPerRequest")
    if rate is not None:
        text = _amount_str(rate)
        try:
            return float(text) > 0.0
        except ValueError:
            return False
    if entry.get("theosPerSecond") is not None:
        return True
    return bool(entry.get("premier"))


def boot_key(
    settings: Settings,
    api_key: str,
    profiles: ProfileStore,
    *,
    client: httpx.Client,
    index: int = 0,
    key_id_value: Optional[int] = None,
    uptime_seconds: float = 0.0,
    skip_models: bool = False,
    style: Optional[str] = None,
) -> BootOutcome:
    """Boot one key under its own device identity and persist what the lane answered."""
    profile = profiles.ensure(api_key, style)

    outcome = BootOutcome(
        index=index,
        key_id=key_id_value,
        key=fingerprint(api_key)[:12],
        fingerprint=fingerprint(api_key),
        status="",
    )

    base = settings.upstream.base_url.rstrip("/")
    origin = base[: -len("/deepai_code")] if base.endswith("/deepai_code") else base
    beacon = _beacon(settings, uptime_seconds)
    check_in = _valid_nonce(profile)
    headers = _boot_headers(settings, api_key, profile, check_in)
    headers["X-DeepAI-Code-Beacon"] = beacon

    try:
        theos = _read_json(client, f"{base}/theos", headers, MAX_SMALL_BODY)
    except LaneFailure as failure:
        outcome.status = "failed (retryable)" if failure.retryable else "failed"
        outcome.error = str(failure)
        profiles.record_error(api_key, outcome.error)
        return outcome

    check_in_block = theos.get("check_in")
    nonce = check_in_block.get("nonce") if isinstance(check_in_block, dict) else None
    seconds = check_in_block.get("seconds") if isinstance(check_in_block, dict) else None
    if nonce is not None and not _is_check_in_nonce(nonce):
        nonce = None
    if isinstance(seconds, (int, float)):
        outcome.check_in_seconds = int(round(seconds))

    is_pro: Optional[bool] = None
    authenticated: Optional[bool] = None
    try:
        usage = _read_json(client, f"{origin}/get_usage_summary", _boot_headers(settings, api_key, profile), MAX_SMALL_BODY)
        is_pro = usage.get("is_pro") if isinstance(usage.get("is_pro"), bool) else None
        authenticated = usage.get("is_authenticated") if isinstance(usage.get("is_authenticated"), bool) else None
    except LaneFailure:
        pass  # the boot still counts; only the pro/authenticated detail is missing

    if not skip_models:
        try:
            catalog = _read_json(
                client, f"{base}/models", _boot_headers(settings, api_key, profile), MAX_CATALOG_BODY
            )
            outcome.models, outcome.metered_models = _parse_catalog(catalog)
        except LaneFailure:
            pass

    outcome.balance = _amount_str(theos.get("balance"))
    outcome.granted = _amount_str(theos.get("granted"))
    outcome.refresh_at = theos.get("refresh_at") if isinstance(theos.get("refresh_at"), str) else None
    outcome.is_pro = is_pro

    enabled = theos.get("enabled")
    if authenticated is False:
        outcome.status = "booted, not authenticated"
    elif enabled is False:
        outcome.status = "booted, allowance disabled"
    else:
        outcome.status = "booted"

    observed_at = _utc_now_iso()
    record = BootRecord(
        at=observed_at,
        balance=None if outcome.balance == "-" else outcome.balance,
        granted=None if outcome.granted == "-" else outcome.granted,
        enabled=enabled if isinstance(enabled, bool) else None,
        refresh_at=outcome.refresh_at,
        lane_version=theos.get("lane_version") if isinstance(theos.get("lane_version"), int) else None,
        check_in_nonce=nonce,
        check_in_seconds=outcome.check_in_seconds,
        is_pro=is_pro,
        models=outcome.models,
        metered_models=outcome.metered_models,
        check_in_at=time.time() if nonce else None,
    )
    grant: Optional[GrantRecord] = None
    try:
        amount = float(outcome.granted or "0")
    except ValueError:
        amount = 0.0
    if amount > 0.0:
        grant = GrantRecord(
            at=observed_at,
            day=utc_day(observed_at),
            amount=outcome.granted or "",
            balance=outcome.balance if outcome.balance != "-" else "",
            refresh_at=outcome.refresh_at,
        )
    # Batched: `awaken_pool` persists the store once after the pass, instead of
    # rewriting the whole file for every key.
    profiles.record_boot(api_key, record, grant, save=False)
    return outcome


# --- the pool ----------------------------------------------------------------


def awaken_pool(
    settings: Settings,
    keys: Sequence[Tuple[int, str]],
    profiles: ProfileStore,
    *,
    concurrency: int = 2,
    delay_ms: int = 250,
    skip_models: bool = False,
    style: Optional[str] = None,
    client_factory: Optional[Callable[[], httpx.Client]] = None,
    uptime_seconds: float = 0.0,
) -> Dict[str, Any]:
    """Boot every key, at most `concurrency` at a time, staggered by `delay_ms`."""
    started = time.monotonic()
    timeout = httpx.Timeout(connect=15.0, read=30.0, write=15.0, pool=15.0)
    factory = client_factory or (lambda: httpx.Client(timeout=timeout, follow_redirects=False))
    outcomes: List[BootOutcome] = []
    workers = max(1, min(concurrency, len(keys) or 1))

    def work(index: int, record_id: int, api_key: str) -> BootOutcome:
        try:
            with factory() as client:
                return boot_key(
                    settings,
                    api_key,
                    profiles,
                    client=client,
                    index=index,
                    key_id_value=record_id,
                    uptime_seconds=uptime_seconds or (time.monotonic() - started),
                    skip_models=skip_models,
                    style=style,
                )
        except Exception as exc:  # a bug in one key must not stop the pool
            log.warning("Awakening key id=%s failed unexpectedly: %s", record_id, type(exc).__name__)
            return BootOutcome(
                index=index,
                key_id=record_id,
                key=fingerprint(api_key)[:12],
                fingerprint=fingerprint(api_key),
                status="failed",
                error=f"{type(exc).__name__}: {exc}",
            )

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="awaken") as pool:
        futures = []
        for index, (record_id, api_key) in enumerate(keys):
            # Submit immediately: the executor's worker count is the stagger. Sleeping
            # here made a 100-key manual pass spend 25 s before submitting the last key.
            futures.append(pool.submit(work, index, record_id, api_key))
        for future in futures:
            outcome = future.result()
            outcomes.append(outcome)

    if outcomes:
        profiles.save()
    outcomes.sort(key=lambda row: row.index)
    booted = sum(1 for row in outcomes if row.booted)
    summary = {
        "at": _utc_now_iso(),
        "duration_ms": int((time.monotonic() - started) * 1000),
        "keys": len(outcomes),
        "booted": booted,
        "failed": len(outcomes) - booted,
        "results": [row.to_dict() for row in outcomes],
    }
    log.info(
        "Awakened %s/%s keys in %.1fs%s",
        booted,
        len(outcomes),
        summary["duration_ms"] / 1000.0,
        "" if booted == len(outcomes) else f" ({len(outcomes) - booted} failed)",
    )
    return summary


# --- the timer ---------------------------------------------------------------


class Awakener:
    """Owns the 24/7 awakening timer and exposes its state to the dashboard."""

    def __init__(
        self,
        settings: Settings,
        keys_provider: Callable[[], List[Tuple[int, str]]],
        profiles: ProfileStore,
        *,
        interval_seconds: int = 600,
        concurrency: int = 2,
        delay_ms: int = 250,
        skip_models: bool = False,
        style: str = "uuidv4",
        enabled: bool = True,
        vision_refresh_seconds: int = 86400,
        client_factory: Optional[Callable[[], httpx.Client]] = None,
    ) -> None:
        self._settings = settings
        self._keys_provider = keys_provider
        self._profiles = profiles
        self._interval = max(60, int(interval_seconds))
        self._concurrency = max(1, int(concurrency))
        self._delay_ms = max(0, int(delay_ms))
        self._skip_models = bool(skip_models)
        self._style = style
        self._enabled = bool(enabled)
        # Vision verdicts age: an account that signs into the desktop app starts seeing
        # images, and a key added today was never measured. Re-measure in the background
        # so a live image turn never pays for a probe (0 disables the refresh).
        self._vision_refresh = max(0, int(vision_refresh_seconds))
        self._client_factory = client_factory
        self._stop = threading.Event()
        self._pass_lock = threading.Lock()
        # Guards the timer state and wakes the waiter when the deadline moves.
        self._cond = threading.Condition()
        self._thread: Optional[threading.Thread] = None
        self._started_at = time.monotonic()
        self._next_run_at: Optional[float] = None
        self._last: Optional[Dict[str, Any]] = None
        self._running = False
        self._passes = 0
        # The one deadline both the waiter and `reset_timer` use, in monotonic terms.
        self._deadline_mono = 0.0

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        """Boot the pool now, then keep the timer running."""
        if not self._enabled or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="awakener", daemon=True)
        self._thread.start()
        log.info("Awakening timer started (interval %ss, concurrency %s)", self._interval, self._concurrency)

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5.0)
        self._thread = None

    def reset_timer(self, seconds: Optional[float] = None) -> float:
        """Restart the countdown (used after a manual pass, so it does not double up)."""
        delay = self._interval if seconds is None else max(0.0, seconds)
        with self._cond:
            self._next_run_at = time.time() + delay
            # The waiter re-reads this, so moving it really does move the next pass.
            self._deadline_mono = time.monotonic() + delay
            self._cond.notify_all()
            return self._next_run_at

    def _loop(self) -> None:
        """Boot once, then one pass per interval; a stop ends the wait immediately.

        `reset_timer` describes the *next* pass, so a wait it ends early must not be
        followed by another `awaken_now()`: that is what made a manual "awaken now"
        run the whole pool twice.
        """
        while not self._stop.is_set():
            try:
                self.awaken_now()
            except Exception:
                # One bad pass (a DB error in the key provider, say) must not kill the
                # only timer thread and leave the dashboard reporting a frozen pool.
                log.exception("Awakening pass failed; the timer will try again")
            if self._stop.is_set():
                return
            with self._cond:
                self._next_run_at = time.time() + self._interval
                self._deadline_mono = time.monotonic() + self._interval
                while not self._stop.is_set():
                    # Re-read each wake: `reset_timer` moves the deadline under us.
                    remaining = self._deadline_mono - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(remaining)

    # -- one pass -----------------------------------------------------------
    def awaken_now(self) -> Optional[Dict[str, Any]]:
        """Run one pass; returns the summary, or None when a pass is already running."""
        if not self._pass_lock.acquire(blocking=False):
            return None
        try:
            with self._cond:
                self._running = True
            keys = list(self._keys_provider())
            if not keys:
                summary = {
                    "at": _utc_now_iso(),
                    "duration_ms": 0,
                    "keys": 0,
                    "booted": 0,
                    "failed": 0,
                    "results": [],
                }
            else:
                summary = awaken_pool(
                    self._settings,
                    keys,
                    self._profiles,
                    concurrency=self._concurrency,
                    delay_ms=self._delay_ms,
                    skip_models=self._skip_models,
                    style=self._style,
                    client_factory=self._client_factory,
                    uptime_seconds=time.monotonic() - self._started_at,
                )
                if self._vision_refresh:
                    summary["vision"] = self._measure_vision(keys)
            with self._cond:
                self._last = summary
                self._passes += 1
            return summary
        finally:
            with self._cond:
                self._running = False
            self._pass_lock.release()

    def _measure_vision(self, keys: List[Tuple[int, str]]) -> Dict[str, int]:
        """Classify keys whose vision verdict is missing or stale (best effort)."""
        try:
            return vision.measure(
                self._settings, keys, ttl_seconds=self._vision_refresh, concurrency=self._concurrency
            )
        except Exception:  # a measurement must never stop the lane timer
            log.exception("Vision measurement failed")
            return {}

    # -- reporting ----------------------------------------------------------
    def state(self) -> Dict[str, Any]:
        with self._cond:
            next_run_at = self._next_run_at
            running = self._running
            last = self._last
            passes = self._passes
        now = time.time()
        return {
            "enabled": self._enabled,
            "running": running,
            "interval": self._interval,
            "passes": passes,
            "next_run_at": next_run_at,
            "seconds_left": max(0.0, round(next_run_at - now, 1)) if next_run_at else None,
            "last": last,
        }

    def summary_line(self) -> str:
        """One short phrase for the dashboard; the route adds the per-key detail."""
        state = self.state()
        last = state.get("last")
        if not state["enabled"]:
            return "disabled"
        if state["running"]:
            return "awakening now"
        if not last:
            return "starting"
        return f"{last['booted']}/{last['keys']} keys awake"


def format_seconds(seconds: float) -> str:
    """`m:ss`, or `h:mm:ss` past an hour, for the dashboard countdown."""
    total = max(0, int(round(seconds)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"
