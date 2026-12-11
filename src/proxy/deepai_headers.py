"""Build DeepAI Code request headers from an API key.

Ungated header set is derivable locally (no server fetch): Api-Key, lane version
(X-DeepAI-Code-Theos), a per-process instance id (X-DeepAI-Code-Instance) and the
machine fingerprint (X-DeepAI-Code-Machine).
Optional X-Session-Affinity can be provided by callers to pin a session.

The machine fingerprint is what the upstream uses to hand out the daily free Theos
grant, per (fingerprint, account). Without it every key answers
`403 machine_required` ("Free daily Theos are not available right now"), so paid
models only run on a stale balance and then die with "Request quota exhausted.".
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import secrets
import subprocess
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Dict, Optional

from src.config import DEFAULT_LANE_VERSION

DEEPAI_LANE_VERSION = DEFAULT_LANE_VERSION

# Where the process instance id is remembered between restarts. The desktop client
# keeps one instance id for its whole run, and the lane treats a client instance as a
# known session once it has checked in repeatedly; a fresh id on every restart throws
# that away, so the id is persisted instead of regenerated.
INSTANCE_ID_FILE = Path(__file__).resolve().parents[2] / "data" / "deepai_instance"

# The desktop client's own HTTP stack (undici) reports this user agent on every lane
# call, and the lane only encodes image pixels for requests that present it: a chat
# that carries an image costs ~200 extra prompt tokens with it and 3 without, so the
# model sees pixels only when this header is set. Requests without it stay text-only.
DEFAULT_UPSTREAM_USER_AGENT = "node"


@lru_cache(maxsize=1)
def deepai_instance_id() -> str:
    """Stable 16-byte hex instance id, remembered in ``data/deepai_instance``.

    Kept across restarts so the lane sees one continuous client rather than a new
    process every time the proxy is started.
    """
    path = INSTANCE_ID_FILE
    try:
        existing = path.read_text(encoding="utf-8").strip()
    except OSError:
        existing = ""
    if len(existing) == 32 and all(c in "0123456789abcdef" for c in existing):
        return existing
    instance = secrets.token_hex(16)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(instance + "\n", encoding="utf-8")
    except OSError:
        pass
    return instance


_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)
# Firmware that ships no real UUID; the client then uses MachineGuid instead.
_SMBIOS_PLACEHOLDERS = frozenset(
    {
        "00000000-0000-0000-0000-000000000000",
        "ffffffff-ffff-ffff-ffff-ffffffffffff",
        "03000200-0400-0500-0006-000700080009",
    }
)


def _windows_smbios_uuid() -> Optional[str]:
    """Firmware UUID the desktop client prefers on Windows (Win32_ComputerSystemProduct).

    The client asks PowerShell for it and falls back to MachineGuid when the firmware
    ships a placeholder. Its attestation helper signs the same identity, so a value that
    disagrees with the helper's is rejected as `check_in_refused`.
    """
    if platform.system() != "Windows":
        return None
    try:
        completed = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "(Get-CimInstance Win32_ComputerSystemProduct).UUID",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = _UUID_RE.search(completed.stdout or "")
    if not match:
        return None
    value = match.group(0).lower()
    return None if value in _SMBIOS_PLACEHOLDERS else value


def _windows_machine_uuid() -> Optional[str]:
    if platform.system() != "Windows":
        return None
    try:
        import winreg

        key_path = r"SOFTWARE\Microsoft\Cryptography"
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            key_path,
            0,
            winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0),
        ) as key:
            value, _ = winreg.QueryValueEx(key, "MachineGuid")
            return str(value) or None
    except Exception:
        return None


def _unix_machine_id() -> Optional[str]:
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id", "/sys/class/dmi/id/product_uuid"):
        try:
            with open(path, "r", encoding="utf-8") as f:
                value = f.read().strip()
        except OSError:
            continue
        if value:
            return value
    return None


@lru_cache(maxsize=1)
def machine_fingerprint() -> Optional[str]:
    """sha256 of this machine's lowercase device UUID, as the desktop client sends it.

    Falls back to a stable host+nickname value so the header is still consistent
    when the OS device id is unavailable. Returns None only if nothing is usable.
    """
    raw = (
        _windows_smbios_uuid()
        or _windows_machine_uuid()
        or _unix_machine_id()
        or f"{platform.node()}:{uuid.getnode()}"
    )
    raw = (raw or "").strip().lower()
    if not raw:
        return None
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_upstream_headers(
    static_headers: Optional[Dict[str, str]],
    api_key: str,
    lane: str = DEEPAI_LANE_VERSION,
) -> Dict[str, str]:
    """Headers for one upstream attempt: configured statics + lane/instance + fingerprint + key."""
    headers: Dict[str, str] = dict(static_headers or {})
    # Lane and instance defaults live here, so config/callers never duplicate them.
    headers.setdefault("X-DeepAI-Code-Theos", str(lane))
    headers.setdefault("X-DeepAI-Code-Instance", deepai_instance_id())
    headers.setdefault("User-Agent", DEFAULT_UPSTREAM_USER_AGENT)
    fingerprint = machine_fingerprint()
    if fingerprint:
        # A value configured in models.json wins.
        headers.setdefault("X-DeepAI-Code-Machine", fingerprint)
    headers["Api-Key"] = api_key
    return headers


def build_deepai_headers(
    api_key: str,
    *,
    lane: str = DEEPAI_LANE_VERSION,
    session_affinity: Optional[str] = None,
    instance_id: Optional[str] = None,
) -> Dict[str, str]:
    headers: Dict[str, str] = {
        "Api-Key": api_key,
        "X-DeepAI-Code-Theos": str(lane),
        "X-DeepAI-Code-Instance": instance_id or deepai_instance_id(),
    }
    fingerprint = machine_fingerprint()
    if fingerprint:
        headers["X-DeepAI-Code-Machine"] = fingerprint
    if session_affinity:
        headers["X-Session-Affinity"] = session_affinity
    return headers
