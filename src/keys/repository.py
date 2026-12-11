from __future__ import annotations

from dataclasses import dataclass

from src.db.sqlite import Database


@dataclass(slots=True)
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


def _forget_derived_state(api_key: str) -> None:
    """Best-effort cleanup of the side stores keyed by this key (never fails a delete)."""
    from src.proxy import session, vision

    for forget in (
        getattr(session, "forget", None),
        getattr(vision, "forget", None),
    ):
        if forget is None:
            continue
        try:
            forget(api_key)
        except Exception:
            pass


class KeyRepository:
    def __init__(self, db: Database):
        self.db = db

    def list_keys(self, include_disabled: bool = True) -> list[ApiKeyRecord]:
        sql = "SELECT id, api_key, label, enabled, created_at FROM api_keys"
        if not include_disabled:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id ASC"
        return [ApiKeyRecord(*row) for row in self.db.execute(sql).rows]

    def list_enabled_keys_in_order(self) -> list[ApiKeyRecord]:
        return self.list_keys(include_disabled=False)

    def add_key(self, api_key: str, label: str | None = None) -> int:
        api_key = (api_key or "").strip()
        label = (label or "").strip() or None
        if not api_key:
            raise ValueError("api_key is required")
        result = self.db.execute(
            "INSERT INTO api_keys (api_key, label, enabled) VALUES (?, ?, 1)",
            [api_key, label],
        )
        return int(result.last_insert_rowid or -1)

    def remove_key(self, key_id: int) -> bool:
        """Delete one key and purge its value from the database file.

        A plain DELETE leaves the removed key readable in free pages, so the freed
        pages are wiped after a removal.
        """
        record = self.get_key(int(key_id))
        removed = self.db.execute("DELETE FROM api_keys WHERE id = ?", [int(key_id)]).rows_affected > 0
        if removed:
            # Drop the derived state that outlives the row, or a re-added key would
            # resurrect a stale device identity and stale capability verdicts.
            if record is not None:
                _forget_derived_state(record.api_key)
                # The cooldown is keyed by the credential; do not leave it behind.
                from src.proxy.upstream import _clear_key_skip

                _clear_key_skip(record.api_key)
            # Keep ids contiguous (1..N) and restart the AUTOINCREMENT counter, so a
            # deletion does not leave the dashboard showing 1, 3, 7 and new keys do
            # not jump to the old high-water mark.
            self.db.compact_api_key_ids()
            # secure_delete already zeroed the row's page; the VACUUM that rewrites the
            # whole file is deferred, because it holds the lock every request needs.
            self.db.purge_deleted_data(compact=False)
        return removed

    def remove_all_keys(self) -> int:
        """Delete every key and purge the freed pages; returns how many were removed."""
        return self.db.wipe_api_keys()

    def normalize_ids(self) -> int:
        """Renumber stored keys to 1..N so ids never keep climbing after removals."""
        return self.db.compact_api_key_ids()

    def set_key_enabled(self, key_id: int, enabled: bool) -> bool:
        val = 1 if enabled else 0
        return self.db.execute(
            "UPDATE api_keys SET enabled = ? WHERE id = ?", [val, int(key_id)]
        ).rows_affected > 0

    def get_key(self, key_id: int) -> ApiKeyRecord | None:
        rows = self.db.execute(
            "SELECT id, api_key, label, enabled, created_at FROM api_keys WHERE id = ?",
            [int(key_id)],
        ).rows
        return ApiKeyRecord(*rows[0]) if rows else None
