"""``ai-r quotes`` subcommand handler."""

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
    """Register the ``quotes`` subcommand on ``subparsers``."""
    qt_p = subparsers.add_parser(
        "quotes",
        help="Find user-quote -> user-comment pairs across sessions.",
    )
    qt_p.add_argument(
        "--source-kind",
        dest="source_kind",
        default=None,
        help="Filter by quote source kind (e.g. assistant, structured).",
    )
    _add_event_scope_flags(qt_p, default_limit=50)
    _add_redact_flag(qt_p)
    qt_p.set_defaults(func=_run_quotes)


def _run_quotes(args: argparse.Namespace) -> int:
    """Run ``quotes`` over :func:`ai_r.quotes.quotes`."""
    from ai_r.quotes import quotes as _quotes_core

    try:
        result = _quotes_core(
            agent=args.agent,
            session=args.session,
            since=args.since,
            until=args.until,
            source_kind=args.source_kind,
            limit=args.limit,
            noise=args.noise,
            project_dir=args.project_dir,
            redact=_want_redact(args),
        )
    except ValueError as exc:
        return _exit_with_error(str(exc), code=2)

    if args.json:
        return _dump_json(result)

    rows = result.get("quotes") or []
    if not rows:
        print("no quotes found")
        return 0
    for rec in rows:
        request = f" | request={rec['request']!r}" if "request" in rec else ""
        print(
            f"{rec.get('id')} | {rec.get('agent')} | {rec.get('source_kind')} | "
            f"{rec.get('quote')!r} -> {rec.get('comment')!r}{request}"
        )
    return 0
