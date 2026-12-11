"""Normalise an OpenAI-compatible chat body into the shapes the DeepAI lane accepts.

The lane is the desktop client's own transport, so it models exactly what that
client sends and answers a generic `400 invalid_request_error` ("The model
provider rejected this request. Try reducing the conversation or attachments, or
choose another model.") for anything else. Measured against the live upstream
(November 2026):

* images — only `{"type": "image_url", "image_url": {"url": "<data URL>"}}` is
  understood. `{"type": "input_image", ...}` and Anthropic's
  `{"type": "image", "source": {...}}` are rejected with that 400, and a bare
  string `image_url` is accepted but ignored.
* files — `{"type": "file", ...}` is rejected with that 400. The desktop client
  never sends file bytes to a model at all: it stores the upload and gives the
  model a *text* handle naming the file and its path, so the model reads it with
  its own tools (see `fileHandleText` in @deepseek-ai/dsh-llm). This proxy has no
  tools to offer, so it extracts the text itself and inlines it.
* audio — `{"type": "input_audio", ...}` is rejected with that 400.
* assistant turns — routes listed in `REASONING_REPLAY_MODELS` expect a
  `reasoning_content` string on every assistant message when the conversation is
  replayed; the desktop client restores it from the client's `reasoning` /
  `reasoning_details` fields before forwarding.

Everything here is byte-preserving when nothing needs rewriting: the same `bytes`
object is returned, so the retry loop keeps reusing one snapshot. Like the
desktop client, the request image budget is enforced (per-image bytes, aggregate
bytes, retained count); images beyond a budget become a short text placeholder
instead of being sent, because one oversized image fails the whole request.
"""

from __future__ import annotations

import base64
import binascii
import html
import io
import json
import logging
import re
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import httpx

from src.config import Settings
from src.proxy import images, replay
from src.proxy.reasoning import detail_texts

log = logging.getLogger(__name__)

# Image media types the lane's providers accept. Anything else is passed through
# with its declared type: the upstream decides, and a rejection is not something
# this proxy can improve on.
ACCEPTED_IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")

# Text-like inputs are inlined verbatim; these are the types and extensions
# treated as text without asking.
TEXT_MEDIA_TYPE_PREFIXES = ("text/",)
TEXT_MEDIA_TYPES = {
    "application/json",
    "application/xml",
    "application/x-yaml",
    "application/yaml",
    "application/javascript",
    "application/typescript",
    "application/x-httpd-php",
    "application/sql",
    "application/toml",
    "application/x-sh",
}
TEXT_EXTENSIONS = {
    ".txt",
    ".text",
    ".md",
    ".markdown",
    ".rst",
    ".csv",
    ".tsv",
    ".json",
    ".jsonl",
    ".ndjson",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
    ".env",
    ".log",
    ".xml",
    ".html",
    ".htm",
    ".css",
    ".scss",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".py",
    ".rb",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".hpp",
    ".cs",
    ".php",
    ".swift",
    ".lua",
    ".pl",
    ".r",
    ".sql",
    ".sh",
    ".bash",
    ".zsh",
    ".ps1",
    ".bat",
    ".cmd",
    ".dockerfile",
    ".gitignore",
    ".diff",
    ".patch",
    ".srt",
    ".vtt",
}

_PDF_MEDIA_TYPE = "application/pdf"
_DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

# --- content-part classifier -------------------------------------------------

_IMAGE_PART_TYPES = {"image_url", "image", "input_image", "image_base64"}
_FILE_PART_TYPES = {"file", "input_file", "document"}
_AUDIO_PART_TYPES = {"input_audio", "audio", "audio_url"}
_VIDEO_PART_TYPES = {"video_url", "video", "input_video"}
_TEXT_PART_TYPES = {"text", "input_text"}


