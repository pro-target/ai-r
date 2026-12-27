"""Per-session source diagnostics shared by the JSONL and SQLite adapters."""
from __future__ import annotations

import dataclasses
import logging
import os
import re
import sqlite3
from collections import OrderedDict
from contextvars import ContextVar
from copy import deepcopy
from threading import Lock
from pathlib import Path
from typing import Callable, ParamSpec, Sequence, TypeVar

from .._local_index import cache_dir, digest, load_index, save_index
from ._opencode_db import _json_or_none
from .models import Session


_read_interrupted: ContextVar[bool] = ContextVar("read_interrupted", default=False)


T = TypeVar("T")
P = ParamSpec("P")


def read_checked(reader: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> tuple[T, bool]:
    """Keep the fail-soft message API and isolate interruptions per request."""
    token = _read_interrupted.set(False)
    try:
        result = reader(*args, **kwargs)
        return result, _read_interrupted.get()
    finally:
        interrupted = _read_interrupted.get()
        _read_interrupted.reset(token)
        if interrupted:
            _read_interrupted.set(True)


def mark_interrupted() -> None:
    _read_interrupted.set(True)


def file_stamp(path: str | Path) -> tuple[int, int, int, int, int]:
    st = os.stat(path)
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def source_stamp(path: str) -> tuple:
    """Include committed SQLite writes before checkpoint, and file replacement."""
    stamp = file_stamp(path)
    if os.path.isdir(path):
        # Antigravity stores transcripts and plan files inside the brain.
        tree = sessions_scan_signature([path])
        if tree is None:
            raise OSError("Unverifiable session directory")
        return stamp, tree
    try:
        wal = file_stamp(os.path.realpath(path) + "-wal")
        # Opening a database for reading may create an empty WAL. Only a
        # nonempty journal can contain changes outside the main database.
        if wal[2] == 0:
            return stamp, None
    except FileNotFoundError:
        wal = None
    return stamp, wal


def sessions_scan_signature(roots: Sequence[str]) -> tuple | None:
    """Stat-only change signature for the file trees under ``roots``.

    Returns a hashable tuple of per-file path and source identity entries
    plus a ``(root, kind)`` presence marker per root (so a root appearing,
    vanishing, or flipping dir/file changes the signature even when no file
    entry does).  A file root (the OpenCode SQLite DB) is statted directly.
    ``None`` when any stat fails — the caller must treat this round as
    uncacheable rather than risk serving pinned-stale content.
    """
    entries: list[tuple] = []
    try:
        for root in sorted(roots):
            if os.path.isfile(root):
                entries.append((root, source_stamp(root)))
                continue
            if not os.path.isdir(root):
                entries.append((root, "missing"))
                continue
            entries.append((root, "dir"))
            for dirpath, dirnames, filenames in os.walk(root, onerror=_raise_walk_error):
                dirnames.sort()
                for name in sorted(filenames):
                    path = os.path.join(dirpath, name)
                    entries.append((path, file_stamp(path)))
    except OSError:
        return None
    return tuple(entries)


def _raise_walk_error(error: OSError) -> None:
    raise error


def try_source_stamp(path: str) -> tuple | None:
    try:
        return source_stamp(path)
    except OSError:
        return None


@dataclasses.dataclass
class JsonlDiagnostics:
    malformed: int = 0
    non_object: int = 0
    oversized: int = 0
    total_limit: bool = False
    unavailable: bool = False
    records: int = 0
    compactions: int = 0
    invalid_encoding: int = 0
    invalid_payload: int = 0
    missing_messages: int = 0

    def completeness(self, messages: int, *, overview: bool = False) -> dict:
        issues = {
            key: count for key, count in (
                ("malformed", self.malformed), ("non_object", self.non_object),
                ("oversized", self.oversized), ("total_limit", int(self.total_limit)),
                ("unavailable", int(self.unavailable)),
                ("invalid_encoding", self.invalid_encoding),
                ("invalid_payload", self.invalid_payload),
                ("missing_messages", self.missing_messages),
            ) if count
        }
        if self.unavailable and not self.records:
            status = "unavailable"
        elif issues:
            status = "partial"
        elif not self.records:
            status = "empty"
        elif overview:
            status = "overview_only"
        elif not messages:
            status = "compaction_only" if self.compactions else "metadata_only"
        else:
            status = "complete"
        return {"status": status, "issues": issues, "compactions": self.compactions}

    def report(self) -> None:
        if self.malformed or self.non_object or self.oversized or self.total_limit:
            logging.getLogger(__name__).warning(
                "JSONL read incomplete: malformed=%d non_object=%d oversized=%d total_limit=%s",
                self.malformed, self.non_object, self.oversized, self.total_limit,
            )


@dataclasses.dataclass(frozen=True)
class _Inventory:
    message_count: int
    models: tuple[str, ...]
    completeness: dict


_inventory_lock = Lock()
_inventory: OrderedDict[tuple, dict[str, _Inventory]] = OrderedDict()
_MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/@+-]{0,127}")


