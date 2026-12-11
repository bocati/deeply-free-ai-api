"""Desktop-client attestation: the `X-DeepAI-Code-Proof` tag.

The lane only publishes reasoning text, encodes image pixels and serves the cheaper,
fully attested prompt for calls that carry a valid `X-DeepAI-Code-Proof`. The tag is a
24-hex signature produced by the desktop app's own native helper,
`resources/resource-monitor/t3-resource-monitor.exe --attest`, which speaks a one-line
JSON protocol:

    {"n": <check-in nonce>, "b": <sha256 of the request body>}   ->  <tag>

and for the check-in call itself:

    {"n": <previous nonce>, "a": sha256(apiKey), "m": <machine>, "i": <instance>, "v": <app version>}

This module mirrors the client that ships inside the app (`src/deepai/laneProof.ts`):

* one request at a time, one JSON line out and one hex line back;
* the first answer may take 20 s (a cold start under a virus scan), later ones 5 s;
* an empty or unreadable answer, a timeout or a closed pipe drops the process, and the
  request is asked once more on a fresh one;
* after a failure no request waits on the helper for 5 s, doubling to 60 s, and one
  success resets that pause;
* an absent helper is not an error: the proxy runs unattested.

Without the helper installed the proxy still works; it just never attests, so the lane
publishes no reasoning text on short turns and answers image turns with a text placeholder
(see `src/proxy/vision.py`).
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Dict, Optional

log = logging.getLogger(__name__)

# Where the desktop app keeps its native helper, per platform, when it is installed in
# the default location.
_HELPER_CANDIDATES = (
    Path("resources") / "resource-monitor" / "t3-resource-monitor.exe",
    Path("resources") / "resource-monitor" / "t3-resource-monitor",
)

# The app's own timeouts (`laneProof.ts`): the first answer covers a cold start.
FIRST_ANSWER_TIMEOUT_SECONDS = 20.0
ANSWER_TIMEOUT_SECONDS = 5.0

# Back-off after a helper failure: 5 s, doubling to a minute; one answer resets it.
PAUSE_START_SECONDS = 5.0
PAUSE_MAX_SECONDS = 60.0

# The app accepts exactly this shape (`/^[0-9a-f]{24,64}$/`).
_TAG_RE = re.compile(r"^[0-9a-f]{24,64}$")

# What a helper proves when it is warmed: any well-formed request produces a tag.
_WARM_REQUEST = {
    "n": "0" * 32,
    "b": "0" * 64,
}


def _candidate_helpers() -> list[Path]:
    candidates: list[Path] = []
    env = (os.getenv("DEEPAI_ATTEST_HELPER") or "").strip()
    if env:
        candidates.append(Path(env))
    local = os.getenv("LOCALAPPDATA")
    program_files = os.getenv("PROGRAMFILES")
    for root in (local and Path(local) / "Programs" / "deepai-code-desktop", program_files and Path(program_files) / "deepai-code-desktop"):
        if not root:
            continue
        for rel in _HELPER_CANDIDATES:
            candidates.append(root / rel)
    which = shutil.which("t3-resource-monitor")
    if which:
        candidates.append(Path(which))
    return candidates


# A missing helper is the normal install, and the scan walks every PATH entry, so
# remember the answer. `reset()` clears it when the operator may have installed the app.
_DISCOVERY_TTL_SECONDS = 60.0
_discovered: tuple[float, Path | None] | None = None


def find_helper(*, refresh: bool = False) -> Path | None:
    """Path to the desktop app's attest helper, or None when it is not installed."""
    global _discovered
    now = time.monotonic()
    if not refresh and _discovered is not None and (now - _discovered[0]) < _DISCOVERY_TTL_SECONDS:
        return _discovered[1]
    found: Path | None = None
    for candidate in _candidate_helpers():
        try:
            if candidate.is_file():
                found = candidate
                break
        except OSError:
            continue
    _discovered = (now, found)
    return found


def _looks_like_tag(line: str) -> bool:
    return bool(_TAG_RE.match(line or ""))


