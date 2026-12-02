"""SQLite state for already-downloaded replays (deduplication by match ID)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path("data") / "state.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS replays (
    match_id      TEXT PRIMARY KEY,
    toon          TEXT,
    gateway       INTEGER,
    map           TEXT,
    result        TEXT,
    md5           TEXT,
    url           TEXT,
    file_path     TEXT,
    create_time   INTEGER,
    downloaded_at TEXT
)
"""


class Storage:
    """Thin wrapper around the `replays` table. Usable as a context manager."""

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        with self._conn:
            self._conn.execute(_SCHEMA)

    def has_match(self, match_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM replays WHERE match_id = ?", (match_id,)
        ).fetchone()
        return row is not None

    def record_download(
        self,
        match_id: str,
        toon: str | None = None,
        gateway: int | None = None,
        map: str | None = None,
        result: str | None = None,
        md5: str | None = None,
        url: str | None = None,
        file_path: str | Path | None = None,
        create_time: Any = None,
    ) -> bool:
        """Record a downloaded replay. Returns False if `match_id` was already recorded."""
        downloaded_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO replays (match_id, toon, gateway, map, result, "
                "md5, url, file_path, create_time, downloaded_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    match_id,
                    toon,
                    gateway,
                    map,
                    result,
                    md5,
                    url,
                    str(file_path) if file_path is not None else None,
                    create_time,
                    downloaded_at,
                ),
            )
        return cur.rowcount > 0

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
