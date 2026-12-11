from __future__ import annotations

from dataclasses import dataclass

from src.db.turso import TursoDB


@dataclass
class ApiKeyRecord:
    id: int
    api_key: str
    label: str | None
    enabled: int
    created_at: str


def mask_key(key: str, visible: int = 4) -> str:
    if not key:
        return ""
    if len(key) <= visible * 2:
        return "*" * len(key)
    return f"{key[:visible]}...{key[-visible:]}"


class KeyRepository:
    def __init__(self, db: TursoDB):
        self.db = db

    def list_keys(self, include_disabled: bool = True) -> list[ApiKeyRecord]:
        if include_disabled:
            rs = self.db.execute(
                "SELECT id, api_key, label, enabled, created_at FROM api_keys ORDER BY id ASC"
            )
        else:
            rs = self.db.execute(
                "SELECT id, api_key, label, enabled, created_at FROM api_keys WHERE enabled = 1 ORDER BY id ASC"
            )
        rows = rs.rows or []
        return [ApiKeyRecord(*row) for row in rows]

    def list_enabled_keys_in_order(self) -> list[ApiKeyRecord]:
        return self.list_keys(include_disabled=False)

    def add_key(self, api_key: str, label: str | None = None) -> int:
        api_key = (api_key or "").strip()
        label = (label or "").strip() or None
        if not api_key:
            raise ValueError("api_key is required")
        rs = self.db.execute(
            "INSERT INTO api_keys (api_key, label, enabled) VALUES (?, ?, 1)",
            [api_key, label],
        )
        # libsql-client returns last_insert_rowid in some forms; fallback to query
        last_id = getattr(rs, "last_insert_rowid", None)
        if last_id is None:
            q = self.db.execute("SELECT id FROM api_keys WHERE api_key = ?", [api_key])
            last_id = q.rows[0][0] if q.rows else None
        return int(last_id) if last_id is not None else -1

    def remove_key(self, key_id: int) -> bool:
        """Delete one key and purge its value from the database file.

        A plain DELETE leaves the removed key readable in free pages, so the freed
        pages are wiped after every removal.
        """
        rs = self.db.execute("DELETE FROM api_keys WHERE id = ?", [int(key_id)])
        affected = getattr(rs, "rows_affected", None)
        if affected is None:
            chk = self.db.execute("SELECT 1 FROM api_keys WHERE id = ?", [int(key_id)])
            removed = not (chk.rows)
        else:
            removed = int(affected) > 0
        if removed:
            # Keep ids contiguous (1..N) and restart the AUTOINCREMENT counter, so a
            # deletion does not leave the dashboard showing 1, 3, 7 and new keys do
            # not jump to the old high-water mark.
            self.db.compact_api_key_ids()
            self.db.purge_deleted_data()
        return removed

    def remove_all_keys(self) -> int:
        """Delete every key and purge the freed pages; returns how many were removed.

        Delegates to the database so the values are not left recoverable in free
        pages or the WAL (a plain DELETE keeps them in the file).
        """
        return self.db.wipe_api_keys()

    def normalize_ids(self) -> int:
        """Renumber stored keys to 1..N so ids never keep climbing after removals."""
        return self.db.compact_api_key_ids()

    def set_key_enabled(self, key_id: int, enabled: bool) -> bool:
        val = 1 if enabled else 0
        rs = self.db.execute("UPDATE api_keys SET enabled = ? WHERE id = ?", [val, int(key_id)])
        affected = getattr(rs, "rows_affected", None)
        if affected is None:
            chk = self.db.execute("SELECT 1 FROM api_keys WHERE id = ?", [int(key_id)])
            return bool(chk.rows)
        return int(affected) > 0

    def get_key(self, key_id: int) -> ApiKeyRecord | None:
        rs = self.db.execute(
            "SELECT id, api_key, label, enabled, created_at FROM api_keys WHERE id = ?",
            [int(key_id)],
        )
        rows = rs.rows or []
        if not rows:
            return None
        row = rows[0]
        return ApiKeyRecord(*row)