@dataclass
class NormalizationReport:
    """What the normalizer changed, for one INFO log line and for tests."""

    changed: bool = False
    images_sent: int = 0
    images_offloaded: int = 0
    images_inlined: int = 0
    images_resized: int = 0
    images_dropped: int = 0
    files_as_text: int = 0
    files_unreadable: int = 0
    audio_dropped: int = 0
    replayed_reasoning: int = 0
    reasoning_placeholders: int = 0
    notes: List[str] = field(default_factory=list)

    def note(self, text: str) -> None:
        if len(self.notes) < 8 and text not in self.notes:
            self.notes.append(text)

    def summary(self) -> str:
        parts: List[str] = []
        if self.images_sent:
            parts.append(f"images={self.images_sent}")
        if self.images_offloaded:
            parts.append(f"images_offloaded={self.images_offloaded}")
        if self.images_inlined:
            parts.append(f"images_inlined={self.images_inlined}")
        if self.images_resized:
            parts.append(f"images_resized={self.images_resized}")
        if self.images_dropped:
            parts.append(f"images_dropped={self.images_dropped}")
        if self.files_as_text:
            parts.append(f"files_text={self.files_as_text}")
        if self.files_unreadable:
            parts.append(f"files_unreadable={self.files_unreadable}")
        if self.audio_dropped:
            parts.append(f"audio_dropped={self.audio_dropped}")
        if self.replayed_reasoning:
            parts.append(f"replayed_reasoning={self.replayed_reasoning}")
        if self.reasoning_placeholders:
            parts.append(f"reasoning_placeholders={self.reasoning_placeholders}")
        if self.notes:
            parts.append("notes=" + ", ".join(self.notes))
        return " ".join(parts) or "unchanged"


@dataclass
class _Image:
    url: str
    detail: Optional[str] = None


# --- small helpers -----------------------------------------------------------


