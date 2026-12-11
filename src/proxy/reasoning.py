"""Reasoning visibility for relayed chat responses.

The lane publishes reasoning text only along its attested path, and the relay used
to pass it through without a trace: "did the model reason?" was answerable only
from the client's own UI. This module logs the text and, for chat completions, adds
the `reasoning_content` alias beside the lane's `reasoning` field, taking the text
from `reasoning_details` when neither string field is present. Only that alias
changes bytes; every other line passes through unchanged.

`LOG_REASONING=false` silences the text; `REASONING_LOG_MAX_CHARS` bounds it. Only
chat-completions shapes are read (`choices[].delta` / `choices[].message`);
`/v1/responses` events are not part of this feature.
"""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from src.config import Settings

log = logging.getLogger(__name__)

# A malformed SSE body with no newline must not grow the line buffer without bound.
_SSE_LINE_LIMIT = 1_000_000
# A non-streamed body is one JSON document; cap what is retained for parsing.
_JSON_LIMIT = 8 * 1024 * 1024

# The fields a chat delta/message may carry reasoning text in, highest priority first.
REASONING_FIELDS = ("reasoning", "reasoning_details", "reasoning_content")


def payload_dict(body: bytes) -> Optional[Dict[str, Any]]:
    """The chat body as a dict, or None when it is not a JSON object."""
    try:
        payload = json.loads(body.decode("utf-8", errors="replace") or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _effort_disabled(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() in {"none", "off", "disabled"}


def reasoning_disabled(body: bytes, payload: Optional[Dict[str, Any]] = None) -> bool:
    """True when the client explicitly asked for no reasoning.

    The proxy never adds or rewrites an effort level; this only decides whether a
    caller's explicit `none`/`off` should suppress reasoning-key routing.
    """
    if payload is None:
        payload = payload_dict(body)
    if not payload:
        return False
    if _effort_disabled(payload.get("reasoning_effort")):
        return True
    reasoning = payload.get("reasoning")
    if isinstance(reasoning, dict) and reasoning.get("enabled") is False:
        return True
    if isinstance(reasoning, bool) and reasoning is False:
        return True
    thinking = payload.get("thinking")
    if isinstance(thinking, dict):
        kind = thinking.get("type")
        if isinstance(kind, str) and kind.strip().lower() in {"disabled", "none", "off"}:
            return True
        if thinking.get("enabled") is False:
            return True
    return False


def wants_reasoning(body: bytes, payload: Optional[Dict[str, Any]] = None) -> bool:
    """True when the client asked for reasoning, in any of the usual dialects.

    This reads the request; it never writes to it. `reasoning_effort` is the OpenAI
    chat-completions field, while `reasoning` and `thinking` are the OpenRouter and
    provider-native shapes some harnesses send. Pass `payload` when the caller has
    already parsed the body.
    """
    if payload is None:
        payload = payload_dict(body)
    if not payload or reasoning_disabled(body, payload):
        return False
    effort = payload.get("reasoning_effort")
    if isinstance(effort, str) and effort.strip():
        return True
    reasoning = payload.get("reasoning")
    if isinstance(reasoning, dict):
        if reasoning.get("enabled") is not False:
            return True
    elif reasoning is True:
        return True
    thinking = payload.get("thinking")
    if isinstance(thinking, dict):
        if thinking.get("enabled") is not False:
            return True
    elif thinking is True:
        return True
    return False


def _first_holder(payload: Any) -> Optional[Dict[str, Any]]:
    """The delta/message of the first choice, for replay capture (`n>1` is rare)."""
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, dict):
        return None
    for key in ("delta", "message"):
        holder = first.get(key)
        if isinstance(holder, dict):
            return holder
    return None


def _holders(payload: Any) -> Iterator[Dict[str, Any]]:
    """Yield the delta/message object of every chat choice."""
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list):
        return
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        for key in ("delta", "message"):
            holder = choice.get(key)
            if isinstance(holder, dict):
                yield holder


def detail_texts(value: Any) -> List[str]:
    """Text from each OpenRouter-style `reasoning_details` entry, in order.

    A detail entry carries its text in `text` (`reasoning.text`) or, for a summary
    entry, in `summary`. An encrypted entry (`reasoning.encrypted`) carries only
    `data`, which is not readable text, so it contributes nothing. Both directions
    use this rule: request shaping restores replayed `reasoning_content` from it, and
    the relay reads it from responses.
    """
    found: List[str] = []
    if not isinstance(value, list):
        return found
    for detail in value:
        if not isinstance(detail, dict):
            continue
        for key in ("text", "summary"):
            text = detail.get(key)
            if isinstance(text, str) and text:
                found.append(text)
                break
    return found


