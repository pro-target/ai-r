"""Read-only ZCode inventory with a common model order for serial and parallel scans."""
from __future__ import annotations

import multiprocessing
import os
import sqlite3
from hashlib import sha256
from pathlib import Path
from collections import Counter, defaultdict
from collections.abc import Generator, Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field, replace

from .._local_index import Inventory as _Inventory
from ._history import _apply_diagnostics, try_source_stamp
from ._opencode_db import _check_session_keys, _hash_session_rows, _json_or_none, _sqlite_text, _update_row_hashes, verified_exclusions
from .models import Session
from ._uuid_probe import DatabaseFilter

MIN_BYTES = 256 * 1024 * 1024
WORKERS = min(14, os.cpu_count() or 1)
_MMAP_BYTES = 0x7FFF0000
_READ_AHEAD_LIMIT = 1024**3
_ADVICE_BLOCK = 128 * 1024


def message_model(message_data: dict | None) -> str | None:
    """The assistant row's ``modelId``, or ``None`` without signal."""
    if not isinstance(message_data, dict):
        return None
    model = message_data.get("modelId")
    if isinstance(model, str) and model.strip():
        return model.strip()
    return None


SELECT_MESSAGE_DATA = (
    "SELECT data FROM message WHERE session_id = ? "
    "ORDER BY time_created, id"
)


def session_models(cursor: sqlite3.Cursor, sid: str) -> tuple[str, ...]:
    """Unique assistant ``modelId`` values for one session, in order."""
    models: list[str] = []
    for (blob,) in cursor.execute(SELECT_MESSAGE_DATA, (sid,)):
        data = _json_or_none(blob)
        if data is None or data.get("role") != "assistant":
            continue
        model = message_model(data)
        if model is not None and model not in models:
            models.append(model)
    return tuple(models)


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


_FINGERPRINT_ROWS = 4096
_MAX_HASH_RANGES = 4096
_MAX_ROWID = (1 << 63) - 1
# Follow the owning message even when the part has a conflicting session_id.
_HASH_SQL = {
    "message": ("SELECT session_id,id,time_created,typeof(data),CAST(data AS BLOB) "
                "FROM message AS item NOT INDEXED"),
    "part": ("SELECT m.session_id,item.id,item.message_id,item.time_created,item.sequence,typeof(item.data),"
             "CAST(item.data AS BLOB) FROM part AS item NOT INDEXED JOIN message m ON item.message_id=m.id"),
}
_HashJob = tuple[str, int, int]


def _hash_ranges(conn: sqlite3.Connection) -> list[_HashJob] | None:
    jobs: list[_HashJob] = []
    for table in _HASH_SQL:
        source = conn.execute(
            "SELECT type,sql FROM sqlite_master WHERE name=? COLLATE NOCASE", (table,)
        ).fetchone()
        if not source or source[0] != "table" or not isinstance(source[1], str) or "VIRTUAL TABLE" in source[1].upper():
            return None
        if any(r[1].lower() == "rowid" for r in conn.execute(f"PRAGMA table_xinfo({table})")):
            return None
        try:
            first = conn.execute(f"SELECT rowid FROM {table} ORDER BY rowid LIMIT 1").fetchone()
            while first:
                start = first[0] // _FINGERPRINT_ROWS * _FINGERPRINT_ROWS
                end = min(start + _FINGERPRINT_ROWS - 1, _MAX_ROWID)
                jobs.append((table, start, end))
                if len(jobs) > _MAX_HASH_RANGES:
                    return None
                if end == _MAX_ROWID:
                    break
                first = conn.execute(
                    f"SELECT rowid FROM {table} WHERE rowid>? ORDER BY rowid LIMIT 1", (end,)
                ).fetchone()
        except sqlite3.OperationalError:
            return None  # WITHOUT ROWID and older recovered stores.
    return jobs


def _range_hashes(conn: sqlite3.Connection, job: _HashJob) -> dict[str, bytes]:
    table, start, end = job
    sql = _HASH_SQL[table] + " WHERE item.rowid BETWEEN ? AND ? ORDER BY item.rowid"
    hashes: dict = {}
    _update_row_hashes(hashes, table, conn.execute(sql, (start, end)), collect=True)
    return {sid: checksum.digest() for sid, checksum in hashes.items()}


def _read_hash_range(job: tuple[str, _HashJob]) -> dict[str, bytes]:
    path, bounds = job
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.text_factory = _sqlite_text
        db.execute(f"PRAGMA mmap_size={_MMAP_BYTES}")
        return _range_hashes(db, bounds)


def _worker_hashes(pool: ProcessPoolExecutor, path: str, jobs: list[_HashJob]) -> Iterator[dict[str, bytes]]:
    # Python versions before 3.14 schedule the entire iterable in map().
    # Bound completed results waiting for a slow preceding range.
    batch_size = 4 * min(WORKERS, len(jobs))
    for offset in range(0, len(jobs), batch_size):
        yield from pool.map(_read_hash_range, ((path, job) for job in jobs[offset:offset + batch_size]))


