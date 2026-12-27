"""OpenCode session parser.

OpenCode stores everything in a single SQLite database.  The current
installations we know about:

* Native: ``~/.local/share/opencode/opencode.db``.
* Snap VSCode: ``~/snap/code/<revision>/.local/share/opencode/opencode.db``.
* Snap OpenCode: ``~/snap/opencode/<revision>/.local/share/opencode/opencode.db``.

All three are searched (deduplicated by ``realpath``) and queried
transparently. The default and Snap roots honor AI_R_HOME.
An override path can be supplied via
``$OPENCODE_DB`` or the ``base_dir`` argument (the latter must point
to a directory containing ``opencode.db``).

Schema (relevant columns only)::

    CREATE TABLE session (
        id              TEXT PRIMARY KEY,
        parent_id       TEXT,
        title           TEXT,
        directory       TEXT,       -- project dir (newer schemas only;
                                    -- surfaced as Session.project_dir,
                                    -- legacy DBs degrade to None)
        time_created    INTEGER,    -- ms epoch
        time_updated    INTEGER,    -- ms epoch
        ... (other fields ignored)
    );
    CREATE TABLE message (
        id              TEXT PRIMARY KEY,
        session_id      TEXT NOT NULL REFERENCES session(id),
        time_created    INTEGER NOT NULL,
        time_updated    INTEGER NOT NULL,
        data            TEXT NOT NULL  -- JSON metadata: role/time/agent/model
    );
    CREATE TABLE part (
        id              TEXT PRIMARY KEY,
        message_id      TEXT NOT NULL REFERENCES message(id),
        session_id      TEXT NOT NULL,
        time_created    INTEGER NOT NULL,
        time_updated    INTEGER NOT NULL,
        data            TEXT NOT NULL  -- JSON: {type, text|tool|state|...}
    );

``message.data`` carries only metadata (``role``, ``time``,
``agent``, ``model``); the actual message **text and tool calls live
in the ``part`` table**, one row per part, linked to the message by
``part.message_id`` and ordered by ``part.time_created`` (ties broken
by ``part.id``).

Observed ``part.data`` shapes (``data.type``):

* ``text``        — ``{"type":"text","text":"..."}``
* ``reasoning``   — ``{"type":"reasoning","text":"...", "time":{...}}``
* ``tool``        — single combined call+result:
  ``{"type":"tool","tool":"<name>","callID":"...","state":{
     "status":"completed|error|running",
     "input":{...},          # tool-call arguments
     "output":"..."          # tool-result content (absent on error)
  }}``
* ``step-start``  — ``{"type":"step-start","snapshot":"..."}`` (boundary)
* ``step-finish`` — ``{"type":"step-finish","tokens":{...}}`` (boundary)
* ``file``        — ``{"type":"file","mime":...,"url":"data:..."}`` (metadata kept)
* ``patch``       — ``{"type":"patch","hash":...,"files":[...]}`` (metadata kept)

A ``tool`` part is BOTH the call (``tool``+``state.input``) and the
result (``state.output``) in one row; the parser emits a
``tool_use`` entry for the call and a ``tool_result`` entry for the
output.
"""

from __future__ import annotations

import atexit
import dataclasses
import glob
import hashlib
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from .._local_index import digest, load_index, save_index, uuid_index_dir

# Connection-pool plumbing lives in ._opencode_db; the *behavioural* DB
# layer (lock retry, /tmp-copy fallback, orphan sweeper, path discovery)
# stays below in this module because the test-suite monkeypatches its
# module-level dependencies (``sqlite3``, ``time``, ``glob``,
# ``_active_temp_conns``, ...) through the ``opencode`` module object,
# and those patches only take effect while the bodies live here.
from ._opencode_db import (
    _EPOCH_ZERO,  # noqa: F401  re-export
    _PoolOpenError,  # noqa: F401  re-export
    _RowLoss,
    _sqlite_text,
    _close_pooled,  # noqa: F401  re-export
    _epoch_ms_to_datetime,
    _iter_dbs,
    _json_or_none,
    _normalize_tokens,
    _pooled_conn,  # noqa: F401  re-export
    _stringify,
    session_fingerprints,
)
from ._opencode_v2 import (
    has_table as _has_table,
    v2_extract_messages as _v2_extract_messages,
    v2_list_sessions as _v2_list_sessions,
    v2_read_session as _v2_read_session,
    v2_read_token_usage as _v2_read_token_usage,
    v2_session_exists as _v2_session_exists,
)
from ._common import _qa_from_structured_answers, fold_orphan_thinking
from ..redact import truncate_title
from ._history import annotate_history, annotate_inventory, mark_interrupted, try_source_stamp
from .models import AgentName, Message, Session
from ..user_refs import make_user_ref


_DEFAULT_DB = ".local/share/opencode/opencode.db"

# Temp DB copies orphan on crash/SIGKILL/MCP-client disconnect.  The
# sweeper (below) unlinks any ``/tmp/ai_r_opencode_*.db`` older than
# this TTL so a concurrent live request's fresh temp file is never
# removed.
_TEMP_DB_TTL_SEC = 1800  # 30 minutes

# The sweeper is throttled rather than once-per-process so a long-lived
# MCP server keeps reaping orphans created mid-lifetime.  It runs at
# most every ``_SWEEP_MIN_INTERVAL_SEC``, driven lazily by
# :func:`_open_db` calls (never at import time, to keep tests
# side-effect free).
_SWEEP_MIN_INTERVAL_SEC = 300  # 5 minutes

# Hard cap on *orphaned* temp copies kept on disk.  Under sustained
# lock contention newer-than-TTL files can stack up; once orphans
# exceed this the oldest are reaped regardless of age.  Live (tracked)
# temp files are never removed.
_MAX_TEMP_FILES = 8


