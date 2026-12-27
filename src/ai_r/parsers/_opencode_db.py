"""OpenCode SQLite connection-pooling helpers.

Split out of :mod:`ai_r.parsers.opencode` so the parser module carries
less surface.  This module owns the **pure** connection-management
plumbing that is never monkeypatched by the test-suite:

* the per-thread TTL-bounded read-only connection pool
  (:func:`_pooled_conn`);
* :class:`_PoolOpenError` and :func:`_close_pooled`;
* :func:`_iter_dbs`, the generator that walks every readable DB.

The *behavioural* DB layer — :func:`_open_db` (lock retry + /tmp-copy
fallback), :func:`_resolve_db_paths` (multi-location discovery) and the
orphaned-temp-file sweeper (:func:`_sweep_temp_copies` /
:func:`_maybe_sweep_temp_copies`) — stays in :mod:`ai_r.parsers.opencode`
because the tests monkeypatch their module-level dependencies
(``sqlite3``, ``time``, ``glob``, ``_active_temp_conns``, ...) *via the
``opencode`` module object*, and those patches only take effect while
the bodies live in ``opencode``'s namespace.

This module therefore resolves :func:`_open_db` and
:func:`_resolve_db_paths` lazily through ``opencode`` at call time
(avoids an import cycle) so the pool/iterator always invoke the
(patchable) implementations that live there.
"""
from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from typing import Iterable, Optional, Tuple

from .models import Message

_EPOCH_ZERO = datetime.fromtimestamp(0, tz=timezone.utc)


