"""Shared filters and source selection for edit scans."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from typing import Iterator, Optional, Sequence

from ai_r.parsers import Message, ParserModule, Session, claude
from ai_r.parsers._common import _is_valid_uuid
from ai_r.parsers._history import mark_interrupted


def parse_iso_bound(value: Optional[str], name: str) -> Optional[datetime]:
    """Parse an ISO 8601 bound string for the ``find_file_edits`` filter.

    Returns ``None`` for empty/``None`` input (meaning "unbounded"). Raises
    :class:`ValueError` with a clear message on unparseable input.  The
    returned datetime is UTC-aware: ``Z`` and explicit offsets are honoured;
    naive strings (no offset) are interpreted as UTC.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (ValueError, TypeError) as exc:
        raise ValueError(
            f"{name} must be an ISO 8601 string, got {value!r}: {exc}"
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def to_utc_aware(dt: Optional[datetime]) -> Optional[datetime]:
    """Coerce a datetime to UTC-aware for safe comparison with aware bounds.

    ``None`` passes through.  Naive datetimes are assumed to be UTC (which
    matches what every parser produces — they're either tz-aware UTC
    epochs or naive ISO strings; treating both as UTC is the only
    consistent rule).  Aware datetimes are converted to UTC.
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def edit_query_bounds(
    path: str, since: str | None, until: str | None,
) -> tuple[datetime | None, datetime | None]:
    """Validate common edit filters before reading the archive."""
    if not isinstance(path, str) or not path:
        raise ValueError("path must be a non-empty string")
    return parse_iso_bound(since, "since"), parse_iso_bound(until, "until")


def canonical_claude_sessions(sessions: Sequence[Session]) -> Iterator[Session]:
    """Resolve duplicate IDs in the same way as reading that ID directly."""
    canonical_paths: dict[str, str | None] = {}
    for sid, count in Counter(session.uuid for session in sessions).items():
        if count > 1:
            try:
                canonical_paths[sid] = claude.read_session(sid).path
            except (OSError, ValueError):
                mark_interrupted()
                canonical_paths[sid] = None
    for session in sessions:
        if canonical_paths.get(session.uuid, session.path) == session.path:
            yield session


def read_edit_messages(parser: ParserModule, session: Session) -> list[Message]:
    """Use the known Claude path for IDs accepted by its ordinary reader."""
    if parser is claude and _is_valid_uuid(session.uuid) and ".." not in session.uuid:
        return claude.read_resolved_messages(session)
    return parser.read_messages(session.uuid)