def _zcode_cache_path(path: str) -> Path:
    return cache_dir("zcode-inventory") / (digest(("zcode", 1, path)) + ".json")


def _read_zcode_inventory(path: str, stamp: tuple) -> dict[str, _Inventory]:
    """Reuse only an entire verified inventory for this exact database and WAL."""
    try:
        version, rows = load_index(_zcode_cache_path(path))
        if version != digest(stamp) or not isinstance(rows, list):
            return {}
        result = {}
        for sid, count, models, status, issues, compactions in rows:
            if not isinstance(sid, str) or sid in result or not isinstance(models, list):
                return {}
            if not all(isinstance(m, str) and _MODEL_ID.fullmatch(m) for m in models):
                return {}
            if status not in ("complete", "partial", "empty", "metadata_only", "compaction_only"):
                return {}
            if not isinstance(issues, dict) or not issues.keys() <= {"messages", "parts"}:
                return {}
            if not all(type(n) is int and n >= 0 for n in (count, compactions, *issues.values())):
                return {}
            result[sid] = _Inventory(count, tuple(models), {
                "status": status, "issues": issues, "compactions": compactions,
            })
        return result
    except (ValueError, TypeError, RecursionError):
        return {}


def _save_zcode_inventory(path: str, stamp: tuple, items: dict[str, _Inventory]) -> None:
    rows = []
    for sid, item in items.items():
        if any(not _MODEL_ID.fullmatch(model) for model in item.models):
            return
        meta = item.completeness
        rows.append([sid, item.message_count, item.models, meta["status"],
                     meta["issues"], meta["compactions"]])
    save_index(_zcode_cache_path(path), [digest(stamp), rows])


def zcode_counts_and_models(
    cursor: sqlite3.Cursor,
) -> tuple[dict[str, int] | None, dict[str, tuple[str, ...]] | None, set[str]]:
    """Fetch per-session message counts and ordered unique models in batch.

    Falls back cleanly on ``sqlite3.Error`` (e.g. missing ``json_valid`` /
    ``json_extract`` or edge schemas) so callers degrade to per-session
    queries without failing.
    """
    counts_by_sid: dict[str, int] | None = None
    try:
        counts_by_sid = {
            sid: int(cnt or 0)
            for sid, cnt in cursor.execute(
                "SELECT session_id, COUNT(*) FROM message GROUP BY session_id"
            ).fetchall()
            if isinstance(sid, str)
        }
    except sqlite3.Error:
        counts_by_sid = None

    models_by_sid: dict[str, tuple[str, ...]] | None = None
    corrupt_sids: set[str] = set()
    try:
        model_rows = cursor.execute(
            "SELECT session_id, json_extract(data, '$.modelId') "
            "FROM message "
            "WHERE json_valid(data) AND json_extract(data, '$.role') = 'assistant' "
            "ORDER BY time_created, id"
        ).fetchall()
        corrupt_rows = cursor.execute(
            "SELECT DISTINCT session_id FROM message "
            "WHERE data IS NOT NULL AND NOT json_valid(data)"
        ).fetchall()
        corrupt_sids = {r[0] for r in corrupt_rows if isinstance(r[0], str)}
        grouped: dict[str, list[str]] = {}
        for sid, raw_model in model_rows:
            if not isinstance(sid, str) or sid in corrupt_sids:
                continue
            if isinstance(raw_model, str):
                model = raw_model.strip()
                if model:
                    bucket = grouped.setdefault(sid, [])
                    if model not in bucket:
                        bucket.append(model)
        models_by_sid = {sid: tuple(mods) for sid, mods in grouped.items()}
    except sqlite3.Error:
        models_by_sid = None
        corrupt_sids = set()

    return counts_by_sid, models_by_sid, corrupt_sids


def cached_zcode_counts(path: str, stamp: tuple | None) -> dict[str, _Inventory]:
    """Reuse immutable message counts and model tuples from the same DB version."""
    if stamp is None:
        return {}
    key = (path, stamp, True, None)
    with _inventory_lock:
        existing = _inventory.get(key)
    if existing is not None:
        return existing
    cached = _read_zcode_inventory(path, stamp)
    if cached and try_source_stamp(path) == stamp:
        _remember_inventory(key, cached)
        return cached
    return {}


def _remember_inventory(key: tuple, items: dict[str, _Inventory]) -> None:
    with _inventory_lock:
        _inventory[key] = items
        while len(_inventory) > 8:
            _inventory.popitem(last=False)


def store_zcode_inventory(path: str, stamp: tuple, items: dict[str, _Inventory]) -> None:
    _remember_inventory((path, stamp, True, None), items)
    _save_zcode_inventory(path, stamp, items)