def _human_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def sniff_image_type(data: bytes) -> Optional[str]:
    """Return the magic-byte media type of a supported image, or None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _split_data_url(url: str) -> Optional[Tuple[str, str]]:
    """Split `data:<mime>[;param];base64,<payload>` into (mime, payload)."""
    if not url.startswith("data:"):
        return None
    # `find`-based split: `url[5:].partition(",")` copies the whole multi-MiB payload
    # twice, once only to recover a ten-byte MIME.
    comma = url.find(",", 5)
    if comma < 0:
        return None
    header = url[5:comma]
    payload = url[comma + 1:]
    params = [p.strip().lower() for p in header.split(";") if p.strip()]
    mime = params[0] if params and "/" in params[0] else "text/plain"
    if "base64" not in params:
        # Percent-encoded data URL: not an image encoding any client uses.
        return mime, ""
    return mime, payload.strip()


def _base64_raw_size(payload: str) -> int:
    """Decoded byte count of a base64 payload without decoding it."""
    end = len(payload)
    while end and payload[end - 1] == "=":
        end -= 1
    return (end * 3) // 4


def _decode_base64(payload: str) -> bytes:
    try:
        return base64.b64decode(payload, validate=False)
    except (binascii.Error, ValueError):
        return b""


def _normalize_image_url(url: str) -> str:
    return url.strip()


# --- remote image fetching ---------------------------------------------------


_REMOTE_CACHE_LIMIT = 16
_remote_cache: Dict[str, Optional[str]] = {}


def _http_client(settings: Settings) -> httpx.Client:
    return httpx.Client(
        timeout=httpx.Timeout(
            connect=min(5.0, settings.remote_image_timeout_seconds),
            read=settings.remote_image_timeout_seconds,
            write=5.0,
            pool=5.0,
        ),
        follow_redirects=True,
        headers={"Accept": "image/*", "User-Agent": "Deeply-free-AI-API"},
    )


def fetch_image_as_data_url(url: str, settings: Settings) -> Optional[str]:
    """Fetch an http(s) image once per process and return it as a data URL.

    The lane's client never sends a remote URL to the model, and inlining here
    removes a second dependency on the upstream's own fetcher (which silently
    drops images it cannot retrieve) while bounding the bytes we forward.
    """
    if url in _remote_cache:
        return _remote_cache[url]
    limit = settings.request_image_max_bytes
    result: Optional[str] = None
    try:
        with _http_client(settings) as client:
            with client.stream("GET", url) as response:
                if response.status_code < 200 or response.status_code >= 300:
                    log.info("Remote image fetch failed (status=%s): %s", response.status_code, _short_url(url))
                    return None
                chunks: List[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > limit:
                        log.info(
                            "Remote image larger than REQUEST_IMAGE_MAX_BYTES (%s): %s",
                            _human_bytes(limit),
                            _short_url(url),
                        )
                        return None
                    chunks.append(chunk)
                data = b"".join(chunks)
                declared = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
    except (httpx.HTTPError, OSError) as e:
        log.info("Remote image fetch error (%s): %s", type(e).__name__, _short_url(url))
        return None
    sniffed = sniff_image_type(data)
    mime = sniffed or (declared if declared.startswith("image/") else None)
    if mime is None or not data:
        return None
    result = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
    if len(_remote_cache) >= _REMOTE_CACHE_LIMIT:
        _remote_cache.pop(next(iter(_remote_cache)), None)
    _remote_cache[url] = result
    return result


def _short_url(url: str, limit: int = 120) -> str:
    return url if len(url) <= limit else url[: limit - 3] + "..."


def clear_remote_image_cache() -> None:
    """Drop cached remote images (tests, or a settings change)."""
    _remote_cache.clear()


# --- file text extraction ----------------------------------------------------


def _looks_textual(name: str, media_type: str) -> bool:
    media = (media_type or "").lower()
    if media.startswith(TEXT_MEDIA_TYPE_PREFIXES) or media in TEXT_MEDIA_TYPES:
        return True
    lower = (name or "").lower()
    return any(lower.endswith(ext) for ext in TEXT_EXTENSIONS)


# Bounds for dependency-free document extraction (decompression bombs).
_MAX_DOCX_XML_BYTES = 8 * 1024 * 1024
_MAX_PDF_STREAM_BYTES = 4 * 1024 * 1024

_PDF_TEXT_OPERATOR_RE = re.compile(rb"\((?:\\.|[^\\()])*\)\s*Tj|\[(?:[^\[\]]*)\]\s*TJ", re.S)
_PDF_STRING_RE = re.compile(rb"\((?:\\.|[^\\()])*\)", re.S)


def _pdf_unescape(raw: bytes) -> str:
    out = bytearray()
    i = 0
    while i < len(raw):
        byte = raw[i]
        if byte != 0x5C:  # backslash
            out.append(byte)
            i += 1
            continue
        i += 1
        if i >= len(raw):
            break
        escape = raw[i]
        simple = {0x6E: b"\n", 0x72: b"\r", 0x74: b"\t", 0x62: b"\b", 0x66: b"\f"}
        if escape in simple:
            out += simple[escape]
            i += 1
        elif escape in b"()\\":
            out.append(escape)
            i += 1
        elif 0x30 <= escape <= 0x37:
            digits = raw[i : i + 3]
            octal = re.match(rb"[0-7]{1,3}", digits)
            if octal:
                out.append(int(octal.group(0), 8) & 0xFF)
                i += len(octal.group(0))
            else:
                i += 1
        else:
            i += 1
    return out.decode("latin-1", errors="replace")


def extract_pdf_text(data: bytes) -> str:
    """Best-effort text layer extraction from a PDF, without a dependency.

    Content streams are inflated with zlib and their show-text operators
    (`(text) Tj`, `[..] TJ`) collected. Scanned PDFs have no text layer and
    return "" so the caller can say so instead of pretending.
    """
    pieces: List[str] = []
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.S):
        raw = match.group(1)
        inflated = None
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                # Bounded inflate: a stream bomb must not allocate its full output.
                inflater = zlib.decompressobj(wbits)
                inflated = inflater.decompress(raw, _MAX_PDF_STREAM_BYTES)
                break
            except zlib.error:
                continue
        candidate = inflated if inflated is not None else raw
        if b"Tj" not in candidate and b"TJ" not in candidate:
            continue
        for op in _PDF_TEXT_OPERATOR_RE.finditer(candidate):
            text = "".join(_pdf_unescape(s.group(0)[1:-1]) for s in _PDF_STRING_RE.finditer(op.group(0)))
            if text:
                pieces.append(text)
        if sum(len(p) for p in pieces) > 400_000:
            break
    joined = "\n".join(piece for piece in pieces if piece.strip())
    # PDF text operators emit one visual line at a time; keep it readable.
    return re.sub(r"\n{3,}", "\n\n", joined).strip()


def extract_docx_text(data: bytes) -> str:
    """Extract paragraph text from a .docx (zip + document.xml), no dependency."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            info = archive.getinfo("word/document.xml")
            # Deflate reaches ~1000:1; a 1 MiB .docx could otherwise expand to 1 GiB.
            if info.file_size > _MAX_DOCX_XML_BYTES:
                return ""
            xml = archive.read(info)
    except (KeyError, zipfile.BadZipFile, OSError):
        return ""
    # Paragraph and break tags become newlines before tags are stripped.
    xml = re.sub(rb"</w:p>", b"\n", xml)
    xml = re.sub(rb"<w:br\s*/>", b"\n", xml)
    xml = re.sub(rb"<w:tab\s*/>", b"\t", xml)
    text = re.sub(rb"<[^>]+>", b"", xml)
    return html.unescape(text.decode("utf-8", errors="replace")).strip()


