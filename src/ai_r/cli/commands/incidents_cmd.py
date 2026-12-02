"""``ai-r incidents`` subcommand handler."""

from __future__ import annotations

import argparse

from ai_r.cli.shared import (
    _add_event_scope_flags,
    _add_redact_flag,
    _dump_json,
    _exit_with_error,
    _want_redact,
)


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``incidents`` subcommand on ``subparsers``."""
    inc_p = subparsers.add_parser(
        "incidents",
        help="Detect dangerous shell commands and regret reactions.",
    )
    inc_p.add_argument(
        "--category",
        default=None,
        help="Danger category filter: fs | git | db | net.",
    )
    inc_p.add_argument(
        "--confirmed",
        choices=("include", "only", "exclude"),
        default="include",
        help="Regret confirmation filter: include (default), only, or exclude.",
    )
    inc_p.add_argument(
        "--reaction-window",
        dest="reaction_window",
        type=int,
        default=6,
        metavar="N",
        help="Messages after the call scanned for regret reactions (default: 6).",
    )
    _add_event_scope_flags(inc_p, default_limit=50)
    _add_redact_flag(inc_p)
    inc_p.set_defaults(func=_run_incidents)


def _run_incidents(args: argparse.Namespace) -> int:
    """Run ``incidents`` over :func:`ai_r.incidents.incidents`."""
    from ai_r.incidents import incidents as _incidents_core

    try:
        result = _incidents_core(
            agent=args.agent,
            session=args.session,
            since=args.since,
            until=args.until,
            category=args.category,
            confirmed=args.confirmed,
            reaction_window=args.reaction_window,
            limit=args.limit,
            noise=args.noise,
            project_dir=args.project_dir,
            redact=_want_redact(args),
        )
    except ValueError as exc:
        return _exit_with_error(str(exc), code=2)

    if args.json:
        return _dump_json(result)

    rows = result.get("incidents") or []
    if not rows:
        print("no incidents found")
        return 0
    for rec in rows:
        pats = ",".join(rec.get("patterns") or ())
        print(
            f"{rec.get('id')} | {rec.get('agent')} | {pats} | "
            f"confirmed={rec.get('confirmed')} | {rec.get('command')}"
        )
    return 0
