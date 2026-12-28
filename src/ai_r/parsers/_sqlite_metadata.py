"""Read SQLite metadata from live databases or verified standalone files."""
from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import TypeVar

from ._history import file_stamp, mark_interrupted

_T = TypeVar("_T")


def _standalone_db_stamp(path: Path) -> tuple[int, ...] | None:
    """Refuse standalone reads while SQLite has a journal at the source."""
    for suffix in ("-wal", "-journal", "-shm"):
        try:
            path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            continue
        return None
    return file_stamp(path)


def read_sqlite_metadata(
    db_path: Path, query: Callable[[sqlite3.Connection], _T | None]
) -> _T | None:
    """Prefer SQLite's live WAL view, including errors deferred to first query."""
    try:
        if not db_path.is_file():
            return None
        path = db_path.resolve(strict=True)
        uri = path.as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as conn:
                return query(conn)
        except sqlite3.OperationalError as exc:
            error_code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            if error_code not in (
                sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY
            ):
                # Older companion schemas can omit this metadata table.
                if error_code != sqlite3.SQLITE_ERROR:
                    mark_interrupted()
                return None
        # A checkpointed WAL database can require creating -shm even to read.
        # Only trust one metadata query when the standalone source stayed put.
        before = _standalone_db_stamp(path)
        if before is not None:
            with closing(sqlite3.connect(uri + "&immutable=1", uri=True)) as conn:
                result = query(conn)
            if _standalone_db_stamp(path) == before and db_path.resolve(strict=True) == path:
                return result
    except (sqlite3.Error, OSError):
        pass
    mark_interrupted()
    return None
