"""Reasoning text kept for conversation replay.

Measured against the live lane (2026-12-11): a chat turn that carries *any* assistant
message whose `reasoning_content` is missing or an empty string gets `reasoning_tokens: 0`
and no reasoning text, even with `reasoning_effort: "high"`. A single non-empty string on
every assistant turn keeps the reasoning path on. An agent re-sends its whole conversation
each turn, so without a replay value the first turn reasons and every later turn does not —
the exact "reasoning stops after a few messages" symptom.

The desktop app never hits this: it keeps the reasoning of each assistant message in the
conversation and replays it as `reasoning_content`. This module does the same for a client
that drops thinking: the relay stores the reasoning text the lane sent for an assistant
message (keyed by the message it produced), and request shaping puts it back on the next
turn. Only text this proxy actually received is stored; nothing is invented.

A bounded in-memory LRU is mirrored to `data/reasoning_cache.json`, so a restart does not
lose the history of an open conversation. The file holds no keys and no prompts — only a
digest per assistant message and the reasoning text that produced it.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.atomic import atomic_write_text

log = logging.getLogger(__name__)

CACHE_FILE = Path(__file__).resolve().parents[2] / "data" / "reasoning_cache.json"
MAX_ENTRIES = 512
MAX_TEXT_CHARS = 16_000
# The lane only needs a non-empty string to stay on its reasoning path. A single space
# carries no claim and is the least intrusive value when no real text was recorded.
PLACEHOLDER = " "

_CACHE: "OrderedDict[str, str]" = OrderedDict()
_LOCK = threading.RLock()
# One writer at a time: a snapshot taken before another write must not overwrite it.
_SAVE_LOCK = threading.Lock()
_LOADED = False
_DIRTY = False
_LAST_SAVE = 0.0
# File writes are throttled: a long answer can complete several times a minute.
_SAVE_INTERVAL_SECONDS = 2.0


def enabled() -> bool:
    """False when the environment disables the cache (tests, debugging)."""
    return (os.getenv("REASONING_REPLAY_CACHE") or "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _canonical_tool_calls(message: Dict[str, Any]) -> List[Dict[str, str]]:
    calls = message.get("tool_calls")
    if not isinstance(calls, list):
        return []
    found: List[Dict[str, str]] = []
    for call in calls:
        if not isinstance(call, dict):
            continue
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        found.append(
            {
                "id": str(call.get("id") or ""),
                "name": str(function.get("name") or ""),
                "arguments": str(function.get("arguments") or ""),
            }
        )
    found.sort(key=lambda entry: (entry["id"], entry["name"], entry["arguments"]))
    return found


def _content_text(message: Dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "".join(parts)
    return ""


def signature(model: str, message: Dict[str, Any]) -> Optional[str]:
    """A stable digest of the assistant message a reasoning text belongs to.

    `None` for a message with neither text nor tool calls: there is nothing to match on,
    and a placeholder would be wrong for it. A provider prefix is dropped here, so the
    relay (raw body model) and request shaping (`deepai/` stripped) agree.
    """
    model = model.replace("deepai/", "", 1) if isinstance(model, str) else ""
    content = _content_text(message)
    calls = _canonical_tool_calls(message)
    if not content and not calls:
        return None
    payload = json.dumps(
        {"model": model, "content": content, "tool_calls": calls},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _load() -> None:
    global _LOADED
    with _LOCK:
        if _LOADED:
            return
        _LOADED = True
        try:
            raw = CACHE_FILE.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError):
            return
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, dict):
            return
        for key, text in list(entries.items())[-MAX_ENTRIES:]:
            if isinstance(key, str) and isinstance(text, str) and text:
                _CACHE[key] = text[:MAX_TEXT_CHARS]


def _save(force: bool = False) -> None:
    global _DIRTY, _LAST_SAVE
    if not enabled():
        return
    now = time.monotonic()
    # The snapshot and the write share one lock, so a newer entry cannot be overwritten
    # by a snapshot taken just before it was added.
    if not _SAVE_LOCK.acquire(blocking=False):
        # Another thread is already writing this snapshot; the next turn saves again.
        return
    try:
        with _LOCK:
            if not _DIRTY:
                return
            if not force and (now - _LAST_SAVE) < _SAVE_INTERVAL_SECONDS:
                return
            # Copy under the lock, serialise outside it: a 500 KB dump held the
            # request path's lock for the whole encode.
            entries = list(_CACHE.items())
            _DIRTY = False
            _LAST_SAVE = now
        snapshot = json.dumps({"entries": dict(entries)}, ensure_ascii=False)
        atomic_write_text(CACHE_FILE, snapshot)
    except OSError:
        log.info("Could not persist the reasoning replay cache to %s", CACHE_FILE)
    finally:
        _SAVE_LOCK.release()


def remember(model: str, message: Dict[str, Any], text: str) -> bool:
    """Store the reasoning text that produced one assistant message."""
    if not text or not enabled():
        return False
    key = signature(model, message)
    if key is None:
        return False
    text = text[:MAX_TEXT_CHARS]
    _load()
    with _LOCK:
        existing = _CACHE.get(key)
        if existing == text:
            return False
        _CACHE[key] = text
        _CACHE.move_to_end(key)
        while len(_CACHE) > MAX_ENTRIES:
            _CACHE.popitem(last=False)
        global _DIRTY
        _DIRTY = True
    _save()
    return True


def lookup(model: str, message: Dict[str, Any]) -> Optional[str]:
    """The stored reasoning text for one assistant message, or None."""
    if not enabled():
        return None
    key = signature(model, message)
    if key is None:
        return None
    _load()
    with _LOCK:
        text = _CACHE.get(key)
        if text:
            _CACHE.move_to_end(key)
        return text


def count() -> int:
    if not enabled():
        return 0
    _load()
    with _LOCK:
        return len(_CACHE)


def clear() -> None:
    """Drop the in-memory cache (tests). The file stays until `reset_file`."""
    global _LOADED, _DIRTY
    with _LOCK:
        _CACHE.clear()
        _LOADED = False
        _DIRTY = False


def reset_file() -> None:
    """Delete the persisted cache (tests)."""
    global _LOADED, _DIRTY
    with _LOCK:
        _CACHE.clear()
        _LOADED = False
        _DIRTY = False
    try:
        CACHE_FILE.unlink()
    except OSError:
        pass


def flush() -> None:
    """Write pending entries now (shutdown, tests)."""
    _save(force=True)


# A turn that finishes within the 2 s write interval must still survive a restart.
atexit.register(flush)