def extract_text_from_file(name: str, media_type: str, data: bytes, settings: Settings) -> Optional[str]:
    """Return inlined text for a file attachment, or None when it is unreadable."""
    media = (media_type or "").lower()
    if media == _PDF_MEDIA_TYPE or (name or "").lower().endswith(".pdf"):
        text = extract_pdf_text(data)
        if not text:
            return None
        return _truncate_text(text, settings)
    if media == _DOCX_MEDIA_TYPE or (name or "").lower().endswith(".docx"):
        text = extract_docx_text(data)
        if not text:
            return None
        return _truncate_text(text, settings)
    if _looks_textual(name, media):
        # Decode only what can survive the cap: UTF-8 is at most 4 bytes per char, so
        # this bounds a 20 MiB attachment to the ~200k chars actually kept.
        limit = max(0, int(getattr(settings, "file_text_max_chars", 200_000)))
        head = data[: limit * 4] if limit else data
        try:
            text = head.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = head.decode("latin-1", errors="replace")
        if not text.strip():
            return None
        return _truncate_text(text, settings)
    return None


def _truncate_text(text: str, settings: Settings) -> str:
    limit = settings.file_text_max_chars
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n\n[truncated at {limit} characters]"


# --- content part conversion -------------------------------------------------


def _image_from_part(part: Dict[str, Any]) -> Optional[_Image]:
    """Read one image-bearing content part into (url, detail), whatever its shape."""
    declared_detail = part.get("detail") if isinstance(part.get("detail"), str) else None

    source = part.get("image_url")
    if isinstance(source, str) and source.strip():
        return _Image(_normalize_image_url(source), declared_detail)
    if isinstance(source, dict):
        url = source.get("url")
        if isinstance(url, str) and url.strip():
            detail = source.get("detail") if isinstance(source.get("detail"), str) else declared_detail
            return _Image(_normalize_image_url(url), detail)
        return None
    # {"type": "image_url", "url": "..."} and similar flattened shapes.
    url = part.get("url")
    if isinstance(url, str) and url.strip():
        return _Image(_normalize_image_url(url), declared_detail)
    # Anthropic: {"type": "image", "source": {...}}
    source = part.get("source")
    if isinstance(source, dict):
        kind = (source.get("type") or "").lower()
        if kind == "base64":
            data = source.get("data")
            media = source.get("media_type") or source.get("mime_type") or "image/png"
            if isinstance(data, str) and data.strip():
                return _Image(f"data:{media};base64,{data.strip()}", declared_detail)
        elif kind in {"url", "image_url"}:
            url = source.get("url")
            if isinstance(url, str) and url.strip():
                return _Image(_normalize_image_url(url), declared_detail)
    # {"type": "image", "data": "<base64>", "mimeType"/"media_type": ...}
    for data_key in ("data", "base64", "image_base64"):
        payload = part.get(data_key)
        if isinstance(payload, str) and len(payload) > 32:
            media = part.get("mimeType") or part.get("mime_type") or part.get("media_type") or "image/png"
            if isinstance(media, str) and media.startswith("image/"):
                return _Image(f"data:{media};base64,{payload.strip()}", declared_detail)
    return None


