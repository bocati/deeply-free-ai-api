"""Per-key device identities for the awakening lane.

The upstream allocates each account's daily free Theos to a **(machine, account)** pair,
so a pool that reports one machine identity only ever claims one grant: whichever account
gets there first, while the rest are told `machine_required` or sit on a stale balance.

The desktop-lane awakener solved this by giving every key its *own* persisted machine
identity (a random identifier whose `sha256` is what the client reports) plus its own
`X-DeepAI-Code-Instance`, and booting each key under that identity. This module is that
registry: it never stores raw keys (profiles are keyed by `sha256(api_key)`), it keeps the
boot history the dashboard shows, and it rewrites its file atomically.

Mirrors `store.rs` + `machine.rs` of the `deepai-awakener` tool.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.atomic import atomic_write_text

log = logging.getLogger(__name__)

# Serialises whole-file saves; the snapshot is taken under _lock inside this turn.
_SAVE_LOCK = threading.Lock()

PROFILE_STORE_FILE = Path(__file__).resolve().parents[2] / "data" / "key_profiles.json"

# Firmware identifiers Windows reports when it has none; the client falls back to
# MachineGuid for them, so a generated identity must never equal one of these.
PLACEHOLDER_UUIDS = frozenset(
    {
        "00000000-0000-0000-0000-000000000000",
        "ffffffff-ffff-ffff-ffff-ffffffffffff",
        "03000200-0400-0500-0006-000700080009",
    }
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def utc_day(timestamp: str) -> str:
    return timestamp[:10]


def key_id(api_key: str) -> str:
    """Profiles are keyed by a digest so the store never holds a raw key."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def fingerprint(api_key: str) -> str:
    return key_id(api_key)[:16]


def random_instance_id() -> str:
    return secrets.token_hex(16)


# --- machine identities ------------------------------------------------------


def generate_machine(style: str = "uuidv4") -> str:
    """A plausible device identifier in one of the shapes firmware actually reports."""
    style = (style or "uuidv4").strip().lower()
    if style in {"linux", "machine-id", "systemd"}:
        raw = secrets.token_hex(16)
        return "1" + raw[1:] if raw == "0" * 32 else raw
    if style in {"smbios", "firmware", "win32"}:
        while True:
            # Firmware reports the UUID shape without stamping an RFC 4122 version, so
            # every nibble stays random (the client's regex only wants the shape).
            raw = (
                f"{secrets.token_hex(4)}-{secrets.token_hex(2)}-{secrets.token_hex(2)}-"
                f"{secrets.token_hex(2)}-{secrets.token_hex(6)}"
            )
            if raw.lower() not in PLACEHOLDER_UUIDS:
                return raw.upper()
    return str(uuid.uuid4())


def digest_of(raw: str) -> str:
    """The client sends `sha256(lowercase(identifier))`; the raw value never leaves."""
    return hashlib.sha256((raw or "").strip().lower().encode("utf-8")).hexdigest()


def digest_matches(raw: str, digest: str) -> bool:
    return (
        len(digest) == 64
        and all(c in "0123456789abcdef" for c in digest)
        and digest_of(raw) == digest
    )


# --- records -----------------------------------------------------------------


@dataclass
class BootRecord:
    at: str = ""
    balance: Optional[str] = None
    granted: Optional[str] = None
    enabled: Optional[bool] = None
    refresh_at: Optional[str] = None
    lane_version: Optional[int] = None
    check_in_nonce: Optional[str] = None
    check_in_seconds: Optional[int] = None
    is_pro: Optional[bool] = None
    models: Optional[int] = None
    metered_models: Optional[int] = None
    # Wall-clock epoch of the check-in, so a stale nonce is not presented after a restart.
    check_in_at: Optional[float] = None


@dataclass
class GrantRecord:
    at: str = ""
    day: str = ""
    amount: str = ""
    balance: str = ""
    refresh_at: Optional[str] = None


@dataclass
class Profile:
    key_fingerprint: str = ""
    machine_raw: str = ""
    machine_digest: str = ""
    machine_style: str = "uuidv4"
    instance_id: str = ""
    created_at: str = ""
    updated_at: str = ""
    boots: int = 0
    last_boot: Optional[BootRecord] = None
    # Kept apart from `last_boot` so a later zero-grant check-in cannot erase the fact
    # that this account was granted Theos today.
    last_grant: Optional[GrantRecord] = None
    last_error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Profile":
        boot = data.get("last_boot")
        grant = data.get("last_grant")
        return cls(
            key_fingerprint=str(data.get("key_fingerprint") or ""),
            machine_raw=str(data.get("machine_raw") or ""),
            machine_digest=str(data.get("machine_digest") or ""),
            machine_style=str(data.get("machine_style") or "uuidv4"),
            instance_id=str(data.get("instance_id") or ""),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            boots=int(data.get("boots") or 0),
            last_boot=BootRecord(**{k: v for k, v in boot.items() if k in BootRecord.__annotations__})
            if isinstance(boot, dict)
            else None,
            last_grant=GrantRecord(**{k: v for k, v in grant.items() if k in GrantRecord.__annotations__})
            if isinstance(grant, dict)
            else None,
            last_error=data.get("last_error"),
        )