class _TemporaryCopyConnection(sqlite3.Connection):
    """SQLite connection that removes its temporary DB copy on close."""

    _ai_r_temp_path: str | None = None

    def close(self) -> None:
        temp_path = self._ai_r_temp_path
        try:
            super().close()
        finally:
            if temp_path:
                _untrack_temp_connection(self)
                try:
                    os.unlink(temp_path)
                except FileNotFoundError:
                    pass
                self._ai_r_temp_path = None


# Protect live temporary copies from the age and count limits of the sweeper.
_active_temp_conns: set[sqlite3.Connection] = set()
_active_temp_conns_lock = threading.Lock()
_last_sweep_ts: float = 0.0
_sweeper_lock = threading.Lock()


def _live_temp_paths() -> set[str | None]:
    """Return temp-file paths owned by currently-open temp-copy conns."""
    with _active_temp_conns_lock:
        return {getattr(c, "_ai_r_temp_path", None) for c in _active_temp_conns}


def _track_temp_connection(conn: sqlite3.Connection) -> None:
    with _active_temp_conns_lock:
        _active_temp_conns.add(conn)


def _untrack_temp_connection(conn: sqlite3.Connection) -> None:
    with _active_temp_conns_lock:
        _active_temp_conns.discard(conn)


def _sweep_temp_copies() -> None:
    """Remove expired or excess orphan copies, oldest first. Keep all live copies."""

    def _mtime(p: str) -> float:
        try:
            return os.path.getmtime(p)
        except OSError:
            return float("inf")

    live = _live_temp_paths()

    def _orphans() -> list[str]:
        return sorted(
            (f for f in glob.glob("/tmp/ai_r_opencode_*.db") if f not in live),
            key=_mtime,
        )

    # Pass 1: age-reap.
    cutoff = time.time() - _TEMP_DB_TTL_SEC
    for stale in _orphans():
        if _mtime(stale) < cutoff:
            try:
                os.unlink(stale)
            except (FileNotFoundError, PermissionError, OSError):
                continue
    # Pass 2: count-cap — keep only the newest _MAX_TEMP_FILES orphans.
    for stale in _orphans()[:-_MAX_TEMP_FILES]:
        try:
            os.unlink(stale)
        except (FileNotFoundError, PermissionError, OSError):
            continue


def _maybe_sweep_temp_copies() -> None:
    """Run :func:`_sweep_temp_copies` at most every ``_SWEEP_MIN_INTERVAL_SEC``.

    Throttled (not once-per-process) so a long-lived MCP server keeps
    reaping orphans created mid-lifetime.  Lazy, driven by
    :func:`_open_db` calls — never at import time.
    """
    global _last_sweep_ts
    now = time.time()
    with _sweeper_lock:
        if now - _last_sweep_ts < _SWEEP_MIN_INTERVAL_SEC:
            return
        _last_sweep_ts = now
    _sweep_temp_copies()


def _atexit_close_temp_connections() -> None:
    """Close (and thus unlink) temp-copy connections still tracked."""
    with _active_temp_conns_lock:
        conns = list(_active_temp_conns)
        _active_temp_conns.clear()
    for conn in conns:
        try:
            conn.close()
        except Exception:
            pass


atexit.register(_atexit_close_temp_connections)


def _expand(path: str) -> str:
    return str(Path(path).expanduser())


def _default_home() -> Path:
    return Path(os.environ.get("AI_R_HOME") or "~").expanduser()


def _resolve_db_paths(
    base_dir: Optional[str] = None,
    override: Optional[str] = None,
) -> List[str]:
    """Return all OpenCode DB paths that exist, in priority order.

    Priority:

    1. ``override`` (if given and a regular file).
    2. ``$OPENCODE_DB`` env var.
    3. ``base_dir/opencode.db`` (if ``base_dir`` is supplied).
    4. Native ``~/.local/share/opencode/opencode.db``.
    5. All ``~/snap/code/*/.local/share/opencode/opencode.db``.
    6. All ``~/snap/opencode/*/.local/share/opencode/opencode.db``.
    """
    candidates: List[str] = []

    def _add(path: str) -> None:
        if path and os.path.isfile(path):
            candidates.append(path)

    if override:
        _add(override)
    env_override = os.environ.get("OPENCODE_DB")
    if env_override:
        _add(env_override)
    if base_dir:
        _add(os.path.join(base_dir, "opencode.db"))

    home = _default_home()
    _add(str(home / _DEFAULT_DB))

    for pattern in (
        "snap/code/*/.local/share/opencode/opencode.db",
        "snap/opencode/*/.local/share/opencode/opencode.db",
    ):
        for p in sorted(glob.glob(pattern, root_dir=home)):
            _add(str(home / p))

    # Dedupe by realpath so the "current" symlink and the real revision
    # don't both appear.
    seen: set[str] = set()
    deduped: List[str] = []
    for p in candidates:
        real = os.path.realpath(p)
        if real in seen:
            continue
        seen.add(real)
        deduped.append(p)
    return deduped


def source_roots(base_dir: Optional[str] = None) -> List[str]:
    """Candidate OpenCode DB path(s) — existing ones, else the defaults.

    :func:`_resolve_db_paths` only returns DB files that exist; when none
    do, :mod:`ai_r.diagnostics` still needs the locations that were
    *looked at*, so fall back to the candidate paths (env override,
    ``base_dir``, native default) unfiltered.
    """
    existing = _resolve_db_paths(base_dir)
    if existing:
        return list(existing)
    fallbacks: List[str] = []
    env_override = os.environ.get("OPENCODE_DB")
    if env_override:
        fallbacks.append(_expand(env_override))
    if base_dir:
        fallbacks.append(os.path.join(base_dir, "opencode.db"))
    fallbacks.append(str(_default_home() / _DEFAULT_DB))
    return fallbacks


