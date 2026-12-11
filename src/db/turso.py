from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Iterable, Optional

import libsql_client

log = logging.getLogger(__name__)

SCHEMA_SQL = [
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
]


class TursoDB:
    """DB wrapper using libsql-client. Supports local file URLs (e.g. file:./data/local.db)."""

    def __init__(self, url: str, auth_token: str | None = None):
        self.url = url
        self.auth_token = auth_token
        self._client: Optional[libsql_client.ClientSync] = None

    def connect(self) -> None:
        if self._client is not None:
            return
        # For local file URLs, auth token is not required.
        kwargs = {"url": self.url}
        if self.auth_token:
            kwargs["auth_token"] = self.auth_token
        self._client = libsql_client.create_client_sync(**kwargs)
        self.init_schema()

    @property
    def client(self) -> libsql_client.ClientSync:
        if self._client is None:
            self.connect()
        assert self._client is not None
        return self._client

    def init_schema(self) -> None:
        for stmt in SCHEMA_SQL:
            self.client.execute(stmt)

    def execute(self, sql: str, params: Iterable[Any] | None = None):
        return self.client.execute(sql, list(params or []))

    def _local_file_path(self) -> Optional[Path]:
        url = self.url or ""
        if not url.startswith("file:"):
            return None
        raw = url[len("file:"):].split("?", 1)[0]
        return Path(raw) if raw else None

    def _vacuum_with_sqlite3(self) -> None:
        """Last-resort VACUUM through the stdlib driver on the local database file."""
        path = self._local_file_path()
        if path is None:
            raise RuntimeError("not a local file database")
        import sqlite3

        con = sqlite3.connect(str(path))
        try:
            con.execute("PRAGMA secure_delete = ON")
            con.execute("VACUUM")
            con.commit()
        finally:
            con.close()

    def purge_deleted_data(self) -> None:
        """Make already-deleted rows unrecoverable from the database file.

        Only safe SQLite operations are used while the client is open: secure_delete
        zeroes odd pages, `wal_checkpoint(TRUNCATE)` empties the WAL through SQLite
        itself, and VACUUM rebuilds the file without the freed pages. The -wal/-shm
        sidecar files are never rewritten by hand -- doing that under an open
        database corrupts it -- they are only cleaned up after `close()`.
        """
        try:
            self.execute("PRAGMA secure_delete = ON")
        except Exception as exc:
            log.info("Could not enable secure_delete: %s", type(exc).__name__)
        try:
            self.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:
            pass  # not in WAL mode / nothing to checkpoint
        try:
            self.execute("VACUUM")
        except Exception as exc:
            log.warning(
                "In-place purge failed (%s); rebuilding the database file",
                type(exc).__name__,
            )
            self._vacuum_with_sqlite3()

    def _reset_api_keys_sequence(self, next_seq: int) -> None:
        """Point AUTOINCREMENT at `next_seq` so ids restart instead of climbing.

        AUTOINCREMENT keeps a high-water mark in `sqlite_sequence`, so after deleting
        rows the next insert would continue from the old maximum (3, 7, 12, ...)
        instead of filling the table from 1.
        """
        try:
            if next_seq <= 0:
                self.execute("DELETE FROM sqlite_sequence WHERE name = 'api_keys'")
                return
            rs = self.execute("SELECT seq FROM sqlite_sequence WHERE name = 'api_keys'")
            if rs.rows:
                self.execute(
                    "UPDATE sqlite_sequence SET seq = ? WHERE name = 'api_keys'",
                    [int(next_seq)],
                )
            else:
                self.execute(
                    "INSERT INTO sqlite_sequence (name, seq) VALUES ('api_keys', ?)",
                    [int(next_seq)],
                )
        except Exception as exc:
            log.info("Could not reset api_keys sequence: %s", type(exc).__name__)

    def compact_api_key_ids(self) -> int:
        """Renumber keys to 1..N in id order and reset the autoincrement counter.

        Without this, deleting a row leaves a gap and the dashboard shows ids like
        1, 3, 7 while new keys keep getting higher numbers. Rotation uses
        `ORDER BY id ASC` and the renumbering walks that same order, so the proxy's
        deterministic key order is unchanged.

        Returns the number of rows that remain.
        """
        rs = self.execute("SELECT id FROM api_keys ORDER BY id ASC")
        ids = [int(row[0]) for row in (rs.rows or [])]
        expected = list(range(1, len(ids) + 1))
        if ids != expected:
            # No explicit BEGIN/COMMIT here: libsql's local client autocommits each
            # statement, so a transaction wrapper raises "no transaction is active".
            # Shifting every row out of the target range keeps the per-row updates
            # free of primary-key clashes.
            offset = 1_000_000
            self.execute("UPDATE api_keys SET id = id + ?", [offset])
            for new_id, old_id in enumerate(ids, start=1):
                self.execute(
                    "UPDATE api_keys SET id = ? WHERE id = ?",
                    [new_id, old_id + offset],
                )
        self._reset_api_keys_sequence(len(ids))
        return len(ids)

    def wipe_api_keys(self) -> int:
        """Delete every stored key and purge the freed pages from the database file."""
        try:
            rs = self.execute("SELECT COUNT(*) FROM api_keys")
            before = int(rs.rows[0][0]) if rs.rows else 0
        except Exception:
            before = 0

        try:
            self.execute("PRAGMA secure_delete = ON")
        except Exception:
            pass
        self.execute("DELETE FROM api_keys")
        self._reset_api_keys_sequence(0)
        self.purge_deleted_data()
        return before

    def _purge_sidecars_when_closed(self) -> None:
        """Drop leftover -wal/-shm files; only call with no open connection."""
        path = self._local_file_path()
        if path is None:
            return
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(path) + suffix)
            if not sidecar.exists():
                continue
            try:
                sidecar.write_bytes(b"")
            except OSError as exc:
                log.info("Could not truncate %s: %s", sidecar.name, type(exc).__name__)

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                log.exception("Error closing DB client")
            finally:
                self._client = None
                # Safe now: no connection is holding the sidecar files.
                self._purge_sidecars_when_closed()