def _read_file_part(part: Dict[str, Any]) -> Tuple[Optional[str], str, Optional[bytes], Optional[str]]:
    """Read a file-bearing part into (name, media_type, bytes|None, file_id|None)."""
    holder = part.get("file")
    if not isinstance(holder, dict):
        holder = part
    name = holder.get("filename") or holder.get("name") or holder.get("file_name") or ""
    media = (
        holder.get("mime_type")
        or holder.get("media_type")
        or holder.get("content_type")
        or part.get("mime_type")
        or "application/octet-stream"
    )
    name = str(name) if name else "attachment"
    media = str(media)
    if not media or media == "text/plain" and name.lower().endswith((".pdf", ".docx")):
        media = "application/octet-stream"
    # Responses-style file_data / Anthropic document source / data URL string
    for key in ("file_data", "data", "file_content", "base64"):
        value = holder.get(key)
        if isinstance(value, str) and value:
            split = _split_data_url(value)
            if split is not None:
                mime, payload = split
                if mime and mime != "text/plain" and "/" in mime:
                    media = mime
                if payload:
                    return name, media, _decode_base64(payload), None
            else:
                return name, media, _decode_base64(value.strip()), None
    source = holder.get("source")
    if isinstance(source, dict):
        kind = (source.get("type") or "").lower()
        if kind == "base64":
            media = str(source.get("media_type") or media)
            payload = source.get("data")
            if isinstance(payload, str) and payload:
                return name, media, _decode_base64(payload), None
        elif kind == "text":
            payload = source.get("data")
            if isinstance(payload, str):
                return name, "text/plain", payload.encode("utf-8"), None
        elif kind == "url":
            url = source.get("url")
            if isinstance(url, str) and url:
                return name, media, None, url
    file_id = holder.get("file_id") or part.get("file_id")
    if isinstance(file_id, str) and file_id:
        return name, media, None, file_id
    return name, media, None, None


def _file_placeholder(name: str, media: str, size: int, reason: str) -> str:
    return (
        f"[file attachment \"{name}\" ({_human_bytes(size)}, {media}) could not be read: {reason}. "
        "Ask the user to paste the content if it is needed.]"
    )


def _text_part(text: str) -> Dict[str, Any]:
    return {"type": "text", "text": text}


def _file_as_text_block(name: str, media: str, text: str) -> str:
    return f'[file attachment "{name}" ({media}) inlined as text]\n{text}'