def _open_db(db_path: str) -> Optional[sqlite3.Connection]:
    """Open an OpenCode DB read-only, retrying on lock, falling back to copy."""
    _maybe_sweep_temp_copies()
    for backoff in (0.0, 0.5, 1.0, 2.0):
        try:
            uri = f"file:{db_path}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=30.0)
            conn.text_factory = _sqlite_text
            conn.execute("PRAGMA busy_timeout = 30000")
            return conn
        except sqlite3.OperationalError as exc:
            if "database is locked" not in str(exc):
                break
            if backoff:
                time.sleep(backoff)
        except Exception:
            break

    try:
        stamp = try_source_stamp(db_path)
        if stamp is None or stamp[1] is not None:
            return None
        h = hashlib.sha1(db_path.encode()).hexdigest()[:16]
        fd, tmp_path = tempfile.mkstemp(
            prefix=f"ai_r_opencode_{h}_",
            suffix=".db",
        )
        os.close(fd)
        shutil.copy2(db_path, tmp_path)
        if try_source_stamp(db_path) != stamp:
            os.unlink(tmp_path)
            return None
        os.chmod(tmp_path, 0o600)
        conn = sqlite3.connect(
            tmp_path,
            timeout=30.0,
            factory=_TemporaryCopyConnection,
        )
        conn._ai_r_temp_path = tmp_path
        _track_temp_connection(conn)
        conn.text_factory = _sqlite_text
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn
    except Exception:
        if "tmp_path" in locals():
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
        return None


_PartTuple = Tuple[dict, Optional[int]]

_TITLE_MAX_LEN = 100


def _row_to_session(row: sqlite3.Row, db_path: str) -> Session:
    sid, title, time_created, time_updated, parent_id = (
        row["id"],
        row["title"],
        row["time_created"],
        row["time_updated"],
        row["parent_id"],
    )
    # ``session.directory`` is the project directory the session ran in.
    # Old OpenCode schemas predate the column — the legacy-SELECT fallback
    # (see _execute_session_select) yields rows without it → None, never
    # fabricated.
    directory = row["directory"] if "directory" in row.keys() else None
    if not (isinstance(directory, str) and directory.strip()):
        directory = None
    date = _epoch_ms_to_datetime(time_updated or time_created or 0) or _EPOCH_ZERO
    # ``title`` / ``parent_id`` are untrusted cells too: SQLite returns
    # whatever was stored (BLOB, int, NULL).  A bytes title used to land in
    # ``Session.title`` and blow up ``search`` one call later on ``.lower()``.
    clean_title = (title.strip() if isinstance(title, str) else "") or "Untitled"
    parent = parent_id if isinstance(parent_id, str) and parent_id else None
    return Session(
        uuid=sid,
        agent=AgentName.OPENCODE,
        title=truncate_title(clean_title, _TITLE_MAX_LEN),
        date=date,
        path=db_path,
        message_count=0,  # filled by the caller with a per-row count
        parent_uuid=parent,
        # A row with a parent is a spawned sub-session: keep ``kind``
        # consistent with ``parent_uuid`` so kind-based filters see it.
        kind="subagent" if parent else "agent",
        project_dir=directory,
        # OpenCode's schema carries no launch-surface signal (the
        # ``agent`` column is the *mode* — plan/build — not a surface).
        launch_surface=None,
        extra={
            "time_created": time_created,
            "time_updated": time_updated,
        },
    )


_SESSION_COLUMNS = "id, title, time_created, time_updated, parent_id"
# ``directory`` (the session's project dir) appeared in newer OpenCode
# schemas; the legacy variants below keep old DBs readable (a missing
# column would otherwise abort the whole per-DB scan).
_SELECT_SESSION = (
    f"SELECT {_SESSION_COLUMNS}, directory FROM session WHERE id = ?"
)
_SELECT_SESSION_LEGACY = (
    f"SELECT {_SESSION_COLUMNS} FROM session WHERE id = ?"
)
_SELECT_ALL_SESSIONS = (
    f"SELECT {_SESSION_COLUMNS}, directory FROM session "
    "ORDER BY time_updated DESC"
)
_SELECT_ALL_SESSIONS_LEGACY = (
    f"SELECT {_SESSION_COLUMNS} FROM session ORDER BY time_updated DESC"
)
_SELECT_MESSAGE_COUNT = "SELECT COUNT(*) FROM message WHERE session_id = ?"
# Metadata-only rows (role/model live in ``message.data``; the text bodies
# live in ``part`` and are NOT read here), in message order — feeds the
# ``Session.models`` rollup without touching the part table.
_SELECT_MESSAGE_DATA = (
    "SELECT data FROM message WHERE session_id = ? ORDER BY time_created, id"
)


def _session_models(cursor: sqlite3.Cursor, sid: str) -> Tuple[str, ...]:
    """Unique assistant ``modelID`` values for one session, in order.

    Parsed in Python from the metadata JSON (no ``json_extract``
    dependency — an old SQLite without JSON1 must not abort session
    enumeration).  Rows that fail to parse contribute nothing.
    """
    models: List[str] = []
    for (blob,) in cursor.execute(_SELECT_MESSAGE_DATA, (sid,)):
        data = _json_or_none(blob)
        if data is None or data.get("role") != "assistant":
            continue
        model = _message_model(data)
        if model is not None and model not in models:
            models.append(model)
    return tuple(models)