def _join_hashes(
    metadata: dict[str, str], jobs: list[_HashJob], results: Iterable[dict[str, bytes]],
) -> dict[str, str]:
    hashes = {sid: sha256(bytes.fromhex(value)) for sid, value in metadata.items()}
    for (table, start, _), group in zip(jobs, results, strict=True):
        prefix = table.encode() + start.to_bytes(8, "big", signed=True)
        for sid, value in group.items():
            if sid in hashes:
                hashes[sid].update(prefix + value)
    return {sid: checksum.hexdigest() for sid, checksum in hashes.items()}


def session_fingerprints(conn: sqlite3.Connection, ids: set[str]) -> dict[str, str]:
    """Hash each session's rows in fixed ranges, independent of process count."""
    if not _has_message_key(conn.cursor()):
        raise sqlite3.DatabaseError("message ownership is ambiguous")
    _check_session_keys(conn, ("message", "tool_usage"))
    conn.execute(f"PRAGMA mmap_size={_MMAP_BYTES}")
    queries = {"session": "SELECT id,* FROM session ORDER BY id"}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tool_usage' COLLATE NOCASE").fetchone():
        queries["tool_usage"] = (
            "SELECT session_id,tool_call_id,approval_status,destructive,cancelled_by_user,"
            "exit_code,duration_ms FROM tool_usage NOT INDEXED"
        )
    jobs = _hash_ranges(conn)
    if jobs is None:
        return _hash_session_rows(conn, ids, {**queries, **_HASH_SQL})
    metadata = _hash_session_rows(conn, ids, queries)
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    stamp = try_source_stamp(path) if path else None
    if (stamp and stamp[0][2] >= MIN_BYTES and WORKERS >= 2 and len(jobs) >= 2
            and not conn.in_transaction and not multiprocessing.current_process().daemon):
        try:
            with ProcessPoolExecutor(max_workers=min(WORKERS, len(jobs)),
                                     mp_context=multiprocessing.get_context("spawn")) as pool:
                result = _join_hashes(metadata, jobs, _worker_hashes(pool, path, jobs))
            if stamp != try_source_stamp(path):
                raise sqlite3.DatabaseError("the database changed while hashing")
            return result
        except (OSError, RuntimeError, sqlite3.Error, ValueError):
            # Failed workers cannot contribute partial hashes.
            pass
    return _join_hashes(metadata, jobs, (_range_hashes(conn, job) for job in jobs))


def candidate_rows(
    conn: sqlite3.Connection, path: str, stamp: tuple, rows: list[sqlite3.Row], seen: set[str],
    skip: DatabaseFilter,
) -> list[sqlite3.Row] | None:
    ids = {r["id"] for r in rows if isinstance(r["id"], str)}
    from .zcode import _SELECT_MESSAGES_WITH_PARTS

    excluded = verified_exclusions(
        conn, path, stamp, ids, seen, "zcode-range-fingerprints", session_fingerprints, skip,
        history_sql=_SELECT_MESSAGES_WITH_PARTS,
    )
    if excluded is None:
        return None
    seen.update(excluded)
    candidates = []
    for row in rows:
        sid = row["id"]
        if isinstance(sid, str) and sid not in seen:
            seen.add(sid)
            candidates.append(row)
    return candidates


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
        db.execute(f"PRAGMA mmap_size={_MMAP_BYTES}")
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


def _read_ahead(path: str, size: int, parts: int) -> Generator[None, None, None]:
    """Advance optional OS hints as part ranges complete. SQLite still reads all rows."""
    if not hasattr(os, "posix_fadvise") or not hasattr(os, "POSIX_FADV_WILLNEED"):
        return
    try:
        with open(path, "rb") as source:
            fd = source.fileno()
            # Keep the original single hint for mapped files and avoid a
            # file-wide stream of requests on arbitrarily large databases.
            if size <= _MMAP_BYTES or size > 4 * _READ_AHEAD_LIMIT or not parts:
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_WILLNEED)
                return
            # File offsets are estimates, never row boundaries. Keep two waves
            # of ranges in flight, bounded even on sparse or oversized stores.
            blocks = (size + _ADVICE_BLOCK - 1) // _ADVICE_BLOCK
            lead = min(_READ_AHEAD_LIMIT // _ADVICE_BLOCK, (2 * WORKERS * blocks + parts - 1) // parts)
            cursor = 0
            for done in range(parts):
                start = done * blocks // parts
                stop = min(blocks, start + lead)
                for block in range(max(cursor, start), stop):
                    pos = block * _ADVICE_BLOCK
                    os.posix_fadvise(fd, pos, min(_ADVICE_BLOCK, size - pos), os.POSIX_FADV_WILLNEED)
                cursor = stop
                if cursor == blocks:
                    return
                yield
    except (OSError, OverflowError):
        return  # Unsupported advice must never fail or restart a scan.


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
        parts = sum(job[1] == "part" for job in jobs)
        with ProcessPoolExecutor(max_workers=WORKERS, mp_context=multiprocessing.get_context("spawn")) as pool:
            results = pool.map(_scan, jobs)
            with closing(_read_ahead(path, stamp[0][2], parts)) as hints:
                next(hints, None)
                batches = []
                for batch in results:
                    batches.append(batch)
                    next(hints, None)
        if try_source_stamp(path) != stamp:
            return {}
        return _combine(batches, sessions)
    except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError):
        # Unsupported schemas, unavailable workers and locked databases use the serial reader.
        return {}
