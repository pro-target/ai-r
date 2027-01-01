"""``ai-r get-body`` subcommand handler."""

from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any

from ai_r.cli.shared import (
    _AGENT_CHOICES,
    _UUID_PATTERN,
    _add_redact_flag,
    _exit_with_error,
)


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``get-body`` subcommand on ``subparsers``."""
    from ai_r.events.plan import _BODY_CHARS_CAP

    gb_p = subparsers.add_parser(
        "get-body",
        help=(
            "Print the on-demand body for an event/plan id "
            "(<uuid>:N event, <uuid>:tn<sha256> notification or <uuid>:pfN plan feedback)."
        ),
    )
    gb_p.add_argument(
        "id",
        nargs="+",
        help=(
            "Event id ``<session-uuid>:<N>`` (e.g. the 8-hex head + index) "
            "or notification ``<session-uuid>:tn<sha256>`` or plan-feedback ref ``<session-uuid>:pf<N>`` — the same ids "
            "``query``/``find_file_edits``/``plan`` emit. Multiple IDs "
            "return results in input order, as a JSON array with --json."
        ),
    )
    gb_p.add_argument(
        "--agent",
        choices=_AGENT_CHOICES,
        default=None,
        help="Which agent owns the session (default: route automatically).",
    )
    gb_p.add_argument(
        "--shallow",
        action="store_true",
        help=(
            "Plans only: return just the final plan of the id's task, "
            "dropping superseded draft bodies."
        ),
    )
    gb_p.add_argument(
        "--max-chars",
        dest="max_chars",
        type=int,
        default=_BODY_CHARS_CAP,
        metavar="N",
        help=(
            f"Cap the returned body/text, in characters (default "
            f"{_BODY_CHARS_CAP}; 0 = unlimited). A cut field is sliced "
            "with a \u2026[truncated] marker and body_truncated: true."
        ),
    )
    gb_p.add_argument(
        "--json",
        action="store_true",
        help="Emit the full body dict as JSON instead of the body text.",
    )
    gb_p.add_argument("--tool-result", action="store_true",
                      help="Read the uniquely linked result of a tool call instead of its input.")
    _add_redact_flag(gb_p)
    gb_p.set_defaults(func=_run_get_body)


def _validate_event_id(value: str) -> str:
    """Validate ordinary events, queued notifications and plan feedback refs."""
    if not value or ":" not in value:
        raise ValueError(
            f"invalid event id {value!r}: expected <session-uuid>:N "
            "or <session-uuid>:tn<sha256> or <session-uuid>:pfN"
        )
    session_part, _, tail = value.rpartition(":")
    if not _UUID_PATTERN.match(session_part):
        raise ValueError(
            f"invalid event id {value!r}: session part {session_part!r} "
            "must be 1-128 chars of [A-Za-z0-9_.-]"
        )
    if re.fullmatch(r"tn[0-9a-f]{64}(?:-[1-9][0-9]*)?", tail):
        return value
    if tail.startswith("pf"):
        tail = tail[2:]
    if not tail.isdigit():
        raise ValueError(
            f"invalid event id {value!r}: index part must be N, tn<sha256> or pfN"
        )
    return value


def _render(body: dict[str, Any]) -> str:
    """Human-readable render: the primary body field, raw."""
    for field in ("text", "body"):
        val = body.get(field)
        if isinstance(val, str) and val:
            return val
        if isinstance(val, (dict, list)):
            return json.dumps(val, ensure_ascii=False, indent=2)
    steps = body.get("steps")
    if isinstance(steps, list) and steps:
        return "\n".join(
            f"{i}. {s.get('step', s) if isinstance(s, dict) else s}"
            for i, s in enumerate(steps, start=1)
        )
    return "(no body)"


def _run_get_body(args: argparse.Namespace) -> int:
    """Run the ``get-body`` subcommand.

    Delegates to :func:`ai_r.events.get_body` (the same resolver the MCP
    ``get_body`` tool uses) and prints the body — the CLI bridge auditor
    subagents call through Bash when no MCP client is available.
    """
    from ai_r.events import get_body as _core

    try:
        ids = [_validate_event_id(value) for value in args.id]
    except ValueError as exc:
        return _exit_with_error(str(exc), code=2)

    bodies = [
        _core(event_id, shallow=args.shallow, max_chars=args.max_chars,
              redact=args.redact, agent=args.agent, tool_result=args.tool_result)
        for event_id in ids
    ]
    if len(bodies) == 1 and bodies[0].get("error"):
        body = bodies[0]
        return _exit_with_error(
            f"{body.get('error')}: {body.get('message', ids[0])}",
            code=3,
        )
    if args.json:
        json.dump(bodies[0] if len(bodies) == 1 else bodies, sys.stdout,
                  ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        for event_id, body in zip(ids, bodies):
            if len(bodies) > 1:
                print(f"[{event_id}]")
            print(body["error"] if body.get("error") else _render(body))
    return 3 if any(body.get("error") for body in bodies) else 0
