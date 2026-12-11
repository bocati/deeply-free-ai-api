"""The key pool's SQLite database — stdlib `sqlite3`, no external driver.

One process, one file, one connection guarded by a lock. SQLite calls are tens of
microseconds, so serialising them costs far less than the bookkeeping of a pool,
and it keeps the dashboard writer and the proxy readers on a single, consistent
connection.

Two pragmas matter for what this database holds (API keys):

- `secure_delete = ON` zeroes a deleted row's page immediately. It is a
  **per-connection** setting, which is why it must be applied here and not just
  around a `DELETE`: a driver that opens a new connection per statement (as
  `libsql-client` did) applies it to a connection it then throws away, leaving the
  key bytes recoverable in free pages.
- `journal_mode = WAL` keeps a dashboard write from blocking the proxy's read, and
  lets `wal_checkpoint(TRUNCATE)` actually drop the write-ahead log.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional, Union

log = logging.getLogger(__name__)

SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS api_keys (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      api_key TEXT NOT NULL UNIQUE,
      label TEXT,
      enabled INTEGER NOT NULL DEFAULT 1,
      created_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_api_keys_enabled_id ON api_keys(enabled, id)",
)

# Rows are renumbered through a gap so per-row updates cannot collide with ids that
# are still in place.
_ID_SHIFT = 1_000_000


@dataclass(slots=True)
class Result:
    """What one statement produced. Shape is fixed, so callers never guess."""

    rows: list[tuple] = field(default_factory=list)
    rows_affected: int = 0
    last_insert_rowid: Optional[int] = None


class Database:
    """Local SQLite file used for the API key pool."""

    def __init__(self, path: Union[str, Path]):
        self.path = _as_path(path)
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        if self.path != Path(":memory:"):
            self.path.parent.mkdir(parents=True, exist_ok=True)

    # -- connection ----------------------------------------------------------
    @property
    def connection(self) -> sqlite3.Connection:
        if self._conn is None:
            self.connect()
        assert self._conn is not None
        return self._conn

    def connect(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            conn = sqlite3.connect(
                str(self.path),
                timeout=5.0,
                isolation_level=None,  # autocommit; transactions are explicit
                check_same_thread=False,
            )
            conn.execute("PRAGMA secure_delete = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            if self.path != Path(":memory:"):
                conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            self._conn = conn
            self.init_schema()

    def init_schema(self) -> None:
        with self._lock:
            for stmt in SCHEMA_SQL:
                self.connection.execute(stmt)

    # -- statements ----------------------------------------------------------
    def execute(self, sql: str, params: Iterable[Any] | None = None) -> Result:
        with self._lock:
            cursor = self.connection.execute(sql, list(params or ()))
            try:
                if cursor.description is not None:
                    return Result(rows=cursor.fetchall())
                return Result(
                    rows_affected=max(cursor.rowcount, 0),
                    last_insert_rowid=cursor.lastrowid,
                )
            finally:
                cursor.close()

    def transaction(self):
        """`with db.transaction():` — every statement inside commits or rolls back."""
        return _Transaction(self)

    # -- credential hygiene --------------------------------------------------
    def purge_deleted_data(self, *, compact: bool = True) -> None:
        """Make deleted key bytes unrecoverable from the database file and its WAL.

        `secure_delete = ON` (per connection, applied in `connect`) already zeroes the
        page a `DELETE` frees, which is the inline guarantee. The checkpoint then
        drops the write-ahead log that still holds the pre-delete image — cheap and
        worth doing synchronously. `compact` adds a VACUUM, which rewrites the whole
        file: correct, but it holds the database lock, so a caller that deletes keys
        one at a time should leave it for a batch.
        """
        with self._lock:
            if compact:
                self.connection.execute("VACUUM")
            self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def compact_api_key_ids(self) -> int:
        """Renumber keys to 1..N in id order and reset the autoincrement counter.

        Rotation uses `ORDER BY id ASC` and the renumbering walks that same order, so
        the proxy's deterministic key order is unchanged. Returns the row count.
        """
        with self._lock:
            rows = self.connection.execute("SELECT id FROM api_keys ORDER BY id ASC").fetchall()
            ids = [int(row[0]) for row in rows]
            if ids != list(range(1, len(ids) + 1)):
                with self.transaction():
                    self.connection.execute("UPDATE api_keys SET id = id + ?", (_ID_SHIFT,))
                    self.connection.executemany(
                        "UPDATE api_keys SET id = ? WHERE id = ?",
                        [(new_id, old_id + _ID_SHIFT) for new_id, old_id in enumerate(ids, start=1)],
                    )
            self._reset_sequence(len(ids))
            return len(ids)

    def _reset_sequence(self, next_seq: int) -> None:
        """Point AUTOINCREMENT at `next_seq` so ids restart instead of climbing."""
        with self._lock:
            if next_seq <= 0:
                self.connection.execute("DELETE FROM sqlite_sequence WHERE name = 'api_keys'")
            elif self.connection.execute(
                "SELECT 1 FROM sqlite_sequence WHERE name = 'api_keys'"
            ).fetchone():
                self.connection.execute(
                    "UPDATE sqlite_sequence SET seq = ? WHERE name = 'api_keys'", (int(next_seq),)
                )
            else:
                self.connection.execute(
                    "INSERT INTO sqlite_sequence (name, seq) VALUES ('api_keys', ?)", (int(next_seq),)
                )

    def wipe_api_keys(self) -> int:
        """Delete every stored key and purge the freed pages. Returns the count."""
        with self._lock:
            row = self.connection.execute("SELECT COUNT(*) FROM api_keys").fetchone()
            before = int(row[0]) if row else 0
            self.connection.execute("DELETE FROM api_keys")
            self._reset_sequence(0)
            self.purge_deleted_data()
            return before

    def close(self) -> None:
        with self._lock:
            if self._conn is None:
                return
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            try:
                self._conn.close()
            except sqlite3.Error as exc:
                log.exception("Error closing the database")
            finally:
                self._conn = None


class _Transaction:
    """Context manager for an explicit transaction on the shared connection."""

    __slots__ = ("_db",)

    def __init__(self, db: Database):
        self._db = db

    def __enter__(self) -> Database:
        self._db._lock.acquire()
        try:
            self._db.connection.execute("BEGIN IMMEDIATE")
        except Exception:
            self._db._lock.release()
            raise
        return self._db

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            if exc_type is None:
                try:
                    self._db.connection.execute("COMMIT")
                except sqlite3.Error:
                    # Leave no half-open transaction on the shared connection: every
                    # later statement would silently join it.
                    self._rollback()
                    raise
            else:
                self._rollback()
        finally:
            self._db._lock.release()
        return False

    def _rollback(self) -> None:
        try:
            self._db.connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass


def _as_path(path: Union[str, Path]) -> Path:
    """Accept the old `file:` URL form (tests, hand-written `.env`) or a plain path."""
    if isinstance(path, Path):
        return path
    raw = str(path or "").strip()
    if raw.startswith("file:"):
        raw = raw[len("file:"):].split("?", 1)[0]
    return Path(raw) if raw else Path(":memory:")
