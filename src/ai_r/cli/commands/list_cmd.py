"""``ai-r list`` subcommand handler."""

from __future__ import annotations

import argparse
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, List, Optional

from ai_r.cli.shared import (
    _add_filter_group,
    _add_redact_flag,
    _AGENT_CHOICES,
    _exit_with_error,
    _format_table,
    _passes_date_filters,
    _redact_obj,
    _session_to_dict,
    _validate_date_args,
)
from ai_r.parsers import PARSERS as _PARSERS, target_agents as _target_agents
from ai_r.parsers._common import (
    _cached_agent_sessions,
    _parse_iso_timestamp,
    project_dir_matches,
)
from ai_r.parsers._noise import noise_allows

_EPOCH_MIN = datetime.min.replace(tzinfo=timezone.utc)


def _date_sort_key(summary: dict[str, Any]) -> datetime:
    """Return a UTC-aware datetime sort key, falling back cleanly on bad/empty dates."""
    raw = summary.get("date")
    if isinstance(raw, datetime):
        return (
            raw.replace(tzinfo=timezone.utc)
            if raw.tzinfo is None
            else raw.astimezone(timezone.utc)
        )
    if isinstance(raw, str) and raw.strip():
        parsed = _parse_iso_timestamp(raw.strip())
        if parsed is not None:
            return parsed.astimezone(timezone.utc)
    return _EPOCH_MIN


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``list`` subcommand on ``subparsers``."""
    list_p = subparsers.add_parser("list", help="List discoverable sessions")
    list_p.add_argument(
        "--agent",
        choices=_AGENT_CHOICES,
        help="Restrict to a single agent (default: all).",
    )
    list_p.add_argument(
        "--project",
        default=None,
        metavar="PATH|SUBSTR",
        help=(
            "Filter by project directory before sorting/--limit: paths with "
            "'/' or '~' use exact-or-descendant matching; other values match "
            "as a case-insensitive substring."
        ),
    )
    list_p.add_argument(
        "--kind",
        choices=("agent", "subagent"),
        default=None,
        help="Restrict to top-level ('agent') or spawned ('subagent') sessions.",
    )
    list_p.add_argument(
        "--noise",
        choices=("include", "exclude", "only"),
        default="include",
        help="Subagent noise filter: include (default), exclude, or only.",
    )
    list_p.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON instead of a human-readable table.",
    )
    _add_filter_group(list_p)
    _add_redact_flag(list_p)
    list_p.set_defaults(func=_run_list)


def _passes_project_filter(session: Any, project_filter: Optional[str]) -> bool:
    """Return True when ``session.project_dir`` matches ``project_filter``."""
    if project_filter is None:
        return True
    cand = getattr(session, "project_dir", None)
    if not cand:
        return False
    if "/" in project_filter or project_filter.startswith("~"):
        wanted = (
            os.path.expanduser(project_filter)
            if project_filter.startswith("~")
            else project_filter
        )
        return project_dir_matches(cand, wanted)
    return project_filter.lower() in cand.lower()


def _run_list(args: argparse.Namespace) -> int:
    try:
        targets = _target_agents(args.agent)
        _validate_date_args(args)
    except ValueError as exc:
        return _exit_with_error(str(exc))

    project_raw = getattr(args, "project", None)
    project_filter: Optional[str] = None
    if project_raw is not None:
        project_filter = project_raw.strip()
        if not project_filter:
            return _exit_with_error("--project must be a non-empty string")

    kind = getattr(args, "kind", None)
    noise = getattr(args, "noise", "include")

    if len(targets) > 1:
        with ThreadPoolExecutor(max_workers=len(targets)) as pool:
            futures = [
                pool.submit(
                    _cached_agent_sessions,
                    agent_name.value,
                    _PARSERS[agent_name],
                )
                for agent_name in targets
            ]
            per_agent = [fut.result() for fut in futures]
    else:
        per_agent = [
            _cached_agent_sessions(agent_name.value, _PARSERS[agent_name])
            for agent_name in targets
        ]

    summaries: List[dict[str, Any]] = []
    for agent_sessions in per_agent:
        for session in agent_sessions:
            if kind is not None and session.kind != kind:
                continue
            if not noise_allows(session, noise):
                continue
            if not _passes_project_filter(session, project_filter):
                continue
            if _passes_date_filters(session, args):
                summaries.append(_session_to_dict(session))

    summaries.sort(key=_date_sort_key, reverse=True)

    limit = getattr(args, "limit", None)
    if limit:
        summaries = summaries[:limit]

    # Emission-time redaction (F2.1): titles are session-derived text and may
    # carry pasted secrets — mask before display (mirrors MCP read_session /
    # search_sessions, which redact the emitted title by default).
    summaries = _redact_obj(summaries, args)

    if args.json:
        json.dump(summaries, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return 0

    if not summaries:
        print("(no sessions found)", file=sys.stderr)
        return 0
    print(_format_table(summaries))
    return 0