def _epoch_ms_to_datetime(ms: object) -> Optional[datetime]:
    """Epoch-millis -> tz-aware datetime, or ``None`` when the cell is unusable."""
    if isinstance(ms, bool) or not isinstance(ms, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _sqlite_text(raw: bytes) -> Optional[str]:
    """Let other rows survive a TEXT cell that SQLite cannot decode."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def session_fingerprints(conn: sqlite3.Connection, ids: set[str]) -> dict[str, str]:
    """Hash the rows used by both readers, including legacy tails and tool parts."""
    conn.execute("PRAGMA mmap_size=2147418112")
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    hashes = {sid: sha256() for sid in ids}
    queries = {
        "session": "SELECT id,* FROM session ORDER BY id",
        "session_v2": "SELECT id,* FROM session_v2 ORDER BY id",
        "message": "SELECT session_id,id,time_created,time_updated,CAST(data AS BLOB) FROM message NOT INDEXED",
        "part": "SELECT m.session_id,p.id,p.message_id,p.time_created,CAST(p.data AS BLOB) "
                "FROM part p NOT INDEXED JOIN message m ON m.id=p.message_id",
        "session_message": "SELECT session_id,id,type,seq,time_created,time_updated,CAST(data AS BLOB) "
                           "FROM session_message NOT INDEXED",
        "session_part": "SELECT session_id,message_id,ordinal,call_id,time_created,CAST(data AS BLOB) "
                        "FROM session_part NOT INDEXED",
    }
    for table, sql in queries.items():
        if table not in tables:
            continue
        if table in ("message", "session_message"):
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if "time_updated" not in columns:
                sql = sql.replace(",time_updated,", ",")
        # Storage order can change after VACUUM. A different order only causes
        # a fresh parse, so the large part tables need no sorting.
        for row in conn.execute(sql):
            checksum = hashes.get(row[0])
            if checksum is None:
                continue
            checksum.update(table.encode())
            # Keep large JSON bodies out of repr() and never store them in the index.
            checksum.update(repr(tuple(row[1:-1])).encode())
            value = row[-1]
            content = value if isinstance(value, bytes) else repr(value).encode()
            checksum.update(len(content).to_bytes(8, "big"))
            checksum.update(content)
    return {sid: checksum.hexdigest() for sid, checksum in hashes.items()}


def _json_or_none(blob: object) -> Optional[dict]:
    if not isinstance(blob, str) or not blob.strip():
        return None
    try:
        rec = json.loads(blob)
    except (TypeError, ValueError, RecursionError):
        return None
    return rec if isinstance(rec, dict) else None


@dataclass
class _RowLoss:
    """Count unreadable JSON objects once per SQLite history read."""

    messages: int = 0
    parts: int = 0
    damaged_bodies: set[str] = field(default_factory=set)

    def message(self, raw: object) -> Optional[dict]:
        data = _json_or_none(raw)
        if data is None:
            self.messages += 1
        return data

    def part(self, raw: object, mid: str) -> Optional[dict]:
        data = _json_or_none(raw)
        if data is None:
            self.parts += 1
            self.damaged_bodies.add(mid)
        return data

    def keep(self, mid: str, msg: Message) -> bool:
        return mid not in self.damaged_bodies or bool(
            msg.text or msg.thinking or msg.tool_use or msg.tool_result or msg.user_refs or msg.qa
        )

    def report(self, agent: str) -> None:
        if self.messages or self.parts:
            logging.getLogger(__name__).warning(
                "%s SQLite read incomplete: messages=%d parts=%d", agent, self.messages, self.parts
            )


def _stringify(value: object) -> str:
    """Best-effort serialise a tool input/output value to a string."""
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def _normalize_tokens(tokens: object) -> Optional[dict]:
    """Normalize a ``tokens`` block into ``{input, output, reasoning, cache_read, cache_write, total}``."""
    if not isinstance(tokens, dict):
        return None
    cache = tokens.get("cache")
    cache = cache if isinstance(cache, dict) else {}
    pairs = (
        ("input", tokens.get("input")),
        ("output", tokens.get("output")),
        ("reasoning", tokens.get("reasoning")),
        ("cache_read", cache.get("read")),
        ("cache_write", cache.get("write")),
    )
    block = {
        k: val if isinstance(val, int) and not isinstance(val, bool) else 0
        for k, val in pairs
    }
    total = sum(block.values())
    return {**block, "total": total} if total > 0 else None

# --- TTL-bounded per-thread RO connection pool -------------------------
#
# MCP server tools run sync in a ThreadPoolExecutor → the parser is
# called from multiple threads.  Each thread gets its own cached RO
# connection (``threading.local()``); a cached conn is reused only
# while younger than :data:`_CONN_TTL_SEC`, which bounds the connection
# lifetime and avoids serving stale WAL snapshots indefinitely.  On
# cache miss / expiry / lock the pool delegates (re)opening to
# :func:`_open_db` (in opencode.py), which already implements the
# retry + /tmp-copy fallback contract — that logic is NOT duplicated
# here.
_CONN_TTL_SEC = 60  # seconds a cached RO connection may be reused

_conn_pool = threading.local()


class _PoolOpenError(RuntimeError):
    """Raised internally when :func:`_open_db` returns ``None``."""

    def __init__(self, db_path: str) -> None:
        super().__init__(f"Could not open OpenCode DB: {db_path}")


def _close_pooled(conn: sqlite3.Connection) -> None:
    """Close a (possibly temp-copy) pooled connection, best-effort."""
    try:
        conn.close()
    except Exception:
        pass


def _pooled_conn(db_path: str):
    """Context manager yielding a cached RO connection for ``db_path``.

    Each thread keeps at most one cached connection per DB path.  A
    cached connection is reused only while younger than
    :data:`_CONN_TTL_SEC`; otherwise it is closed and reopened.  All
    (re)opening goes through :func:`_open_db` (opencode.py) so the
    lock-fallback / /tmp-copy contract is preserved.

    The connection is NOT closed on context exit — it stays cached for
    the next call on the same thread.  Closes happen only on expiry
    (next call past TTL) or process teardown (atexit / GC).
    """
    # Lazy import: opencode.py imports from this module at load time, so
    # importing it here (at call time, not module time) breaks the cycle
    # and — crucially — always resolves to whatever
    # ``opencode._open_db`` currently is, so test monkeypatches of
    # ``opencode.sqlite3`` / ``opencode._open_db`` stay in effect.
    from . import opencode

    @contextlib.contextmanager
    def _cm():
        cache = getattr(_conn_pool, "conns", None)
        if cache is None:
            cache = {}
            _conn_pool.conns = cache

        from ._history import mark_interrupted, try_source_stamp
        stamp = try_source_stamp(db_path)
        entry = cache.get(db_path)
        conn: Optional[sqlite3.Connection] = None
        if entry is not None:
            cached_conn, opened_at, previous = entry
            if stamp is not None and stamp == previous and time.monotonic() - opened_at < _CONN_TTL_SEC:
                conn = cached_conn

        if conn is None:
            # Close + drop any stale cached entry, then (re)open.
            if db_path in cache:
                old_conn, _, _ = cache.pop(db_path)
                _close_pooled(old_conn)
            conn = opencode._open_db(db_path)
            if conn is None:
                mark_interrupted()
                # Nothing to yield; let the caller's ``if conn is not
                # None`` / exception handling deal with it.
                raise _PoolOpenError(db_path)
            if getattr(conn, "_ai_r_temp_path", None):
                mark_interrupted()
                stamp = None
            cache[db_path] = (conn, time.monotonic(), stamp)

        try:
            yield conn
        except sqlite3.Error:
            mark_interrupted()
            # A SQLite error mid-use likely means the cached conn is
            # bad — drop it so the next call reopens.
            cache.pop(db_path, None)
            _close_pooled(conn)
            raise

    return _cm()


def _iter_dbs(
    base_dir: Optional[str], override: Optional[str]
) -> Iterable[Tuple[str, sqlite3.Connection]]:
    """Yield ``(path, conn)`` for every readable OpenCode DB.

    Uses the per-thread TTL-bounded connection pool; the yielded
    connection is NOT closed on exhaustion of the generator (it stays
    cached for reuse).  Connections that fail to open are silently
    skipped.

    Path discovery goes through :func:`_resolve_db_paths` in
    opencode.py (resolved lazily) so test monkeypatches of
    ``ai_r.parsers.opencode._resolve_db_paths`` stay in effect.
    """
    from . import opencode

    for path in opencode._resolve_db_paths(base_dir, override):
        try:
            with _pooled_conn(path) as conn:
                yield path, conn
        except _PoolOpenError:
            continue
