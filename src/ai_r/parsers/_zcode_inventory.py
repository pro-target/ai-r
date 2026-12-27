"""Parallel, read-only full scans for large ZCode databases."""
from __future__ import annotations

import multiprocessing
import os
import sqlite3
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field, replace

from ._history import _Inventory, _apply_diagnostics, try_source_stamp
from ._opencode_db import _json_or_none, _sqlite_text
from .models import Session

MIN_BYTES = 256 * 1024 * 1024
WORKERS = min(14, os.cpu_count() or 1)


@dataclass
class _Batch:
    owners: dict[str, str] = field(default_factory=dict)
    models: list[tuple[int, str, str, str]] = field(default_factory=list)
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
                "SELECT id,session_id,time_created,data FROM message WHERE rowid BETWEEN ? AND ?", bounds
            ):
                result.owners[mid] = sid
                obj = _json_or_none(blob)
                if obj is None:
                    result.bad_messages[sid] += 1
                elif obj.get("role") == "assistant":
                    model = obj.get("modelId")
                    if isinstance(model, str) and model.strip():
                        result.models.append((created, mid, sid, model.strip()))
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
        data.models.extend(batch.models)
        data.parts.update(batch.parts)
        data.compacted.update(batch.compacted)
        data.bad_parts.update(batch.bad_parts)
        data.bad_messages.update(batch.bad_messages)
    counts = Counter(data.owners.values())
    models: dict[str, dict[str, None]] = defaultdict(dict)
    for _, _, sid, model in sorted(data.models):
        models[sid][model] = None
    issues: dict[str, dict[str, int]] = defaultdict(dict)
    for name, errors in (("messages", data.bad_messages), ("parts", _by_owner(data.bad_parts, data.owners))):
        for sid, count in errors.items():
            issues[sid][name] = count
    items = [replace(s, message_count=counts[s.uuid], models=tuple(models[s.uuid]), completeness={})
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
