"""Read-only ZCode inventory with a common model order for serial and parallel scans."""
from __future__ import annotations

import multiprocessing
import os
import sqlite3
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field, replace

from .._local_index import Inventory as _Inventory
from ._history import _apply_diagnostics, try_source_stamp
from ._opencode_db import _json_or_none, _sqlite_text
from .models import Session

MIN_BYTES = 256 * 1024 * 1024
WORKERS = min(14, os.cpu_count() or 1)


def message_model(message_data: dict | None) -> str | None:
    """The assistant row's ``modelId``, or ``None`` without signal."""
    if not isinstance(message_data, dict):
        return None
    model = message_data.get("modelId")
    if isinstance(model, str) and model.strip():
        return model.strip()
    return None


_Positions = dict[tuple[str, str], tuple[int, str]]


def _record_model(models: _Positions, sid: str, mid: str, created: int, obj: dict) -> None:
    if obj.get("role") == "assistant" and (model := message_model(obj)):
        key = sid, model
        position = created, mid
        if key not in models or position < models[key]:
            models[key] = position


def _ordered_models(ranges: list[_Positions]) -> dict[str, tuple[str, ...]]:
    positions = [(pos, sid, model) for group in ranges for (sid, model), pos in group.items()]
    models: dict[str, dict[str, None]] = defaultdict(dict)
    for _, sid, model in sorted(positions):
        models[sid][model] = None
    return {sid: tuple(names) for sid, names in models.items()}


def _has_message_key(cursor: sqlite3.Cursor) -> bool:
    return [row[1] for row in cursor.execute("PRAGMA table_info(message)") if row[5]] == ["id"]


def zcode_counts_and_models(
    cursor: sqlite3.Cursor,
) -> tuple[dict[str, int] | None, dict[str, tuple[str, ...]] | None, set[str]]:
    """Scan messages once with the reader's JSON semantics, including duplicate keys."""
    counts: Counter[str] = Counter()
    models: _Positions = {}
    unordered = set()
    try:
        if not _has_message_key(cursor):
            # Equal (time_created, id) positions in recovered tables must
            # follow the same SQLite ordering as an individual session read.
            return dict(cursor.execute("SELECT session_id, COUNT(*) FROM message GROUP BY session_id")), None, set()
        for mid, sid, created, blob in cursor.execute(_MESSAGES):
            if not isinstance(sid, str):
                continue
            counts[sid] += 1
            if not isinstance(mid, str) or not isinstance(created, int):
                unordered.add(sid)  # Use SQLite ordering for nonstandard keys.
            elif (obj := _json_or_none(blob)) is not None:
                _record_model(models, sid, mid, created, obj)
    except sqlite3.Error:
        return None, None, set()
    return counts, _ordered_models([models]), unordered


_MESSAGES = "SELECT id,session_id,time_created,data FROM message"


@dataclass
class _Batch:
    owners: dict[str, str] = field(default_factory=dict)
    models: _Positions = field(default_factory=dict)
    parts: Counter[str] = field(default_factory=Counter)
    compacted: Counter[str] = field(default_factory=Counter)
    bad_parts: Counter[str] = field(default_factory=Counter)
    bad_messages: Counter[str] = field(default_factory=Counter)


def _scan(job: tuple[str, str, int, int]) -> _Batch:
    path, table, start, end = job
    result = _Batch()
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)) as db:
        db.text_factory = _sqlite_text
        db.execute("PRAGMA mmap_size=2147418112")
        bounds = (start, end)
        if table == "message":
            for mid, sid, created, blob in db.execute(
                _MESSAGES + " WHERE rowid BETWEEN ? AND ?", bounds
            ):
                # A TEXT primary key can contain multiple NULLs. A dict would
                # collapse them and could attach unrelated parts to a session.
                if not isinstance(mid, str) or not isinstance(created, int):
                    raise ValueError("unusable message ID")
                result.owners[mid] = sid
                obj = _json_or_none(blob)
                if obj is None:
                    result.bad_messages[sid] += 1
                else:
                    _record_model(result.models, sid, mid, created, obj)
        else:
            for mid, blob in db.execute(
                "SELECT message_id,data FROM part WHERE rowid BETWEEN ? AND ?", bounds
            ):
                obj = _json_or_none(blob)
                if obj is None:
                    result.bad_parts[mid] += 1
                else:
                    result.parts[mid] += 1
                    if obj.get("type") == "compaction":
                        result.compacted[mid] += 1
    return result


def _jobs(db: sqlite3.Connection, path: str) -> list[tuple[str, str, int, int]]:
    jobs = []
    for table in ("part", "message"):
        lo = db.execute(f"SELECT min(rowid) FROM {table}").fetchone()[0]
        hi = db.execute(f"SELECT max(rowid) FROM {table}").fetchone()[0]
        if lo is None:
            continue
        stride = max(1, (hi - lo + 1) // (WORKERS * 6))
        for start in range(lo, hi + 1, stride):
            jobs.append((path, table, start, min(hi, start + stride - 1)))
    return jobs


def _by_owner(counts: Counter[str], owners: dict[str, str]) -> Counter[str]:
    result: Counter[str] = Counter()
    for mid, count in counts.items():
        if mid in owners:
            result[owners[mid]] += count
    return result


def _combine(batches: list[_Batch], sessions: list[Session]) -> dict[str, _Inventory]:
    data = _Batch()
    for batch in batches:
        data.owners.update(batch.owners)
        data.parts.update(batch.parts)
        data.compacted.update(batch.compacted)
        data.bad_parts.update(batch.bad_parts)
        data.bad_messages.update(batch.bad_messages)
    counts = Counter(data.owners.values())
    models = _ordered_models([batch.models for batch in batches])
    issues: dict[str, dict[str, int]] = defaultdict(dict)
    for name, errors in (("messages", data.bad_messages), ("parts", _by_owner(data.bad_parts, data.owners))):
        for sid, count in errors.items():
            issues[sid][name] = count
    items = [replace(s, message_count=counts[s.uuid], models=models.get(s.uuid, ()), completeness={})
             for s in sessions]
    _apply_diagnostics(items, issues, _by_owner(data.parts, data.owners),
                       _by_owner(data.compacted, data.owners), set(), True)
    return {s.uuid: _Inventory(s.message_count, s.models, s.completeness) for s in items}


def scan(db: sqlite3.Connection, path: str, stamp: tuple | None, sessions: list[Session]) -> dict[str, _Inventory]:
    if stamp is None or stamp[0][2] < MIN_BYTES or WORKERS < 2 or multiprocessing.current_process().daemon:
        return {}
    try:
        if "sequence" not in {r[1] for r in db.execute("PRAGMA table_info(part)")}:
            return {}
        # Recovered tables may have lost their unique message key. The
        # serial SQL join can account for every owner of a duplicated ID.
        if not _has_message_key(db.cursor()):
            return {}
        jobs = _jobs(db, path)
        # Let the OS read ahead during worker startup. SQLite remains the
        # sole reader of records, including changes in the WAL.
        if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_WILLNEED"):
            try:
                with open(path, "rb") as source:
                    os.posix_fadvise(source.fileno(), 0, 0, os.POSIX_FADV_WILLNEED)
            except OSError:
                pass
        with ProcessPoolExecutor(max_workers=WORKERS, mp_context=multiprocessing.get_context("spawn")) as pool:
            batches = list(pool.map(_scan, jobs))
        if try_source_stamp(path) != stamp:
            return {}
        return _combine(batches, sessions)
    except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError):
        # Unsupported schemas, unavailable workers and locked databases use the serial reader.
        return {}