def _fetch_bytes(url: str, settings: Settings, limit: int) -> Optional[Tuple[bytes, str]]:
    """Download a remote attachment, bounded by `limit` bytes. Returns (data, mime)."""
    try:
        with _http_client(settings) as client:
            with client.stream("GET", url) as response:
                if response.status_code < 200 or response.status_code >= 300:
                    return None
                chunks: List[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > limit:
                        return None
                    chunks.append(chunk)
                media = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
    except (httpx.HTTPError, OSError):
        return None
    return b"".join(chunks), media


# --- reasoning replay --------------------------------------------------------

# A conversation replayed to a route that needs `reasoning_content` supplies it in
# one of the shapes other providers use; the lane only reads `reasoning_content`.
def _client_reasoning(message: Dict[str, Any]) -> str:
    """Reasoning text the client itself carried for this assistant turn."""
    existing = message.get("reasoning_content")
    if isinstance(existing, str) and existing.strip():
        return existing
    reasoning = message.get("reasoning")
    if isinstance(reasoning, str) and reasoning.strip():
        return reasoning
    details = message.get("reasoning_details")
    if isinstance(details, list):
        text = "".join(detail_texts(details))
        if text.strip():
            return text
    return ""


def apply_reasoning_replay(
    payload: Dict[str, Any], model: str, models: Iterable[str], report: NormalizationReport
) -> bool:
    """Restore `reasoning_content` on assistant turns for replay-required models.

    The lane disables reasoning for a conversation as soon as one replayed assistant
    turn has a missing or empty `reasoning_content`, even with an explicit effort
    (measured 2026-12-11). So every assistant turn gets a *non-empty* value: the
    client's own text, the reasoning this proxy recorded when it served that message,
    or a minimal placeholder for history it never saw.
    """
    if model not in models:
        return False
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return False
    changed = False
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        existing = message.get("reasoning_content")
        if isinstance(existing, str) and existing:
            # A non-empty value is what keeps the lane reasoning; keep it byte for byte.
            continue
        text = _client_reasoning(message)
        placeholder = False
        if not text:
            cached = replay.lookup(model, message)
            text = cached or replay.PLACEHOLDER
            placeholder = not cached
        if message.get("reasoning_content") == text:
            continue
        message["reasoning_content"] = text
        if placeholder:
            report.reasoning_placeholders += 1
        else:
            report.replayed_reasoning += 1
        changed = True
    if changed:
        report.changed = True
    return changed


# --- the request walk --------------------------------------------------------


def _converted_parts(
    parts: List[Any],
    settings: Settings,
    report: NormalizationReport,
    resolver: Optional[Callable[[str], Optional[Tuple[str, str, bytes]]]],
    slots: List[Tuple[List[Any], int, _Image]],
) -> None:
    """Rewrite one message's content parts in place."""
    for index, part in enumerate(parts):
        if isinstance(part, str):
            continue
        if not isinstance(part, dict):
            parts[index] = _text_part(str(part))
            continue
        kind = str(part.get("type") or "").lower()

        if kind in _TEXT_PART_TYPES or (not kind and isinstance(part.get("text"), str)):
            text = part.get("text")
            parts[index] = _text_part("" if text is None else str(text))
            continue

        if kind in _IMAGE_PART_TYPES:
            image = _image_from_part(part)
            if image is None:
                report.images_dropped += 1
                report.note("unreadable image part")
                parts[index] = _text_part("[image attachment could not be read]")
                continue
            slots.append((parts, index, image))
            continue

        if kind in _FILE_PART_TYPES:
            name, media, data, ref = _read_file_part(part)
            if data is None and ref and not ref.startswith(("http://", "https://")):
                if resolver is not None:
                    resolved = resolver(ref)
                    if resolved is not None:
                        stored_name, stored_media, stored = resolved
                        name, media, data = stored_name or name, stored_media or media, stored
                if data is None:
                    report.files_unreadable += 1
                    report.note("unknown file_id")
                    parts[index] = _text_part(
                        f'[file attachment "{name}" ({media}) is referenced by id {ref}, which this '
                        "proxy does not hold. Upload it again with the file content inline.]"
                    )
                    continue
            elif data is None and ref:
                fetched = _fetch_bytes(ref, settings, settings.request_images_total_bytes)
                if fetched is not None:
                    data, fetched_media = fetched
                    media = fetched_media or media
            if data is None:
                report.files_unreadable += 1
                parts[index] = _text_part(_file_placeholder(name, media, 0, "no content was sent"))
                continue
            text = extract_text_from_file(name, media, data, settings)
            if text is None:
                report.files_unreadable += 1
                reason = (
                    "it has no extractable text layer"
                    if media == _PDF_MEDIA_TYPE or name.lower().endswith(".pdf")
                    else "its format cannot be converted to text"
                )
                parts[index] = _text_part(_file_placeholder(name, media, len(data), reason))
                continue
            report.files_as_text += 1
            parts[index] = _text_part(_file_as_text_block(name, media, text))
            continue

        if kind in _AUDIO_PART_TYPES:
            report.audio_dropped += 1
            report.note("audio dropped")
            parts[index] = _text_part("[audio attachment omitted: this lane accepts text and images only]")
            continue

        if kind in _VIDEO_PART_TYPES:
            report.audio_dropped += 1
            report.note("video dropped")
            parts[index] = _text_part("[video attachment omitted: this lane accepts text and images only]")
            continue

        # Unknown part types make the lane answer a generic 400, so drop them and
        # leave a marker instead of failing the whole turn.
        report.note(f"dropped part type {kind or 'untyped'}")
        parts[index] = _text_part(f"[{kind or 'untyped'} content omitted]")
    return None


def _apply_image_budgets(
    slots: List[Tuple[List[Any], int, _Image]],
    settings: Settings,
    report: NormalizationReport,
) -> None:
    """Enforce the per-image / aggregate / count budgets the desktop client uses.

    Budgets exist because a single oversized image is enough to make the provider
    reject the request; the client therefore replaces the oldest images with a text
    placeholder rather than sending them. Same rule here, oldest first.
    """
    sizes: List[int] = []
    notes: List[Tuple[List[Any], int, str]] = []
    newest = len(slots) - 1
    for slot_index, (parts, index, image) in enumerate(slots):
        data_url = image.url
        if data_url.startswith("data:"):
            split = _split_data_url(data_url)
            payload = split[1] if split else ""
            declared = split[0] if split else "image/*"
            # Twelve magic bytes are enough to identify the type; decoding the whole
            # multi-MiB payload here cost 1.75x its size on every image, every turn.
            sniffed = sniff_image_type(_decode_base64(payload[:24])) if payload else None
            raw = b""
            if sniffed and sniffed != declared:
                image.url = f"data:{sniffed};base64,{payload}"
            if declared not in ACCEPTED_IMAGE_TYPES and sniffed is None:
                report.note(f"image type {declared}")
            if payload and settings.request_image_max_pixels:
                # The lane tokenises up to ~1.6 MP and discards the rest, so scaling to
                # that budget costs the model nothing and saves the upload; it also lets
                # an image that would be dropped for its byte size travel anyway.
                budget = (
                    settings.request_image_low_detail_pixels
                    if (image.detail or "").lower() == "low"
                    else settings.request_image_max_pixels
                )
                # Older copies of a conversation are context, not the subject of the
                # turn: keep them at the cheap budget so a long agent loop does not pay
                # full prompt tokens for every screenshot it has already looked at.
                history_budget = settings.request_image_history_pixels
                if slot_index != newest and history_budget:
                    budget = min(budget, history_budget)
                shrunk = images.shrink(
                    _decode_base64(payload),
                    sniffed or declared,
                    max_pixels=budget,
                    max_bytes=settings.request_image_max_bytes,
                )
                if shrunk is not None:
                    payload = base64.b64encode(shrunk["data"]).decode("ascii")
                    image.url = f"data:{shrunk['media_type']};base64,{payload}"
                    raw = shrunk["data"]
                    report.images_resized += 1
                    report.note(
                        "image {}x{} -> {}x{}".format(
                            shrunk["original_size"][0],
                            shrunk["original_size"][1],
                            shrunk["size"][0],
                            shrunk["size"][1],
                        )
                    )
                    notes.append((parts, index, shrunk["note"]))
            sizes.append(len(raw) if raw else _base64_raw_size(payload))


        elif data_url.startswith(("http://", "https://")):
            inlined = fetch_image_as_data_url(data_url, settings) if settings.inline_remote_images else None
            if inlined:
                image.url = inlined
                split = _split_data_url(inlined)
                sizes.append(_base64_raw_size(split[1] if split else ""))
                report.images_inlined += 1
            else:
                # Keep the URL: the upstream does fetch some of them itself.
                report.note("remote image not inlined")
                sizes.append(0)
        else:
            sizes.append(0)

    total = 0
    kept: set[int] = set()
    # Walk newest-first so the survivors are the newest images that still fit, which
    # is what "offload the oldest images" means once a budget is exceeded.
    for position in range(len(sizes) - 1, -1, -1):
        size = sizes[position]
        if size > settings.request_image_max_bytes:
            report.note("image over per-image byte cap")
            continue
        if total + size > settings.request_images_total_bytes:
            report.note("image budget exceeded")
            continue
        if len(kept) + 1 > settings.request_image_max_count:
            report.note("image count budget exceeded")
            continue
        kept.add(position)
        total += size

    for position, (parts, index, image) in enumerate(slots):
        if position not in kept:
            media = ""
            if image.url.startswith("data:"):
                media = (_split_data_url(image.url) or ("", ""))[0]
            report.images_offloaded += 1
            parts[index] = _text_part(
                f"[image omitted to fit the request image budget ({media or 'image'}, "
                f"{_human_bytes(sizes[position])}). Ask for it again if it matters.]"
            )
            continue
        canonical: Dict[str, Any] = {"type": "image_url", "image_url": {"url": image.url}}
        if image.detail:
            canonical["image_url"]["detail"] = image.detail
        parts[index] = canonical
        report.images_sent += 1

    # A rescaled image keeps its coordinates usable: insert the client's own mapping
    # note before it, newest-last so earlier indices stay valid.
    for parts, index, note in sorted(notes, key=lambda entry: entry[1], reverse=True):
        parts.insert(index, _text_part(note))


def _has_system_message(messages: List[Any]) -> bool:
    for message in messages:
        if not isinstance(message, dict):
            continue
        if str(message.get("role") or "").lower() in {"system", "developer"}:
            return True
    return False


def normalize_chat_request(
    body: bytes,
    settings: Settings,
    *,
    resolver: Optional[Callable[[str], Optional[Tuple[str, str, bytes]]]] = None,
) -> Tuple[bytes, NormalizationReport]:
    """Return the body to forward plus a report of what changed.

    The input `bytes` object is returned unchanged (identity preserved) when the
    request already matches what the lane accepts, so the caller can keep reusing
    one snapshot across key attempts.
    """
    report = NormalizationReport()
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return body, report
    if not isinstance(payload, dict):
        return body, report

    model = payload.get("model")
    model_name = model.replace("deepai/", "", 1) if isinstance(model, str) else ""

    messages = payload.get("messages")
    if not isinstance(messages, list):
        return body, report

    slots: List[Tuple[List[Any], int, _Image]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        parts = list(content)
        _converted_parts(parts, settings, report, resolver, slots)
        # A content array that ends up empty is not something the lane accepts.
        if not parts:
            report.changed = True
        message["content"] = parts if parts else ""

    if slots:
        _apply_image_budgets(slots, settings, report)

    # The lane's attested path (reasoning text, image pixels) refuses a chat body
    # with no system message: 400 "This request cannot be accepted." The desktop app
    # always sends one, so a minimal preamble keeps clients that send none working.
    if not _has_system_message(messages):
        messages.insert(0, {"role": "system", "content": settings.image_system_preamble})
        report.note("added a system message (the attested chat path needs one)")

    changed = (
        report.changed
        or report.images_resized > 0
        or report.images_inlined > 0
        or report.images_offloaded > 0
        or bool(report.files_as_text)
        or bool(report.files_unreadable)
        or bool(report.audio_dropped)
    )
    if apply_reasoning_replay(payload, model_name, settings.replay_reasoning_models, report):
        changed = True
    if report.notes:
        changed = True

    if not changed:
        return body, report
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), report
