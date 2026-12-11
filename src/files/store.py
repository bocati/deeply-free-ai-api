"""Local store for files uploaded through the OpenAI `POST /v1/files` API.

OpenAI-compatible clients (Open WebUI, LibreChat, Cline, …) upload an attachment
once and then reference it from a chat request as
`{"type": "file", "file": {"file_id": "file-…"}}`. The upstream lane accepts no
file parts at all — it 400s the whole turn — so the only way to keep that workflow
working is to hold the bytes here and convert them to text when the request is
forwarded (see `src/proxy/normalize.py`).

Files live on disk under `data/files/` because a chat body can carry megabytes of
base64 and the SQLite pool database is for credentials, not blobs. Metadata sits in
a sidecar JSON file so the store needs no schema migration.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

FILE_ID_RE = re.compile(r"^file-[0-9a-f]{24}$")


@dataclass
class StoredFile:
    id: str
    filename: str
    media_type: str
    bytes: int
    created_at: int
    purpose: str = "assistants"

    def to_openai(self) -> dict:
        return {
            "id": self.id,
            "object": "file",
            "bytes": self.bytes,
            "created_at": self.created_at,
            "filename": self.filename,
            "purpose": self.purpose,
            "status": "processed",
        }


class FileStore:
    """Filesystem-backed attachment store keyed by OpenAI-style `file-…` ids."""

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    # -- paths ---------------------------------------------------------------
    def _data_path(self, file_id: str) -> Path:
        return self.directory / f"{file_id}.bin"

    def _meta_path(self, file_id: str) -> Path:
        return self.directory / f"{file_id}.json"

    @staticmethod
    def is_valid_id(file_id: str) -> bool:
        # Anchored pattern keeps ids path-safe (no separators, no traversal).
        return bool(FILE_ID_RE.match(file_id or ""))

    # -- operations ----------------------------------------------------------
    def add(
        self, filename: str, media_type: str, data: bytes, purpose: str = "assistants"
    ) -> StoredFile:
        file_id = f"file-{secrets.token_hex(12)}"
        record = StoredFile(
            id=file_id,
            filename=(filename or "attachment").strip() or "attachment",
            media_type=(media_type or "application/octet-stream").strip() or "application/octet-stream",
            bytes=len(data),
            created_at=int(time.time()),
            purpose=(purpose or "assistants").strip() or "assistants",
        )
        self._data_path(file_id).write_bytes(data)
        self._meta_path(file_id).write_text(
            json.dumps(
                {
                    "filename": record.filename,
                    "media_type": record.media_type,
                    "bytes": record.bytes,
                    "created_at": record.created_at,
                    "purpose": record.purpose,
                }
            ),
            encoding="utf-8",
        )
        return record

    def get(self, file_id: str) -> StoredFile | None:
        if not self.is_valid_id(file_id):
            return None
        meta_path = self._meta_path(file_id)
        if not meta_path.exists():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return StoredFile(
            id=file_id,
            filename=str(meta.get("filename") or "attachment"),
            media_type=str(meta.get("media_type") or "application/octet-stream"),
            bytes=int(meta.get("bytes") or 0),
            created_at=int(meta.get("created_at") or 0),
            purpose=str(meta.get("purpose") or "assistants"),
        )

    def read(self, file_id: str) -> bytes | None:
        if not self.is_valid_id(file_id):
            return None
        path = self._data_path(file_id)
        try:
            return path.read_bytes()
        except OSError:
            return None

    def resolve(self, file_id: str):
        """Return (filename, media_type, bytes) for the request normalizer."""
        record = self.get(file_id)
        if record is None:
            return None
        data = self.read(file_id)
        if data is None:
            return None
        return record.filename, record.media_type, data

    def delete(self, file_id: str) -> bool:
        if not self.is_valid_id(file_id):
            return False
        try:
            self._data_path(file_id).unlink()
            removed = True
        except OSError:
            removed = False
        try:
            self._meta_path(file_id).unlink()
        except OSError:
            pass
        return removed

    def prune(self, max_age_seconds: float, now: float | None = None) -> int:
        """Delete attachments older than `max_age_seconds`; returns how many went.

        Uploaded files are never referenced again once a conversation is over, so
        without this they accumulate on disk for the life of the install.
        """
        if max_age_seconds <= 0:
            return 0
        cutoff = (time.time() if now is None else now) - max_age_seconds
        removed = 0
        for meta_path in self.directory.glob("file-*.json"):
            record = self.get(meta_path.stem)
            if record is None:
                continue
            if record.created_at < cutoff and self.delete(record.id):
                removed += 1
        # A crash between the data and metadata write can strand a body with no
        # sidecar; nothing can list or address it, so it is unreachable forever.
        for data_path in self.directory.glob("file-*.bin"):
            if not self._meta_path(data_path.stem).exists():
                try:
                    if data_path.stat().st_mtime < cutoff:
                        data_path.unlink()
                        removed += 1
                except OSError:
                    continue
        return removed

    def list(self, purpose: str | None = None) -> list[StoredFile]:
        records: list[StoredFile] = []
        for meta_path in sorted(self.directory.glob("file-*.json")):
            record = self.get(meta_path.stem)
            if record is not None and (purpose is None or record.purpose == purpose):
                records.append(record)
        records.sort(key=lambda r: r.created_at)
        return records