def _execute_session_select(
    cursor: sqlite3.Cursor,
    sql: str,
    legacy_sql: str,
    params: tuple = (),
) -> sqlite3.Cursor:
    """Execute a session SELECT, degrading to the legacy column set.

    Newer OpenCode schemas carry ``session.directory``; on an old DB the
    extended SELECT raises ``OperationalError: no such column`` — retry
    with the legacy statement so old installations keep enumerating
    (their sessions then surface with ``project_dir=None``).
    """
    try:
        return cursor.execute(sql, params)
    except sqlite3.OperationalError as exc:
        if "no such column" not in str(exc):
            raise
        return cursor.execute(legacy_sql, params)


def _v1_sessions_from_conn(
    conn: sqlite3.Connection,
    db_path: str,
    seen_ids: set[str],
    sql: str,
    legacy_sql: str,
    params: tuple = (),
    stamp: tuple | None = None,
    *,
    inspect_history: bool = True,
) -> List[Session]:
    """Read legacy ``session`` rows from ``conn``, skipping ``seen_ids``."""
    if not _has_table(conn, "session"):
        return []
    conn.row_factory = sqlite3.Row
    list_cursor = conn.cursor()
    count_cursor = conn.cursor()
    rows = list(_execute_session_select(list_cursor, sql, legacy_sql, params))
    out: List[Session] = []
    for row in rows:
        sid = row["id"]
        if sid in seen_ids:
            continue
        seen_ids.add(sid)
        count = count_cursor.execute(_SELECT_MESSAGE_COUNT, (sid,)).fetchone()[0]
        session = _row_to_session(row, db_path)
        out.append(dataclasses.replace(
            session,
            message_count=int(count),
            models=_session_models(count_cursor, sid),
        ))
    if not inspect_history:
        return out
    return annotate_history(conn, out, scoped=True) if params else annotate_inventory(conn, out, stamp)


def list_sessions(
    base_dir: Optional[str] = None,
    override: Optional[str] = None,
) -> List[Session]:
    """Return every OpenCode session, deduplicated across v2/v1 and all DBs."""
    return candidate_sessions(None, base_dir, override)


def _database_fingerprints(
    conn: sqlite3.Connection, path: str, stamp: tuple, ids: set[str]
) -> dict[str, str]:
    """Reuse a verified database independently of other OpenCode installations."""
    cache = uuid_index_dir() / (digest(("opencode-fingerprints", 1, path)) + ".json")
    version = digest(stamp)
    stored = load_index(cache)
    if isinstance(stored, list) and len(stored) == 2 and stored[0] == version:
        rows = stored[1]
        if isinstance(rows, dict) and rows.keys() == ids and all(isinstance(v, str) for v in rows.values()):
            return rows
    fingerprints = session_fingerprints(conn, ids)
    if try_source_stamp(path) == stamp:
        save_index(cache, [version, fingerprints])
    return fingerprints


def candidate_sessions(
    skip: Callable[[str, tuple, dict[str, str]], set[str]] | None,
    base_dir: Optional[str] = None,
    override: Optional[str] = None,
) -> List[Session]:
    sessions: List[Session] = []
    seen_ids: set[str] = set()
    stamps = {path: try_source_stamp(path) for path in _resolve_db_paths(base_dir, override)}
    for db_path, conn in _iter_dbs(base_dir, override):
        try:
            stamp = stamps.get(db_path)
            candidates = None
            if skip and stamp and not getattr(conn, "_ai_r_temp_path", None):
                ids = {row[0] for table in ("session_v2", "session") if _has_table(conn, table)
                       for row in conn.execute(f"SELECT id FROM {table}")}
                try:
                    fingerprints = _database_fingerprints(conn, db_path, stamp, ids)
                except sqlite3.Error:
                    # A readable older schema can lack columns used by the index.
                    fingerprints = None
                if fingerprints is not None and try_source_stamp(db_path) == stamp:
                    seen_ids.update(skip(db_path, stamp, {sid: fingerprints[sid] for sid in ids - seen_ids}))
                    candidates = ids - seen_ids
                    if not candidates:
                        continue
                else:
                    mark_interrupted()
            if candidates is not None and len(candidates) == 1:
                item = _v2_read_session(conn, db_path, next(iter(candidates)))
                v2 = [item] if item else []
            else:
                v2 = _v2_list_sessions(conn, db_path)
            if skip is None:
                annotate_inventory(conn, v2, stamp)
            for s in v2:
                if s.uuid not in seen_ids:
                    seen_ids.add(s.uuid)
                    sessions.append(s)
            sessions.extend(_v1_sessions_from_conn(
                conn, db_path, seen_ids, _SELECT_ALL_SESSIONS, _SELECT_ALL_SESSIONS_LEGACY,
                stamp=stamp, inspect_history=skip is None,
            ))
        except sqlite3.Error:
            mark_interrupted()
            continue

    sessions.sort(key=lambda s: s.date, reverse=True)
    return sessions