def annotate_inventory(
    conn: sqlite3.Connection, sessions: list[Session], stamp: tuple | None, *, zcode: bool = False
) -> list[Session]:
    """Reuse completed checks only while the original file and its WAL match."""
    if not sessions:
        return sessions
    path = sessions[0].path
    if stamp is None or try_source_stamp(path) != stamp or getattr(conn, "_ai_r_temp_path", None):
        return annotate_history(conn, sessions, zcode=zcode)
    key = (path, stamp, zcode, sessions[0].extra.get("schema"))
    with _inventory_lock:
        cached = _inventory.get(key)
        if cached is not None and all(s.uuid in cached for s in sessions):
            _inventory.move_to_end(key)
            for session in sessions:
                session.completeness.update(deepcopy(cached[session.uuid].completeness))
            return sessions
    _, interrupted = read_checked(annotate_history, conn, sessions, zcode=zcode)
    if interrupted or any(s.completeness["status"] in ("unknown", "unavailable") for s in sessions):
        return sessions
    if try_source_stamp(path) != stamp:
        return sessions
    result = {s.uuid: _Inventory(s.message_count, s.models, deepcopy(s.completeness))
              for s in sessions}
    if zcode:
        store_zcode_inventory(path, stamp, result)
    else:
        _remember_inventory(key, result)
    return sessions


def annotate_history(
    conn: sqlite3.Connection, sessions: list[Session], *, single: bool = False,
    zcode: bool = False, scoped: bool = False,
) -> list[Session]:
    """Inspect each source once, with the same decoder as the message reader."""
    if not sessions:
        return sessions
    v2 = sessions[0].extra.get("schema") == "v2"
    prefix = "session_" if v2 else ""
    issues: dict[str, dict[str, int]] = {}
    parts: dict[str, int] = {}
    compactions: dict[str, int] = {}
    inline: set[str] = set()
    tails = {item.uuid for item in sessions if item.extra.get("recovered_messages")}
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if zcode and "sequence" not in {row[1] for row in conn.execute("PRAGMA table_info(part)")}:
            for item in sessions:
                item.completeness.update(status="unavailable", issues={"schema": 1})
            return sessions
        boundaries = {}
        if tails:
            from .opencode import _completed_boundary
            boundaries = {sid: _completed_boundary(conn, sid) for sid in tails}
        for source in (prefix, "") if v2 and tails else (prefix,):
            for kind in ("message", "part"):
                table = source + kind
                if table not in tables:
                    continue
                filters: list[str] = []
                params: tuple = ()
                legacy_part = kind == "part" and not source
                owner = "owner.session_id" if legacy_part else "session_id"
                if single or scoped or (v2 and not source):
                    params = tuple(tails) if v2 and not source else tuple(item.uuid for item in sessions)
                    filters.append(f"{owner} IN ({','.join('?' for _ in params)})")
                if source and kind == "message":
                    filters.append("lower(type) IN ('user','assistant','tool')")
                if v2 and not source:
                    mid = "owner.id" if legacy_part else "message.id"
                    filters.append(f"({mid} IN ({','.join('?' for _ in tails)}) OR "
                                   f"NOT EXISTS (SELECT 1 FROM session_message m WHERE m.session_id={owner} "
                                   f"AND m.id={mid} AND lower(m.type) IN ('user','assistant','tool')))")
                    params += tuple(boundaries.values())
                # Sequential reads avoid random page access on large part stores.
                scan = table if params else table + " NOT INDEXED"
                if legacy_part:
                    scan += " JOIN message owner ON owner.id=part.message_id"
                where = " WHERE " + " AND ".join(filters) if filters else ""
                columns = "owner.session_id,part.data" if legacy_part else "session_id,data"
                for sid, blob in conn.execute(f"SELECT {columns} FROM {scan}{where}", params):
                    if v2 and not source and sid not in tails:
                        continue
                    data = _json_or_none(blob)
                    if data is None:
                        counts = issues.setdefault(sid, {})
                        key = kind + "s"
                        counts[key] = counts.get(key, 0) + 1
                    elif kind == "part":
                        parts[sid] = parts.get(sid, 0) + 1
                        if data.get("type") == "compaction":
                            compactions[sid] = compactions.get(sid, 0) + 1
                    elif source and any(data.get(key) for key in ("text", "content", "files")):
                        inline.add(sid)
    except sqlite3.Error:
        mark_interrupted()
        for item in sessions:
            item.completeness.update(status="unknown", issues={"inspection_failed": 1})
        return sessions
    return _apply_diagnostics(sessions, issues, parts, compactions, inline, prefix + "message" in tables)


def _apply_diagnostics(
    sessions: list[Session], issues: dict[str, dict[str, int]], parts: dict[str, int],
    compactions: dict[str, int], inline: set[str], has_messages: bool,
) -> list[Session]:
    for item in sessions:
        errors = issues.get(item.uuid, {})
        count = parts.get(item.uuid, 0)
        compacted = compactions.get(item.uuid, 0)
        if item.extra.get("history_warning") == "schemas_diverge":
            errors["schemas_diverge"] = 1
        if errors:
            status = "partial"
        elif not has_messages or (item.message_count and not count and item.uuid not in inline):
            status = "metadata_only"
        elif compacted and count == compacted and item.uuid not in inline:
            status = "compaction_only"
        else:
            status = "complete" if item.message_count else "empty"
        item.completeness.update(status=status, issues=errors, compactions=compacted)
    return sessions