def _reasoning_from_payload(payload: Any) -> List[Tuple[str, Tuple[str, ...]]]:
    """(text, fields that carried text) for every reasoning event.

    The text is taken once, from the highest-priority field. Every field that also
    carried text is named, so a response with both `reasoning` and `reasoning_details`
    is reported as such. The relay logs before it adds `reasoning_content`, so the
    fields here are the lane's own.
    """
    found: List[Tuple[str, Tuple[str, ...]]] = []
    if not isinstance(payload, dict):
        return found

    for holder in _holders(payload):
        reasoning_text = holder.get("reasoning")
        details = detail_texts(holder.get("reasoning_details"))
        content = holder.get("reasoning_content")
        carried: List[str] = []
        if isinstance(reasoning_text, str) and reasoning_text:
            carried.append("reasoning")
        if details:
            carried.append("reasoning_details")
        if isinstance(content, str) and content:
            carried.append("reasoning_content")
        if not carried:
            continue
        if "reasoning" in carried:
            text = reasoning_text
        elif "reasoning_details" in carried:
            text = "".join(details)
        else:
            text = content
        found.append((text, tuple(carried)))
    content = payload.get("reasoning_content")
    if isinstance(content, str) and content:
        found.append((content, ("reasoning_content",)))
    return found


class ReasoningLog:
    """Incremental, byte-transparent reader for one relayed response."""

    def __init__(self, content_type: str, limit: int = 4000) -> None:
        self.sse = "text/event-stream" in (content_type or "").lower()
        self.limit = max(0, int(limit))
        self.chunks = 0
        self.bytes = 0
        self.events = 0
        self.total_chars = 0
        # field name -> events that carried text in it
        self.present: Dict[str, int] = {}
        self._kept_chars = 0
        self._pending = bytearray()
        self._json = bytearray()
        self._text: List[str] = []
        # The assistant message this reasoning produced: its text and tool calls are the
        # key the replay cache uses on the next turn.
        self._content: List[str] = []
        self._tools: Dict[int, Dict[str, Any]] = {}
        self._completed = False

    def feed(self, chunk: bytes) -> None:
        self.bytes += len(chunk)
        self.chunks += 1
        if self.sse:
            # bytearray + find: `bytes +=` recopies the whole pending line per chunk,
            # which is quadratic for the long argument deltas tool calls emit.
            self._pending += chunk
            while True:
                cut = self._pending.find(b"\n")
                if cut < 0:
                    break
                line = bytes(self._pending[:cut])
                del self._pending[: cut + 1]
                self._line(line)
            if len(self._pending) > _SSE_LINE_LIMIT:
                self._pending = bytearray()
            return
        if len(self._json) < _JSON_LIMIT:
            self._json += chunk

    def close(self) -> None:
        if self.sse:
            if self._pending.strip():
                self._line(bytes(self._pending))
            self._pending = bytearray()
        elif self._json:
            self._document(bytes(self._json))
            self._json = bytearray()

    def complete(self, on_complete: Optional[Callable[[str, List[Dict[str, Any]], str], None]]) -> None:
        """Hand the finished assistant message and its reasoning to the replay cache."""
        if self._completed or on_complete is None or not self.total_chars:
            return
        self._completed = True
        try:
            on_complete("".join(self._content), self.tool_calls(), self.text())
        except Exception:  # a cache write must never fail a relayed turn
            pass

    def _line(self, raw: bytes) -> None:
        line = raw.strip()
        if not line or line.startswith(b":") or line.startswith(b"event:"):
            return
        if line.startswith(b"data:"):
            line = line[5:].strip()
        if not line or line == b"[DONE]":
            return
        self._document(line)

    def _capture(self, payload: Any) -> None:
        """Collect the assistant text and tool calls the reasoning belongs to."""
        if not isinstance(payload, dict):
            return
        holder = _first_holder(payload)
        if holder is None:
            return
        content = holder.get("content")
        if isinstance(content, str):
            self._content.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    self._content.append(part["text"])
        calls = holder.get("tool_calls")
        if not isinstance(calls, list):
            return
        for position, call in enumerate(calls):
            if not isinstance(call, dict):
                continue
            index = call.get("index")
            if not isinstance(index, int):
                index = position
            slot = self._tools.setdefault(
                index,
                {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
            )
            if isinstance(call.get("id"), str) and call["id"]:
                slot["id"] = call["id"]
            function = call.get("function")
            if isinstance(function, dict):
                if isinstance(function.get("name"), str) and function["name"]:
                    slot["function"]["name"] = function["name"]
                if isinstance(function.get("arguments"), str):
                    slot.setdefault("_arg_parts", []).append(function["arguments"])

    def tool_calls(self) -> List[Dict[str, Any]]:
        """The assembled tool calls. Argument fragments are joined once, here.

        Concatenating each delta into the slot copied the whole argument string per
        delta: a 100 KB argument in 50-byte pieces moved ~100 MB.
        """
        calls: List[Dict[str, Any]] = []
        for index in sorted(self._tools):
            slot = self._tools[index]
            parts = slot.pop("_arg_parts", None)
            if parts:
                slot["function"]["arguments"] = "".join(parts)
            calls.append(slot)
        return calls

    def observe(self, payload: Any) -> None:
        """Record one already-parsed event (the relay parses each line exactly once)."""
        self._document(None, parsed=payload)

    def _document(self, raw: Optional[bytes], parsed: Any = None) -> None:
        if parsed is None:
            try:
                payload = json.loads(raw.decode("utf-8", errors="replace"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return
        else:
            payload = parsed
        self._capture(payload)
        found = _reasoning_from_payload(payload)
        if not found:
            return
        self.events += 1
        for text, carried in found:
            self.total_chars += len(text)
            for field in carried:
                self.present[field] = self.present.get(field, 0) + 1
            if self.limit <= 0:
                continue
            room = self.limit - self._kept_chars
            if room > 0:
                self._text.append(text[:room])
                self._kept_chars += min(len(text), room)

    def text(self) -> str:
        return "".join(self._text)


def message_reasoning_text(payload: Any) -> str:
    """All reasoning text in a chat response, streamed or not (for capability probes)."""
    return "".join(text for text, _fields in _reasoning_from_payload(payload))


def _reasoning_text(holder: Dict[str, Any]) -> str:
    """The reasoning text a delta/message carries, from any of its three shapes."""
    reasoning_text = holder.get("reasoning")
    if isinstance(reasoning_text, str) and reasoning_text:
        return reasoning_text
    return "".join(detail_texts(holder.get("reasoning_details")))


def _with_reasoning_content(payload: Any) -> bool:
    """Add `reasoning_content` beside a chat `reasoning` string, in place.

    The lane publishes `reasoning` and may send `reasoning_details` only; most
    OpenAI-compatible clients read `reasoning_content`. Nothing is invented: an
    event with no reasoning text keeps its bytes.
    """
    changed = False
    for holder in _holders(payload):
        existing = holder.get("reasoning_content")
        if isinstance(existing, str) and existing:
            continue
        text = _reasoning_text(holder)
        if not text:
            continue
        holder["reasoning_content"] = text
        changed = True
    return changed


def _mirrored_line(line: bytes) -> bytes:
    """Rewrite one SSE line that carries reasoning text, or return it unchanged."""
    stripped = line.strip()
    if not stripped.startswith(b"data:"):
        return line
    data = stripped[5:].strip()
    if not data or data == b"[DONE]":
        return line
    try:
        payload = json.loads(data.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return line
    if not _with_reasoning_content(payload):
        return line
    return b"data: " + json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")


def mirror_reasoning_content(stream: Iterator[bytes], content_type: str) -> Iterator[bytes]:
    """Relay a chat response, adding `reasoning_content` beside `reasoning`.

    The lane publishes OpenRouter-style reasoning (`delta.reasoning`, or
    `delta.reasoning_details` alone) while most OpenAI-compatible clients read
    `reasoning_content`. Lines without reasoning text pass through unchanged, so the
    response stays byte-identical unless it needs the alias.

    Thin wrapper over `relay_chat_stream`: one SSE parser serves the relay, the log
    sink and this alias, so a turn can never be decoded twice.
    """
    yield from relay_chat_stream(stream, content_type, None, mirror=True)


def relay_chat_stream(
    stream: Iterator[bytes],
    content_type: str,
    settings: Optional[Settings] = None,
    model: str = "",
    expect: bool = False,
    on_reasoning: Optional[Callable[[], None]] = None,
    on_complete: Optional[Callable[[str, List[Dict[str, Any]], str], None]] = None,
    mirror: bool = True,
) -> Iterator[bytes]:
    """Relay a chat stream once, logging the reasoning and adding the OpenAI alias.

    Both transforms used to run as separate wrappers, each parsing every `data:` line,
    so a chat turn decoded each event twice. Here one parse feeds the log sink, the
    replay cache and the alias, and lines that need neither still pass through the
    exact bytes the upstream sent.
    """
    sink = ReasoningLog(content_type, getattr(settings, "reasoning_log_max_chars", 4000))
    sse = "text/event-stream" in (content_type or "").lower()

    def reline(raw: bytes, line: bytes) -> bytes:
        stripped = line.strip()
        if not stripped.startswith(b"data:"):
            return line
        data = stripped[5:].strip()
        if not data or data == b"[DONE]":
            return line
        try:
            payload = json.loads(data.decode("utf-8", errors="replace"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return line
        sink.observe(payload)
        if not mirror or not _with_reasoning_content(payload):
            return line
        return b"data: " + json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")

    try:
        if not sse:
            raw = bytearray()
            overflowed = False
            for chunk in stream:
                if overflowed:
                    yield chunk
                    continue
                raw += chunk
                if len(raw) > _JSON_LIMIT:
                    overflowed = True
                    yield bytes(raw)
                    continue
            if overflowed:
                return
            payload = None
            try:
                payload = json.loads(bytes(raw).decode("utf-8", errors="replace"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                yield bytes(raw)
                return
            sink.observe(payload)
            if mirror and _with_reasoning_content(payload):
                yield json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            else:
                yield bytes(raw)
            return

        pending = bytearray()
        for chunk in stream:
            pending += chunk
            while True:
                cut = pending.find(b"\n")
                if cut < 0:
                    break
                line = bytes(pending[:cut])
                del pending[: cut + 1]
                yield reline(b"", line) + b"\n"
            if len(pending) > _SSE_LINE_LIMIT:
                yield bytes(pending)
                pending = bytearray()
        if pending:
            yield reline(b"", bytes(pending))
    finally:
        sink.close()
        sink.complete(on_complete)
        if sink.total_chars and on_reasoning is not None:
            try:
                on_reasoning()
            except Exception:
                pass
        _report_reasoning(sink, settings, model, expect)


def _report_reasoning(
    sink: "ReasoningLog", settings: Optional[Settings], model: str, expect: bool
) -> None:
    """Log what the turn reasoned, never more than the configured cap."""
    if settings is None or not settings.log_reasoning:
        return
    text = sink.text()
    sources = [name for name in REASONING_FIELDS if sink.present.get(name)]
    origin = f", from {'+'.join(sources)}" if sources else ""
    if sink.total_chars:
        shown = text
        if text and sink.total_chars > len(text):
            shown += (
                f"\n[truncated; {sink.total_chars} chars total, "
                f"REASONING_LOG_MAX_CHARS={settings.reasoning_log_max_chars}]"
            )
        log.info(
            "Reasoning text received (%s chars, %s events, model=%s%s):\n%s",
            sink.total_chars,
            sink.events,
            model or "unknown",
            origin,
            shown or "[hidden]",
        )
    elif expect:
        log.info(
            "No reasoning text arrived (model=%s); the lane only emits it on the "
            "attested path with a system message and an effort level",
            model or "unknown",
        )


def order_for_reasoning(
    records: Iterable[Any],
    capability_of,
    max_workers: int = 4,
    probe_budget: int = 0,
) -> List[Any]:
    """Stable order with reasoning-capable keys first.

    `capability_of(record, probe)` must answer from memory or the persisted store when
    `probe` is False, so a normal turn costs nothing. Only when no key is known to
    publish reasoning are up to `probe_budget` unknown keys measured. The database
    order is preserved inside each group and returned unchanged when no key is known.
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

    if not verdicts or all(value is False for value in verdicts.values()):
        return ordered
    # Measured-capable first, unmeasured next, known-incapable last. The last group is
    # where a turn would waste its one chance at reasoning text, so an unmeasured key
    # is always a better bet; the database order is stable inside each group.
    def rank(record) -> int:
        value = verdicts.get(id(record))
        return 0 if value is True else (1 if value is None else 2)

    return sorted(ordered, key=rank)
