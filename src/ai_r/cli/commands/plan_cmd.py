"""``ai-r plan`` subcommand handler."""

from __future__ import annotations

import argparse
from typing import Any

from ai_r.cli.shared import (
    _AGENT_CHOICES,
    _add_redact_flag,
    _dump_json,
    _exit_with_error,
    _want_redact,
)


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``plan`` subcommand on ``subparsers``."""
    p_p = subparsers.add_parser(
        "plan",
        help="Show normalized plan atoms and plan feedback pairs.",
    )
    p_p.add_argument(
        "session",
        nargs="?",
        default=None,
        help="Optional session uuid to inspect.",
    )
    p_p.add_argument(
        "--session",
        dest="session_opt",
        default=None,
        metavar="UUID",
        help="Optional session uuid (flag form).",
    )
    p_p.add_argument(
        "--kind",
        choices=("draft", "final", "completed_major"),
        default=None,
        help="Filter plan atoms by revision kind.",
    )
    p_p.add_argument(
        "--group",
        default="task",
        help="Grouping strategy (default: task).",
    )
    p_p.add_argument(
        "--agent",
        choices=_AGENT_CHOICES,
        default=None,
        help="Restrict to a single agent (default: all).",
    )
    p_p.add_argument(
        "--bodies",
        choices=("final", "none"),
        default="final",
        help="Inline final plan bodies ('final', default) or omit ('none').",
    )
    p_p.add_argument(
        "--feedback",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Include plan quote -> user comment feedback pairs (default: on).",
    )
    p_p.add_argument(
        "--rounds",
        default="all",
        help="Feedback rounds to include: 'all' (default) or 'last'.",
    )
    p_p.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON instead of a human-readable summary.",
    )
    _add_redact_flag(p_p)
    p_p.set_defaults(func=_run_plan)


def _run_plan(args: argparse.Namespace) -> int:
    """Run ``plan`` over :func:`ai_r.events.plan.plan` and ``plan_feedback``."""
    from ai_r.events.plan import plan as _plan_core, plan_feedback as _plan_feedback_core
    from ai_r.redact import merge_redaction_counts, redact_value

    session_id = args.session or args.session_opt
    try:
        if args.rounds not in ("all", "last"):
            raise ValueError(f"rounds must be 'all' or 'last', got {args.rounds!r}")
        plans = _plan_core(
            session=session_id,
            kind=args.kind,
            group=args.group,
            agent=args.agent,
            bodies=args.bodies,
        )
        pairs = (
            _plan_feedback_core(session=session_id, agent=args.agent, rounds=args.rounds)
            if args.feedback
            else None
        )
    except ValueError as exc:
        return _exit_with_error(str(exc), code=2)

    result: dict[str, Any] = {"plans": plans, "count": len(plans)}
    if pairs is not None:
        result["feedback"] = pairs
        result["feedback_count"] = len(pairs)

    if _want_redact(args):
        redactions: dict[str, int] = {}
        redacted_plans, counts = redact_value(plans)
        if counts:
            result["plans"] = redacted_plans
            merge_redaction_counts(redactions, counts)
        if pairs is not None:
            redacted_pairs, fb_counts = redact_value(pairs)
            if fb_counts:
                result["feedback"] = redacted_pairs
                merge_redaction_counts(redactions, fb_counts)
        if redactions:
            result["redactions"] = redactions

    if args.json:
        return _dump_json(result)

    if not result["plans"] and not result.get("feedback"):
        print("no plans found")
        return 0
    for atom in result["plans"]:
        print(
            f"[{atom.get('kind')} v{atom.get('version')}] "
            f"{atom.get('title')} ({atom.get('id')})"
        )
    for pair in result.get("feedback") or ():
        print(
            f"feedback r{pair.get('round')} [{pair.get('verdict')}]: "
            f"{pair.get('comment') or ''}"
        )
    return 0
