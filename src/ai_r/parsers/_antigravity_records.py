"""Ordering, classification, and call/result matching for Antigravity records."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, List, Optional, Tuple

from ._common import _parse_iso_timestamp

_FRAC_SECS_RE = re.compile(r"(\.\d{6})\d+")


_TOOL_RESULT_TYPES: frozenset[str] = frozenset({
    "GENERIC",
    "VIEW_FILE",
    "RUN_COMMAND",
    "GREP_SEARCH",
    "CODE_ACTION",
    "LIST_DIRECTORY",
    "SEARCH_WEB",
    "INVOKE_SUBAGENT",
})

_ERROR_RECORD_TYPES: frozenset[str] = frozenset({
    "ERROR",
    "ERROR_MESSAGE",
})


def _parse_ag_timestamp(raw: Any) -> Optional[datetime]:
    """Parse ISO-8601 / space-separated timestamps, trimming nanosecond tails."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = _FRAC_SECS_RE.sub(r"\1", raw.strip())
    return _parse_iso_timestamp(cleaned)


def _record_timestamp_str(record: dict) -> Optional[str]:
    """Return the raw ISO timestamp string (``created_at`` preferred)."""
    ts = record.get("created_at")
    if isinstance(ts, str) and ts:
        return ts
    ts = record.get("timestamp")
    if isinstance(ts, str) and ts:
        return ts
    return None


def _parse_record_timestamp(record: dict) -> Optional[datetime]:
    raw = _record_timestamp_str(record)
    return _parse_ag_timestamp(raw) if raw else None


def _step_index_of(record: dict) -> Optional[int]:
    val = record.get("step_index")
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    return None


def _step_id(record: dict, fallback: int) -> int:
    index = _step_index_of(record)
    return fallback if index is None else index


def _sort_records_by_step_index(records: List[dict]) -> List[dict]:
    """Sort within each run. A resumed transcript can start again at user step zero."""
    ordered: List[dict] = []
    start = 0
    first_user: Optional[dict] = None
    seen_zero = False
    for i, record in enumerate(records):
        index = _step_index_of(record)
        if index is None or record.get("type") != "USER_INPUT":
            continue
        if index == 0:
            if first_user is not None:
                earlier = _parse_record_timestamp(first_user)
                current = _parse_record_timestamp(record)
                if seen_zero or earlier is None or current is None or current > earlier:
                    ordered.extend(sorted(records[start:i], key=_step_order))
                    start = i
            seen_zero = True
            first_user = record
        elif first_user is None:
            first_user = record
    ordered.extend(sorted(records[start:], key=_step_order))
    return ordered


def _step_order(record: dict) -> tuple[bool, int]:
    index = _step_index_of(record)
    return index is None, index or 0


def _invalid_tool_calls(calls: Any) -> bool:
    if calls is None:
        return False
    return not isinstance(calls, list) or any(
        not isinstance(call, dict) or not isinstance(call.get("name"), str) or not call["name"]
        for call in calls
    )


def _is_system_error_record(record: dict) -> bool:
    """Return True if ``record`` is a ``SYSTEM`` / ``ERROR*`` record."""
    source = record.get("source", "")
    rtype = record.get("type", "")
    return (isinstance(source, str) and source.startswith("SYSTEM")) or (
        isinstance(rtype, str)
        and (rtype in _ERROR_RECORD_TYPES or rtype == "SYSTEM_MESSAGE" or rtype.startswith("ERROR"))
    )


def _is_tool_result(record: dict) -> bool:
    kind = record.get("type")
    return record.get("source") == "MODEL" and isinstance(kind, str) and kind in _TOOL_RESULT_TYPES


def _matching_result_calls(
    records: List[dict], planner_index: int, calls: Tuple[dict, ...],
) -> tuple[dict[int, dict], bool]:
    """Reserve explicit IDs in this response before matching positional results."""
    by_id = {tc["tool_use_id"]: tc for tc in calls if isinstance(tc.get("tool_use_id"), str)}
    expected = set(by_id)
    ambiguous = len(by_id) != len(calls)
    anonymous = []
    matched = {}
    for index in range(planner_index + 1, len(records)):
        record = records[index]
        if _is_tool_result(record):
            link = record.get("tool_use_id")
            if isinstance(link, str) and link:
                call = by_id.pop(link, None)
                if call is not None:
                    matched[index] = call
                elif link in expected:
                    ambiguous = True
            elif link is None or link == "":
                anonymous.append(index)
        elif not _is_system_error_record(record) and any(
            isinstance(value, str) and value.startswith(("USER", "MODEL"))
            for value in (record.get("source"), record.get("type"))
        ):
            break
    matched.update(zip(anonymous, by_id.values()))
    pending = ambiguous or len(matched) != len(calls) or any(
        records[index].get("status") == "RUNNING" for index in matched
    )
    return matched, pending
