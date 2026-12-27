"""Fold edit records into the per-session facts used by statistics."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from threading import Lock
from typing import Any

from ai_r._edit_scan import edit_query_bounds
from ai_r.find_file_edits import find_file_edits
from ai_r.parsers import AgentName, Session, cached_list_sessions, claude
from ai_r.parsers._common import inventory_version, iter_jsonl_records
from ai_r.parsers._history import read_checked

# One recent filter on a verified Claude inventory. The query path stores
# compact ordinal intent IDs. Transcripts, tool inputs and raw intents need
# only live for the scan that produces these counts.
_Facts = dict[tuple[str, str], tuple[int, set[str]]]
_Filters = tuple[str | None, str | None, str | None, str]
_last: tuple[tuple, _Filters, _Facts] | None = None
_lock = Lock()
_MAX_SIGNATURE_ENTRIES = 32_768
_MAX_EDIT_RECORDS = 32_768
_MAX_FILTER_CHARS = 4_096


def _fold(records: list[dict[str, Any]]) -> _Facts:
    facts: _Facts = {}
    intent_ids: dict[str, str] = {}
    for record in records:
        sid = record.get("session_uuid")
        if not sid:
            continue
        key = (record["agent"], sid)
        count, intents = facts[key] if key in facts else (0, set())
        text = record.get("intent")
        if isinstance(text, str) and (intent := text.strip()):
            if intent not in intent_ids:
                intent_ids[intent] = str(len(intent_ids))
            intents.add(intent_ids[intent])
        facts[key] = count + 1, intents
    return facts


def live_project_dirs(sessions: Iterator[Session]) -> Iterator[Session]:
    """Refresh only ambiguous CLI labels, stopping at the first recorded cwd."""
    decoded: dict[str, str | None] = {}
    for session in sessions:
        slug = session.extra.get("project_slug")
        if isinstance(slug, str) and slug.startswith("-") and session.path.endswith(".jsonl"):
            if slug not in decoded:
                decoded[slug] = claude._project_dir_from_slug(slug)
            project_dir = decoded[slug]
            if project_dir != session.project_dir:
                if session.project_dir:
                    for record in iter_jsonl_records(Path(session.path)):
                        cwd = record.get("cwd")
                        if isinstance(cwd, str) and cwd.strip():
                            project_dir = cwd.strip()
                            break
                session = replace(session, project_dir=project_dir or session.extra.get("cwd"))
        yield session


def _scan(filters: _Filters, scanned: dict[str, Any] | None = None) -> tuple[_Facts, bool, int]:
    agent, since, until, path = filters
    # Counts need every edit and distinct original intent before output caps
    # and redaction can drop records or merge their texts.
    edits, interrupted = read_checked(
        find_file_edits, path=path, agent=agent, since=since, until=until,
        limit=0, redact=False, size_caps=False, _scanned_sessions=scanned,
    )
    return _fold(edits["records"]), interrupted, len(edits["records"])


def edit_counts(
    filters: _Filters, *, reuse_claude: bool,
) -> tuple[_Facts, list[Session] | None]:
    """Retry one racing scan. Publish only a complete, stable generation."""
    global _last
    if not reuse_claude:
        return _scan(filters)[0], None

    _, since, until, path = filters
    edit_query_bounds(path, since, until)
    inventory = cached_list_sessions(AgentName.CLAUDE, claude)
    for attempt in range(2):
        version = inventory_version(AgentName.CLAUDE.value, inventory)
        if version is not None:
            with _lock:
                if _last is not None and _last[0] is version and _last[1] == filters:
                    return _last[2], inventory

        scanned: dict[str, Any] = {}
        facts, interrupted, records = _scan(filters, scanned)
        observed = scanned["claude"]
        if version is None or interrupted:
            return facts, observed
        current = cached_list_sessions(AgentName.CLAUDE, claude)
        if inventory is observed is current:
            if (
                len(version) <= _MAX_SIGNATURE_ENTRIES and records <= _MAX_EDIT_RECORDS
                and sum(len(value or "") for value in filters) <= _MAX_FILTER_CHARS
                and all(s.completeness.get("status") not in ("partial", "unavailable") for s in inventory)
            ):
                with _lock:
                    _last = version, filters, facts
            break
        if attempt == 0:
            inventory = current
    return facts, observed