def _read_session_by_uuid(
    uuid: str,
    base_dir: Optional[str],
    override: Optional[str],
) -> Session:
    if not uuid or not isinstance(uuid, str):
        raise ValueError(f"Invalid OpenCode session uuid: {uuid!r}")
    if any(c.isspace() for c in uuid) or "/" in uuid or "\\" in uuid:
        raise ValueError(f"Invalid OpenCode session uuid: {uuid!r}")

    for db_path, conn in _iter_dbs(base_dir, override):
        try:
            v2_sess = _v2_read_session(conn, db_path, uuid)
            if v2_sess is not None:
                return annotate_history(conn, [v2_sess], single=True)[0]
            if not _has_table(conn, "session"):
                continue
            conn.row_factory = sqlite3.Row
            session_cursor = conn.cursor()
            count_cursor = conn.cursor()
            row = _execute_session_select(
                session_cursor, _SELECT_SESSION, _SELECT_SESSION_LEGACY, (uuid,)
            ).fetchone()
            if row is None:
                continue
            count = count_cursor.execute(
                _SELECT_MESSAGE_COUNT, (uuid,)
            ).fetchone()[0]
            session = _row_to_session(row, db_path)
            # See list_sessions: replace() preserves kind / parent_uuid.
            item = dataclasses.replace(
                session,
                message_count=int(count),
                models=_session_models(count_cursor, uuid),
            )
            return annotate_history(conn, [item], single=True)[0]
        except sqlite3.Error:
            mark_interrupted()
            continue
    raise FileNotFoundError(f"OpenCode session {uuid!r} not found")


def read_session(
    uuid: str,
    base_dir: Optional[str] = None,
    override: Optional[str] = None,
) -> Session:
    """Read a single OpenCode session by ``uuid``.

    Raises:
        FileNotFoundError: no DB contains a session with this id.
        ValueError: ``uuid`` is malformed.
    """
    return _read_session_by_uuid(uuid, base_dir, override)



# Order: message row first (so messages keep DB order), then parts by
# time_created (ties broken by id).  LEFT JOIN so a message with no
# parts still yields a row (with NULL part columns) — robust against
# older DBs / edge cases.
_SELECT_MESSAGES_WITH_PARTS = (
    "SELECT m.id AS mid, m.time_created AS mtime, m.data AS mdata, "
    "p.id AS pid, p.data AS pdata, p.time_created AS ptime "
    "FROM message m "
    "LEFT JOIN part p ON p.message_id = m.id "
    "WHERE m.session_id = ? {tail_filter} "
    "ORDER BY m.time_created, m.id, p.time_created, p.id"
)
_SELECT_MESSAGES_ONLY = (
    "SELECT id AS mid, time_created AS mtime, data AS mdata, "
    "NULL AS pid, NULL AS pdata, NULL AS ptime "
    "FROM message AS m WHERE session_id = ? {tail_filter} "
    "ORDER BY time_created, id"
)


_BINARY_PART_KEYS = {"base64", "blob", "bytes", "content", "contents", "data"}


# Deepest structure the metadata redactor will walk.  A corrupt ``file`` /
# ``patch`` part can nest deeper than the interpreter's recursion limit, which
# used to escape as RecursionError; past this depth the subtree is replaced by
# a marker — the same "omitted" idiom already used for binary / data-url
# payloads.  60 is an order of magnitude above any real part.
_MAX_PART_DEPTH = 60


def _compact_part_metadata(value: object, key: str = "", depth: int = 0) -> object:
    """Return part metadata with inline binary/blob payloads removed."""
    if depth > _MAX_PART_DEPTH:
        return {"omitted": "too-deep"}
    key_l = key.lower()
    if isinstance(value, str):
        if value.startswith("data:"):
            return {"omitted": "data-url"}
        if key_l in _BINARY_PART_KEYS:
            return {"omitted": "binary"}
        return value
    if isinstance(value, dict):
        compact: dict = {}
        for child_key, child_value in value.items():
            if not isinstance(child_key, str):
                continue
            compact[child_key] = _compact_part_metadata(
                child_value, child_key, depth + 1
            )
        return compact
    if isinstance(value, list):
        return [_compact_part_metadata(item, key, depth + 1) for item in value]
    return value


def _part_metadata_input(part: dict) -> str:
    metadata = {
        key: _compact_part_metadata(value, key)
        for key, value in part.items()
        if key != "type"
    }
    return _stringify(metadata)


def _user_ref_from_file_part(part: dict) -> dict:
    """Map a user-attached ``file`` part to a structured ``user_ref``.

    OpenCode records a user attachment as a ``file`` part carrying
    ``mime``/``filename`` alongside an inline ``url`` data-URL.  We reuse
    :func:`_compact_part_metadata` (never parse the data-URL by hand) to
    read the redacted metadata: an ``image/*`` mime → ``kind="image"``,
    otherwise ``kind="file"``; ``target`` is the ``filename`` when present,
    else ``None`` (honest absence).  ``origin`` is always ``"structured"``
    — the part is a distinct block, so the user definitely attached it.
    """
    meta = _compact_part_metadata(part)
    meta = meta if isinstance(meta, dict) else {}
    mime = meta.get("mime")
    filename = meta.get("filename")
    kind = "image" if isinstance(mime, str) and mime.startswith("image/") else "file"
    target = filename if isinstance(filename, str) and filename else None
    return make_user_ref(kind, target, "structured")


def _role_from_message_data(message_data: Optional[dict]) -> Optional[str]:
    """Map ``message.data.role`` → our role, or ``None`` if unusable.

    Real OpenCode messages carry ``role`` in ``{"user","assistant"}``.
    We also tolerate ``"tool"`` for forward-compat; unknown roles are
    rejected (returns ``None`` → message skipped).
    """
    if message_data is None:
        return None
    raw = message_data.get("role")
    if not isinstance(raw, str):
        return None
    role = raw.lower()
    if role in ("user", "assistant", "tool"):
        return role
    return None


def _message_model(message_data: dict) -> Optional[str]:
    """Return the assistant row's ``modelID``, or ``None`` without signal.

    OpenCode stores the producing model on the assistant message metadata
    (``message.data.modelID``, e.g. ``"big-pickle"``); the neighbouring
    ``providerID`` is deliberately not folded in — the raw model id is the
    signal, no invented ``provider/model`` taxonomy on top.
    """
    model = message_data.get("modelID")
    if isinstance(model, str) and model.strip():
        return model.strip()
    return None


