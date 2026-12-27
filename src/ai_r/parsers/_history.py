"""Per-session source diagnostics shared by the JSONL and SQLite adapters."""
from __future__ import annotations

import dataclasses
import logging
import sqlite3
from contextvars import ContextVar
from typing import Callable

from ._opencode_db import _json_or_none
from .models import Message, Session


_read_interrupted: ContextVar[bool] = ContextVar("read_interrupted", default=False)


def read_checked(reader: Callable[[str], list[Message]], uuid: str) -> tuple[list[Message], bool]:
    """Keep the fail-soft message API and isolate interruptions per request."""
    token = _read_interrupted.set(False)
    try:
        result = reader(uuid)
        return result, _read_interrupted.get()
    finally:
        _read_interrupted.reset(token)


def mark_interrupted() -> None:
    _read_interrupted.set(True)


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
        for item in sessions:
            item.completeness.update(status="unknown", issues={"inspection_failed": 1})
        return sessions
    for item in sessions:
        errors = issues.get(item.uuid, {})
        count = parts.get(item.uuid, 0)
        compacted = compactions.get(item.uuid, 0)
        if item.extra.get("history_warning") == "schemas_diverge":
            errors["schemas_diverge"] = 1
        if errors:
            status = "partial"
        elif prefix + "message" not in tables or (item.message_count and not count and item.uuid not in inline):
            status = "metadata_only"
        elif compacted and count == compacted and item.uuid not in inline:
            status = "compaction_only"
        else:
            status = "complete" if item.message_count else "empty"
        item.completeness.update(status=status, issues=errors, compactions=compacted)
    return sessions
