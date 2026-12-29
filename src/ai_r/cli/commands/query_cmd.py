"""``ai-r query`` subcommand handler."""

from __future__ import annotations

import argparse
import sys
from typing import Any

from ai_r.cli.shared import (
    _add_event_scope_flags,
    _add_redact_flag,
    _dump_json,
    _exit_with_error,
    _want_redact,
)


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``query`` subcommand on ``subparsers``."""
    q_p = subparsers.add_parser(
        "query",
        help="Filter and search the normalized cross-agent event stream.",
    )
    q_p.add_argument(
        "--type",
        dest="event_type",
        default=None,
        help="Event type: user_turn | assistant_turn | tool_call | tool_call(<sub>) | plan_event.",
    )
    q_p.add_argument("--file", default=None, help="Substring match on referenced file path.")
    q_p.add_argument("--tool", default=None, help="Substring match on tool name or resolved wrapper name.")
    q_p.add_argument(
        "--tool-kind",
        dest="tool_kind",
        default=None,
        help="Wrapper-aware tool kind: edit|write|read|bash|task|skill|mcp|web|other.",
    )
    q_p.add_argument("--model", default=None, help="Exact (case-insensitive) model id match.")
    q_p.add_argument("--origin", help="User-turn provenance: human, harness or ambiguous.")
    q_p.add_argument("--user-ref", dest="user_ref", default=None, help="Filter user_turn by attached user_ref.")
    q_p.add_argument(
        "--has-thinking",
        dest="has_thinking",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Filter by presence of model reasoning (has_thinking).",
    )
    q_p.add_argument("--text", default=None, help="Case-insensitive substring over event text / tool body.")
    q_p.add_argument(
        "--sort",
        choices=("date", "relevance", "semantic"),
        default="date",
        help="Ordering: date (default), relevance (BM25), or semantic.",
    )
    q_p.add_argument("--relative-to", dest="relative_to", default=None, metavar="EVENT_ID", help="Walk turns relative to EVENT_ID.")
    q_p.add_argument("--direction", choices=("prev", "next"), default="prev", help="Walk direction for --relative-to.")
    q_p.add_argument("-n", default="1", help="Steps to collect for --relative-to (int or 'all', default: 1).")
    q_p.add_argument("--step-type", dest="step_type", default="user_turn", help="Event type to collect in --relative-to walk.")
    q_p.add_argument("--with-intent", dest="with_intent", action="store_true", help="Attach previous user intent to each event.")
    q_p.add_argument("--parent", default=None, metavar="UUID", help="Restrict to descendant subagent subtree of UUID.")
    q_p.add_argument("--group", default=None, help="Restrict plan_event rows to task_id group.")
    _add_event_scope_flags(q_p, default_limit=0)
    _add_redact_flag(q_p)
    q_p.set_defaults(func=_run_query)


def _parse_n(raw: Any) -> Any:
    if isinstance(raw, str) and raw.strip().lower() == "all":
        return "all"
    try:
        return int(raw)
    except (TypeError, ValueError):
        return raw


def _run_query(args: argparse.Namespace) -> int:
    """Run the ``query`` subcommand over :func:`ai_r.events.query.query`."""
    from ai_r.events._projection import query_response
    from ai_r.events.query import query as _query_core
    from ai_r.parsers._history import read_checked

    redactions: dict[str, int] = {}
    semantic_info: dict[str, Any] = {}
    try:
        events, interrupted = read_checked(
            _query_core,
            type=args.event_type,
            agent=args.agent,
            session=args.session,
            since=args.since,
            until=args.until,
            file=args.file,
            tool=args.tool,
            tool_kind=args.tool_kind,
            model=args.model,
            user_ref=args.user_ref,
            origin=args.origin,
            has_thinking=args.has_thinking,
            text=args.text,
            sort=args.sort,
            relative_to=args.relative_to,
            direction=args.direction,
            n=_parse_n(args.n),
            step_type=args.step_type,
            limit=args.limit,
            with_intent=args.with_intent,
            noise=args.noise,
            project_dir=args.project_dir,
            parent=args.parent,
            group=args.group,
            redact=_want_redact(args),
            redactions_out=redactions,
            semantic_out=semantic_info,
        )
    except ValueError as exc:
        return _exit_with_error(str(exc), code=2)

    if args.json:
        payload = query_response(events, interrupted, preview=False)
        if redactions:
            payload["redactions"] = redactions
        if semantic_info:
            payload["semantic"] = semantic_info
        return _dump_json(payload)

    if interrupted:
        print("ai-r: query interrupted; results may be incomplete", file=sys.stderr)
    if not events:
        print("no events found")
        return 0
    for ev in events:
        text = (ev.get("text") or "").replace("\n", " ")
        if len(text) > 120:
            text = text[:117] + "..."
        print(f"{ev.get('id')} | {ev.get('agent')} | {ev.get('type')} | {ev.get('ts')} | {text}")
    return 0