def _build_message(
    message_data: Optional[dict],
    parts: List[_PartTuple],
    timestamp: Optional[datetime] = None,
) -> Optional[Message]:
    """Assemble a :class:`Message` from metadata + ordered ``(part, ptime)`` tuples.

    * ``text``      = concatenation of ``text`` parts only.
    * ``thinking``  = concatenation of ``reasoning`` parts (kept OUT of
                      ``text`` so narrative and model reasoning are never
                      conflated nor double-counted by token estimates —
                      matches how the Claude/Codex/Pi parsers surface
                      marked reasoning via :attr:`Message.thinking`).
    * ``tokens``    = the ``message.data.tokens`` block normalized via
                      :func:`_normalize_tokens` (``None`` when absent or
                      an all-zero placeholder).
    * ``tool_use``  = one entry per ``tool`` part
                      (``{name: tool, input: state.input, timestamp: ...}``).
                      The per-entry ``timestamp`` is the originating
                      part's ``time_created`` (UTC-aware); ``None`` when
                      the row lacked a part-time column.
    * ``tool_result`` = one entry per ``tool`` part that has a
                      ``state.output`` OR that errored
                      (``{content, is_error, tool_use_id}``).  ``is_error``
                      is ``True`` when ``state.status == "error"``.  An
                      errored tool with no ``output`` still yields a result
                      (empty content, ``is_error=True``) so the failure is
                      visible; only ``running`` tools remain omitted.
    * ``file``/``patch`` = metadata-only ``tool_use`` entries. Inline
                      data URLs / binary-looking payload fields are
                      redacted, so manifests and patch summaries remain
                      visible without blobs.
    * ``step-start``/``step-finish`` — boundary markers: skipped
                      (no text leak, no crash).
    """
    role = _role_from_message_data(message_data)
    if role is None:
        return None

    text_chunks: List[str] = []
    thinking_chunks: List[str] = []
    tool_use: List[dict] = []
    tool_result: List[dict] = []
    qa: List[dict] = []
    user_refs: List[dict] = []

    # Fallback: legacy DBs that stored content inside message.data.
    if message_data is not None and not parts:
        content = message_data.get("content")
        if isinstance(content, str) and content:
            text_chunks.append(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type", "")
                t = part.get("text", "")
                if ptype in ("text", "input_text", "output_text", "") and isinstance(t, str) and t:
                    text_chunks.append(t)

    for part, ptime in parts:
        ptype = part.get("type", "")
        ts_for_entry: Optional[datetime] = (
            _epoch_ms_to_datetime(ptime) if isinstance(ptime, int) else None
        )
        if ptype in ("text", "reasoning"):
            t = part.get("text", "")
            if isinstance(t, str) and t:
                (thinking_chunks if ptype == "reasoning" else text_chunks).append(t)
        elif ptype == "tool":
            name = part.get("tool") or part.get("toolName") or part.get("name") or ""
            state_raw = part.get("state")
            state: dict = state_raw if isinstance(state_raw, dict) else {}
            inp = state.get("input")
            call_id = part.get("callID") or part.get("callId")
            tu_entry: dict = {
                "name": name,
                "input": _stringify(inp),
                "timestamp": ts_for_entry,
            }
            if isinstance(call_id, str) and call_id:
                tu_entry["tool_use_id"] = call_id
            tool_use.append(tu_entry)
            output = state.get("output")
            is_error = state.get("status") == "error"
            # Emit a result whenever there is output OR the call errored
            # (errored calls frequently carry no ``output`` but the error
            # itself is the load-bearing signal — surface it).
            if output is not None or is_error:
                tr_entry: dict = {
                    "content": _stringify(output) if output is not None else "",
                    "is_error": is_error,
                }
                if isinstance(call_id, str) and call_id:
                    tr_entry["tool_use_id"] = call_id
                tool_result.append(tr_entry)
            # OpenCode's ``question`` tool is its interactive-question
            # surface: the offered questions live in ``state.input`` and
            # the chosen answers in ``state.metadata.answers`` (a list
            # parallel to the questions). Pair them into a ``qa`` entry.
            if name == "question":
                questions = inp.get("questions") if isinstance(inp, dict) else None
                metadata = state.get("metadata")
                answers = (
                    metadata.get("answers") if isinstance(metadata, dict) else None
                )
                qa.extend(_qa_from_structured_answers(questions, answers))
        elif ptype == "file" and role == "user":
            # A file the USER attached (image/document) — NOT an agent
            # action.  It previously landed in ``tool_use`` unconditionally,
            # making a user upload look like a tool the agent ran; route it
            # to ``user_refs`` instead so intent/reaction reads it correctly.
            user_refs.append(_user_ref_from_file_part(part))
        elif ptype in ("file", "patch"):
            # ``patch`` (an applied edit) and any ``file`` on an assistant
            # row are genuine agent artifacts → keep them as ``tool_use``.
            tool_use.append(
                {"name": ptype, "input": _part_metadata_input(part), "timestamp": ts_for_entry}
            )
        # step-start / step-finish / unknown → skip

    # Per-message exact usage: OpenCode keeps a ``tokens`` block inside
    # ``message.data``; an all-zero placeholder (incomplete message)
    # normalizes to None — absence is honest.
    tokens = (
        _normalize_tokens(message_data.get("tokens"))
        if message_data is not None
        else None
    )

    return Message(
        role=role,
        text="\n".join(text_chunks),
        tool_use=tuple(tool_use),
        tool_result=tuple(tool_result),
        timestamp=timestamp,
        qa=tuple(qa),
        thinking="\n".join(thinking_chunks),
        tokens=tokens,
        # OpenCode records the producing model on assistant metadata
        # (``message.data.modelID``); user rows carry none — honest None.
        model=(
            _message_model(message_data)
            if role == "assistant" and message_data is not None
            else None
        ),
        user_refs=tuple(user_refs),
    )


def _completed_boundary(conn: sqlite3.Connection, sid: str) -> Optional[str]:
    """Find a newer, finished legacy copy of the last shared assistant turn."""
    if any("time_updated" not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
           for table in ("message", "session_message")):
        return None
    row = conn.execute(
        "SELECT v.id,v.type,v.time_updated,v.data,m.time_updated,m.data FROM session_message v "
        "JOIN message m ON m.id=v.id AND m.session_id=v.session_id WHERE v.session_id=? "
        "AND lower(v.type) IN ('user','assistant','tool') ORDER BY v.seq DESC,v.time_created DESC,v.id DESC LIMIT 1",
        (sid,),
    ).fetchone()
    if row is None or row[1].lower() != "assistant":
        return None
    if not (isinstance(row[4], int) and isinstance(row[2], int) and row[4] > row[2]):
        return None
    new, old = (_json_or_none(row[i]) or {} for i in (3, 5))
    new_time, old_time = new.get("time"), old.get("time")
    if (isinstance(old_time, dict) and isinstance(old_time.get("completed"), int)
            and not (isinstance(new_time, dict) and isinstance(new_time.get("completed"), int))):
        return str(row[0])
    return None


_LEGACY_TAIL = (
    "AND (m.id = ? OR m.id NOT IN (SELECT id FROM session_message WHERE session_id = ? "
    "AND lower(type) IN ('user','assistant','tool')))"
)


def _extract_messages_from_db(session: Session) -> List[Message]:
    """Read all messages for ``uuid`` from an OpenCode SQLite DB (v2 or v1)."""
    loss = _RowLoss()
    try:
        return _read_history(session, loss)
    finally:
        loss.report("OpenCode")


def _read_history(session: Session, loss: _RowLoss) -> List[Message]:
    uuid = session.uuid
    messages: List[Message] = []
    try:
        cm = _pooled_conn(session.path)
        with cm as conn:
            v2_msgs = _v2_extract_messages(conn, uuid, loss)
            if v2_msgs is not None:
                if not session.extra.get("recovered_messages"):
                    return list(v2_msgs.values())
                messages.extend(v2_msgs.values())
                loss.damaged_bodies.clear()
            if not _has_table(conn, "message"):
                return messages
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            has_parts = _has_table(conn, "part")
            sql = _SELECT_MESSAGES_WITH_PARTS if has_parts else _SELECT_MESSAGES_ONLY
            params: tuple[Optional[str], ...] = (uuid,)
            tail_filter = ""
            boundary = None
            if v2_msgs is not None:
                boundary = _completed_boundary(conn, uuid)
                tail_filter = _LEGACY_TAIL
                params = (uuid, boundary, uuid)
            rows = cursor.execute(sql.format(tail_filter=tail_filter), params).fetchall()
    except _PoolOpenError:
        return messages
    except sqlite3.Error:
        return messages

    # Group consecutive rows by mid (ORDER BY keeps a message's rows
    # contiguous).  Each row carries one part (or NULL pdata for a
    # part-less message under LEFT JOIN).
    current_mid: Optional[str] = None
    current_data: Optional[dict] = None
    current_parts: List[_PartTuple] = []
    current_mtime: Optional[int] = None
    current_min_ptime: Optional[int] = None

    def flush() -> None:
        nonlocal current_mid, current_data, current_parts
        nonlocal current_mtime, current_min_ptime
        if current_mid is None:
            return
        ts: Optional[datetime] = None
        if current_min_ptime is not None:
            ts = _epoch_ms_to_datetime(current_min_ptime)
        elif current_mtime is not None:
            ts = _epoch_ms_to_datetime(current_mtime)
        msg = _build_message(current_data, current_parts, timestamp=ts)
        if msg is not None and loss.keep(current_mid, msg):
            if current_mid == boundary and v2_msgs is not None and boundary in v2_msgs:
                messages[-1] = msg
            else:
                messages.append(msg)
        current_mid = None
        current_data = None
        current_parts = []
        current_mtime = None
        current_min_ptime = None

    for row in rows:
        mid = row["mid"]
        if mid != current_mid:
            flush()
            current_mid = mid
            current_data = loss.message(row["mdata"])
            current_parts = []
            current_mtime = row["mtime"]
            current_min_ptime = None
        pdata_blob = row["pdata"] if "pdata" in row.keys() else None
        part = loss.part(pdata_blob, mid) if row["pid"] is not None else None
        ptime = row["ptime"] if "ptime" in row.keys() else None
        if isinstance(ptime, int) and (
            current_min_ptime is None or ptime < current_min_ptime
        ):
            current_min_ptime = ptime
        if part is not None:
            current_parts.append((part, ptime if isinstance(ptime, int) else None))
    flush()
    return messages


def read_messages(
    uuid: str,
    base_dir: Optional[str] = None,
    override: Optional[str] = None,
) -> List[Message]:
    """Return the full message list for an OpenCode session.

    Reuses :func:`read_session` for path resolution (which also validates
    the uuid).  Reads ``message`` rows joined to their ``part`` rows —
    real message text/tools live in the ``part`` table, while
    ``message.data`` only carries metadata (role/time/agent/model).
    Falls back to metadata-only when the ``part`` table is absent.

    Raises:
        FileNotFoundError: no DB contains a session with this id.
        ValueError: ``uuid`` is malformed.
    """
    session = read_session(uuid, base_dir, override)
    return read_resolved_messages(session)


def read_resolved_messages(session: Session) -> List[Message]:
    """Read an already resolved inventory entry without searching for its ID again."""
    return fold_orphan_thinking(
        _extract_messages_from_db(session)
    )


def read_token_usage(
    uuid: str,
    base_dir: Optional[str] = None,
    override: Optional[str] = None,
) -> Optional[dict]:
    """Return the session's recorded token usage, or ``None`` without signal.

    OpenCode stores a per-assistant-message ``tokens`` block in the
    ``message.data`` JSON: ``{"input", "output", "reasoning",
    "cache": {"read", "write"}}``.  Counts are summed across the session's
    messages.

    Normalized fields map 1:1 (``cache.read`` → ``cache_read``,
    ``cache.write`` → ``cache_write``); ``total`` is the sum of all five.
    Returns ``None`` when no message carries a ``tokens`` block (older
    schemas) or every counter is zero (placeholder blocks of incomplete
    messages) — absence is honest, a fabricated exact-zero is not.

    Raises:
        FileNotFoundError: no DB contains a session with this id.
        ValueError: ``uuid`` is malformed.
    """
    session = read_session(uuid, base_dir, override)
    totals = {
        "input": 0,
        "output": 0,
        "reasoning": 0,
        "cache_read": 0,
        "cache_write": 0,
    }
    found = False
    try:
        cm = _pooled_conn(session.path)
        with cm as conn:
            handled, v2_usage = _v2_read_token_usage(conn, session.uuid)
            recovered = bool(session.extra.get("recovered_messages"))
            if handled and not recovered:
                return v2_usage
            if not _has_table(conn, "message"):
                return v2_usage
            rows = []
            params: tuple[Optional[str], ...] = (session.uuid,)
            tail_filter = ""
            if recovered and _has_table(conn, "session_message"):
                boundary = _completed_boundary(conn, session.uuid)
                tail_filter = _LEGACY_TAIL
                params = (session.uuid, boundary, session.uuid)
                if boundary is not None:
                    # The aggregate cannot distinguish the replaced row's usage.
                    rows.extend(conn.execute(
                        "SELECT data FROM session_message WHERE session_id=? AND id<>?",
                        (session.uuid, boundary),
                    ))
                elif v2_usage:
                    totals.update({key: v2_usage[key] for key in totals})
                    found = True
            rows.extend(conn.execute(
                f"SELECT m.data FROM message m WHERE m.session_id=? {tail_filter}", params
            ))
    except _PoolOpenError:
        return None
    except sqlite3.Error:
        return None
    for row in rows:
        data = _json_or_none(row[0])
        if not isinstance(data, dict):
            continue
        # All-zero placeholders normalize to None and are skipped — that
        # matches the previous inline behavior (they contributed nothing
        # to the totals and a zero-only session still returns None).
        block = _normalize_tokens(data.get("tokens"))
        if block is None:
            continue
        for field in totals:
            totals[field] += block[field]
        found = True
    total = sum(totals.values())
    if not found or total <= 0:
        return None
    return {**totals, "total": total}


def search(
    query: str,
    base_dir: Optional[str] = None,
    override: Optional[str] = None,
) -> List[Session]:
    """Case-insensitive substring search across OpenCode session titles."""
    needle = (query or "").strip().lower()
    if not needle:
        return []
    return [
        session
        for session in list_sessions(base_dir, override)
        if needle in session.title.lower()
    ]


_SELECT_CHILDREN = (
    f"SELECT {_SESSION_COLUMNS}, directory FROM session "
    "WHERE parent_id = ? ORDER BY time_updated DESC"
)
_SELECT_CHILDREN_LEGACY = (
    f"SELECT {_SESSION_COLUMNS} FROM session "
    "WHERE parent_id = ? ORDER BY time_updated DESC"
)


def children_of(
    parent_uuid: str,
    base_dir: Optional[str] = None,
    override: Optional[str] = None,
) -> List[Session]:
    """Return direct child OpenCode sessions whose ``parent_id`` == ``parent_uuid``."""
    if not parent_uuid or not isinstance(parent_uuid, str):
        return []
    if any(c.isspace() for c in parent_uuid) or "/" in parent_uuid or "\\" in parent_uuid:
        return []
    sessions: List[Session] = []
    seen_ids: set[str] = set()
    for db_path, conn in _iter_dbs(base_dir, override):
        try:
            for s in annotate_history(conn, _v2_list_sessions(conn, db_path, parent_id=parent_uuid), scoped=True):
                if s.uuid not in seen_ids:
                    seen_ids.add(s.uuid)
                    sessions.append(s)
            sessions.extend(_v1_sessions_from_conn(
                conn, db_path, seen_ids,
                _SELECT_CHILDREN, _SELECT_CHILDREN_LEGACY, (parent_uuid,),
            ))
        except sqlite3.Error:
            continue
    sessions.sort(key=lambda s: s.date, reverse=True)
    return sessions


def session_exists(
    uuid: str,
    base_dir: Optional[str] = None,
    override: Optional[str] = None,
) -> bool:
    if not uuid or not isinstance(uuid, str):
        return False
    if any(c.isspace() for c in uuid) or "/" in uuid or "\\" in uuid:
        return False
    for db_path, conn in _iter_dbs(base_dir, override):
        try:
            if _v2_session_exists(conn, uuid):
                return True
            if not _has_table(conn, "session"):
                continue
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            row = _execute_session_select(
                cursor, _SELECT_SESSION, _SELECT_SESSION_LEGACY, (uuid,)
            ).fetchone()
        except sqlite3.Error:
            continue
        if row is not None:
            return True
    return False
