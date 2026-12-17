"""``ai-r network`` subcommand handler."""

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
    """Register the ``network`` subcommand on ``subparsers``."""
    net_p = subparsers.add_parser(
        "network",
        help="Audit network egress calls and risk heuristics.",
    )
    net_p.add_argument(
        "--kind",
        default=None,
        help="Request kind filter: fetch | search.",
    )
    net_p.add_argument(
        "--risk",
        choices=("include", "only", "exclude"),
        default="include",
        help="Risk filter: include (default), only, or exclude.",
    )
    net_p.add_argument(
        "--domain",
        default=None,
        help="Keep requests matching domain or subdomain.",
    )
    _add_event_scope_flags(net_p, default_limit=50)
    _add_redact_flag(net_p)
    net_p.set_defaults(func=_run_network)


def _run_network(args: argparse.Namespace) -> int:
    """Run ``network`` over :func:`ai_r.network.network`."""
    from ai_r.network import network as _network_core

    try:
        result = _network_core(
            agent=args.agent,
            session=args.session,
            since=args.since,
            until=args.until,
            kind=args.kind,
            risk=args.risk,
            domain=args.domain,
            limit=args.limit,
            noise=args.noise,
            project_dir=args.project_dir,
            redact=_want_redact(args),
        )
    except ValueError as exc:
        return _exit_with_error(str(exc), code=2)

    if args.json:
        return _dump_json(result)

    rows = result.get("requests") or []
    if result.get("unclassified_mcp_calls"):
        print(f"unclassified MCP calls: {result['unclassified_mcp_calls']}")
    if not rows:
        print("no network requests found")
        return 0
    for rec in rows:
        target = rec.get("url") or rec.get("query") or ""
        risks = ",".join(rec.get("risks") or ()) or "none"
        print(
            f"{rec.get('id')} | {rec.get('agent')} | {rec.get('kind')} | "
            f"risks={risks} | {target}"
        )
    return 0