class ProfileStore:
    """Thread-safe, atomically persisted registry of per-key device identities."""

    def __init__(self, path: Optional[Path] = None, style: str = "uuidv4") -> None:
        self._path = Path(path) if path is not None else PROFILE_STORE_FILE
        self._style = style or "uuidv4"
        self._lock = threading.RLock()
        self._profiles: Dict[str, Profile] = {}
        self._loaded = False

    # -- persistence --------------------------------------------------------
    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            raw = self._path.read_text(encoding="utf-8")
        except OSError:
            self._profiles = {}
            return
        try:
            data = json.loads(raw)
        except ValueError:
            log.warning("%s is not valid JSON; starting a new profile store", self._path)
            self._profiles = {}
            return
        profiles = (data.get("profiles") or {}) if isinstance(data, dict) else {}
        loaded: Dict[str, Profile] = {}
        for store_key, value in profiles.items():
            if isinstance(value, dict):
                loaded[str(store_key)] = Profile.from_dict(value)
        self._profiles = loaded

    def save(self) -> None:
        # One writer at a time, and the snapshot is taken inside that writer's turn:
        # two threads snapshotting then writing would let the older snapshot win.
        with _SAVE_LOCK:
            with self._lock:
                payload = {
                    "version": 1,
                    "profiles": {k: p.to_dict() for k, p in self._profiles.items()},
                }
                text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
                path = self._path
            try:
                atomic_write_text(path, text)
            except OSError:
                log.info("Could not persist key profiles to %s", path)

    # -- access -------------------------------------------------------------
    def get(self, api_key: str) -> Optional[Profile]:
        with self._lock:
            self._load()
            return self._profiles.get(key_id(api_key))

    def ensure(self, api_key: str, style: Optional[str] = None) -> Profile:
        """Return this key's identity, creating or healing it as needed."""
        style = (style or self._style or "uuidv4").strip().lower()
        with self._lock:
            self._load()
            store_key = key_id(api_key)
            profile = self._profiles.get(store_key)
            created = False
            if profile is None:
                profile = Profile(
                    key_fingerprint=store_key[:16],
                    machine_raw=generate_machine(style),
                    machine_style=style,
                    instance_id=random_instance_id(),
                    created_at=now_iso(),
                    updated_at=now_iso(),
                )
                profile.machine_digest = digest_of(profile.machine_raw)
                self._profiles[store_key] = profile
                created = True
            elif not digest_matches(profile.machine_raw, profile.machine_digest) or not profile.instance_id:
                log.info(
                    "Profile %s had an unusable identity (%s); generated a new one",
                    profile.key_fingerprint,
                    "digest mismatch" if profile.machine_raw else "empty",
                )
                profile.machine_raw = generate_machine(style)
                profile.machine_digest = digest_of(profile.machine_raw)
                profile.machine_style = style
                profile.instance_id = random_instance_id()
                profile.updated_at = now_iso()
                created = True
            if created:
                # A new or healed identity must survive a restart, or it would not be
                # the same device next time (and the grant would move with it).
                # Save outside the lock: `os.fsync` is slow, and every other key's
                # lookup would otherwise wait behind it.
                pending = True
            else:
                pending = False
        if pending:
            self.save()
        return profile

    def record_boot(
        self, api_key: str, boot: BootRecord, grant: Optional[GrantRecord], *, save: bool = True
    ) -> None:
        with self._lock:
            self._load()
            profile = self._profiles.get(key_id(api_key))
            if profile is None:
                return
            profile.boots += 1
            profile.updated_at = boot.at or now_iso()
            profile.last_boot = boot
            if grant is not None:
                profile.last_grant = grant
            profile.last_error = None
        if save:
            self.save()

    def record_error(self, api_key: str, error: Optional[str], *, save: bool = True) -> None:
        with self._lock:
            self._load()
            profile = self._profiles.get(key_id(api_key))
            if profile is None:
                return
            profile.updated_at = now_iso()
            profile.last_error = error
        if save:
            self.save()

    def forget(self, api_key: str) -> bool:
        """Drop one key's identity (called when the key leaves the pool)."""
        with self._lock:
            self._load()
            removed = self._profiles.pop(key_id(api_key), None) is not None
        if removed:
            self.save()
        return removed

    def profiles(self) -> List[Profile]:
        with self._lock:
            self._load()
            return list(self._profiles.values())

    def clear(self) -> None:
        """Forget everything in memory; the file is rewritten by the next save."""
        with self._lock:
            self._profiles = {}
            self._loaded = True
