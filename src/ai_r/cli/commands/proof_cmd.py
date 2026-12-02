"""``ai-r proof mint`` and ``ai-r proof verify`` subcommand handlers."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from ai_r.cli.shared import (
    _AGENT_CHOICES,
    _add_redact_flag,
    _exit_with_error,
)


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``proof`` subcommand group (``mint`` and ``verify``)."""
    proof_p = subparsers.add_parser(
        "proof",
        help="Mint and verify cryptographic proof links (proof:<sid>:<sha16>).",
    )
    proof_sub = proof_p.add_subparsers(dest="proof_action", required=True)

    mint_p = proof_sub.add_parser(
        "mint",
        help="Mint a proof token for a user turn (<uuid>:<N>).",
    )
    mint_p.add_argument(
        "ref",
        nargs="?",
        default="",
        help=(
            "Canonical event id <session-uuid>:<N> (or <session-uuid> when "
            "--last-user is used)."
        ),
    )
    mint_p.add_argument(
        "--last-user",
        action="store_true",
        help="Hook-only: mint for the last user_turn in the session.",
    )
    mint_p.add_argument(
        "--agent",
        choices=_AGENT_CHOICES,
        default=None,
        help="Which agent owns the session (default: route automatically).",
    )
    mint_p.add_argument(
        "--json",
        action="store_true",
        help="Emit the minted proof payload as JSON.",
    )
    _add_redact_flag(mint_p)
    mint_p.set_defaults(func=_run_proof_mint)

    verify_p = proof_sub.add_parser(
        "verify",
        help="Verify a proof:<sid>:<sha16> token against transcript and HMAC anchor.",
    )
    verify_p.add_argument(
        "token",
        help="Proof token in the form proof:<sid>:<16-hex>.",
    )
    verify_p.add_argument(
        "--claim",
        default=None,
        help="Optional quote/claim to compare against the raw message text.",
    )
    verify_p.add_argument(
        "--agent",
        choices=_AGENT_CHOICES,
        default=None,
        help="Which agent owns the session (default: route automatically).",
    )
    verify_p.add_argument(
        "--json",
        action="store_true",
        help="Emit the verification payload as JSON.",
    )
    _add_redact_flag(verify_p)
    verify_p.set_defaults(func=_run_proof_verify)


def _render_mint(res: dict[str, Any]) -> str:
    return (
        f"[ПРУФ] {res.get('event_id')} {res.get('token')} "
        f"| {res.get('preview_80', '')}"
    )


def _render_verify(res: dict[str, Any]) -> str:
    verdict = res.get("verdict")
    lines = [
        f"verdict: {verdict}",
        f"token: {res.get('token')}",
        f"event_id: {res.get('event_id')}",
        f"agent: {res.get('agent')} | role: {res.get('role')} | ts: {res.get('ts')} (age_sec={res.get('age_sec')})",
        f"sha256: {res.get('sha256')}",
    ]
    if res.get("claim_match") is not None:
        lines.append(f"claim_match: {res.get('claim_match')}")
    parts = res.get("parts")
    if isinstance(parts, dict) and parts.get("composite_parts"):
        lines.append(f"composite_parts: {json.dumps(parts, ensure_ascii=False)}")
    if res.get("text") is not None:
        lines.append("")
        lines.append(res["text"])
    if res.get("get_body_hint"):
        lines.append(f"hint: {res['get_body_hint']}")
    return "\n".join(lines)


def _run_proof_mint(args: argparse.Namespace) -> int:
    from ai_r.proof import proof_mint as _core

    try:
        res = _core(
            args.ref,
            last_user=args.last_user,
            agent=args.agent,
            redact=args.redact,
        )
    except ValueError as exc:
        return _exit_with_error(str(exc), code=2)

    if res.get("error"):
        if args.json:
            json.dump(res, sys.stdout, ensure_ascii=False, indent=2)
            sys.stdout.write("\n")
            return 1
        return _exit_with_error(
            f"{res.get('error')}: {res.get('message', args.ref)}",
            code=1,
        )

    if args.json:
        json.dump(res, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return 0
    print(_render_mint(res))
    return 0


def _run_proof_verify(args: argparse.Namespace) -> int:
    from ai_r.proof import proof_verify as _core

    try:
        res = _core(
            args.token,
            claim=args.claim,
            agent=args.agent,
            redact=args.redact,
        )
    except ValueError as exc:
        return _exit_with_error(str(exc), code=2)

    if args.json:
        json.dump(res, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        print(_render_verify(res))

    verdict = res.get("verdict")
    ok = verdict in ("ANCHORED", "TRANSCRIPT") and res.get("claim_match") is not False
    return 0 if ok else 1
