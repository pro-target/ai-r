"""Deterministic inventory of one or more sessions."""
from __future__ import annotations

import argparse

from ai_r.cli.shared import _AGENT_CHOICES, _add_redact_flag, _dump_json, _exit_with_error, _want_redact


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("dossier", help="Build a JSON audit inventory for session IDs.")
    parser.add_argument("session", nargs="+", metavar="SESSION")
    parser.add_argument("--agent", choices=_AGENT_CHOICES)
    parser.add_argument("--chain-hops", type=int, default=2, help="Mention depth, 0 disables expansion.")
    parser.add_argument("--budget-tokens", type=int, default=30000, help="Estimated token budget.")
    parser.add_argument("--json", action="store_true", help="Emit JSON (default).")
    _add_redact_flag(parser)
    parser.set_defaults(func=_run_dossier)


def _run_dossier(args: argparse.Namespace) -> int:
    from ai_r.dossier import dossier

    try:
        data = dossier(args.session, agent=args.agent, chain_hops=args.chain_hops,
                       budget_tokens=args.budget_tokens, redact=_want_redact(args))
    except FileNotFoundError as exc:
        return _exit_with_error(str(exc), code=3)
    except ValueError as exc:
        return _exit_with_error(str(exc), code=2)
    return _dump_json(data)