class ProofMinter:
    """Mints proof tags through one long-lived helper process.

    The helper answers one line per request, so a single process serves the whole pool;
    it is restarted transparently if it dies. Requests are serialised: the helper speaks
    one request at a time.
    """

    def __init__(self, helper: Path | None = None) -> None:
        self._helper = helper
        self._process: subprocess.Popen | None = None
        # Bounded: a chatty helper must not grow this for the life of the process.
        self._lines: "queue.Queue[str]" = queue.Queue(maxsize=64)
        # Re-entrant: `_pause` runs while `tag` already holds it.
        self._lock = threading.RLock()
        self._answered = False
        self._pause_until = 0.0
        self._pause_seconds = PAUSE_START_SECONDS
        self._drops = 0
        self._failure = ""

    @property
    def available(self) -> bool:
        return self._helper is not None

    def _start(self) -> bool:
        if self._helper is None:
            helper = find_helper()
            if helper is None:
                return False
            self._helper = helper
        try:
            popen_kwargs = {}
            if os.name == "nt":
                # Do not flash a console window for the helper process.
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            process = subprocess.Popen(
                [str(self._helper), "--attest"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                # The app ignores the helper's stderr; piping it without a reader could
                # fill the pipe and block the helper.
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                **popen_kwargs,
            )
        except (OSError, ValueError) as exc:
            log.info("Attest helper failed to start (%s); continuing without proofs", type(exc).__name__)
            self._helper = None
            self._failure = f"start {type(exc).__name__}"
            return False
        self._process = process
        lines: "queue.Queue[str]" = queue.Queue()
        self._lines = lines
        self._answered = False

        def pump() -> None:
            assert process.stdout is not None
            for line in process.stdout:
                try:
                    lines.put_nowait(line.strip())
                except queue.Full:
                    # Nobody is waiting (a paused or dead minter): drop, never block.
                    continue

        threading.Thread(target=pump, name="attest-stdout", daemon=True).start()
        log.info("Attest helper started: %s", self._helper)
        return True

    def _stop(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        try:
            if process.stdin is not None:
                process.stdin.close()
        except OSError:
            pass
        try:
            process.kill()
        except OSError:
            pass

    def _drop(self, reason: str) -> None:
        """Replace the helper after a failure and start the pause window."""
        self._drops += 1
        self._failure = reason
        self._stop()

    def _pause(self) -> None:
        with self._lock:
            self._pause_until = time.monotonic() + self._pause_seconds
            self._pause_seconds = min(PAUSE_MAX_SECONDS, self._pause_seconds * 2.0)

    def _ask_once(self, request: dict[str, object]) -> tuple[Optional[str], str]:
        """One write and one answer; `(tag, "")` on success or `(None, reason)`."""
        if self._process is None and not self._start():
            return None, self._failure or "no helper"
        timeout = ANSWER_TIMEOUT_SECONDS if self._answered else FIRST_ANSWER_TIMEOUT_SECONDS
        try:
            assert self._process is not None and self._process.stdin is not None
            self._process.stdin.write(json.dumps(request) + "\n")
            self._process.stdin.flush()
        except (OSError, ValueError):
            return None, "stdin closed"
        # Read only this request's line: a stale empty line from a dead process must not
        # be mistaken for an answer.
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, "timeout"
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                return None, "timeout"
            break
        # The app drops the helper on an empty answer immediately; waiting out the
        # timeout would stall a turn for 20 s for a process that already failed.
        if not line:
            return None, "empty answer"
        if _looks_like_tag(line):
            self._answered = True
            return line, ""
        return None, "unreadable answer"

    def tag(self, request: dict[str, object]) -> str | None:
        """Return one proof tag for `request`, or None when the helper is unusable."""
        with self._lock:
            if time.monotonic() < self._pause_until:
                return None
            for _attempt in (1, 2):
                tag, reason = self._ask_once(request)
                if tag is not None:
                    self._pause_seconds = PAUSE_START_SECONDS
                    return tag
                self._drop(reason)
            self._pause()
            log.info(
                "Attest helper failed (%s); pausing proof requests for %.0fs",
                self._failure or "unknown",
                self._pause_until - time.monotonic(),
            )
            return None

    def close(self) -> None:
        with self._lock:
            self._stop()

    def status(self) -> Dict[str, object]:
        """What the dashboard or a test can say about the helper without touching it."""
        return {
            "available": self.available,
            "running": self._process is not None,
            "answered": self._answered,
            "drops": self._drops,
            "failure": self._failure,
            "paused_for": max(0.0, round(self._pause_until - time.monotonic(), 1)),
        }


_MINTER = ProofMinter()
# The helper does not exit on stdin EOF, so a process that started it must stop it.
# Without this, every script or test run leaves one `t3-resource-monitor.exe` behind.
atexit.register(_MINTER.close)


def tag_for(request: dict[str, object]) -> str | None:
    """Mint one proof tag with the process-wide minter."""
    return _MINTER.tag(request)


def available() -> bool:
    """True when a helper could be used (it may still fail at call time)."""
    return _MINTER.available or find_helper() is not None


def status() -> Dict[str, object]:
    """Introspection for the dashboard and tests."""
    return _MINTER.status()


def warm() -> None:
    """Start the helper process now, so the first image turn does not pay for it.

    Costs ~250 ms once, off the request path. The warm request is well formed, so the
    helper answers a tag and stays running; a missing helper is not an error, it just
    means this install runs unattested.
    """
    if find_helper() is None:
        return
    _MINTER.tag(dict(_WARM_REQUEST))


def reset() -> None:
    """Drop the helper process and rediscover the binary (tests, config reloads)."""
    _MINTER.close()
    _MINTER._helper = None
    _MINTER._pause_until = 0.0
    _MINTER._pause_seconds = PAUSE_START_SECONDS
    _MINTER._answered = False
