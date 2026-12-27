"""``ai-r read`` subcommand handler."""

from __future__ import annotations

import argparse
from ai_r.parsers._history import read_checked
import json
import sys
from typing import Any, List, Optional

from ai_r.cli.shared import (
    _add_redact_flag,
    _AGENT_CHOICES,
    _exit_with_error,
    _format_session_detail,
    _format_token_table,
    _messages_to_dicts,
    _redact_obj,
    _redact_str,
    _session_to_dict,
    resolve_session,
)


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``read`` subcommand on ``subparsers``."""
    read_p = subparsers.add_parser("read", help="Read a single session by uuid")
    read_p.add_argument("uuid", help="Session uuid (validated against [A-Za-z0-9_.-]).")
    read_p.add_argument(
        "--agent",
        choices=_AGENT_CHOICES,
        help="Which agent owns the session (default: try all).",
    )
    read_p.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON instead of a human-readable dump.",
    )
    read_p.add_argument(
        "--messages",
        action="store_true",
        help="Also dump the session's messages (truncated text + tool names).",
    )
    read_p.add_argument(
        "--tail",
        type=int,
        default=None,
        metavar="N",
        help=(
            "With --messages, show only the last N messages while "
            "preserving original 1-based [idx] numbering and full-session "
            "token counts."
        ),
    )
    read_p.add_argument(
        "--with-tokens",
        action="store_true",
        help=(
            "Attach the per-component token estimate (user_turn / "
            "assistant_turn / thinking / plan / tool_call:<kind>)."
        ),
    )
    read_p.add_argument(
        "--include-subagents",
        action="store_true",
        help=(
            "With --with-tokens, also roll up spawned subagent children "
            "(parent + children + folded total)."
        ),
    )
    _add_redact_flag(read_p)
    read_p.set_defaults(func=_run_read)


def _run_read(args: argparse.Namespace) -> int:
    tail = getattr(args, "tail", None)
    if tail is not None and (isinstance(tail, bool) or tail <= 0):
        return _exit_with_error(
            f"--tail must be a positive integer (> 0), got {tail!r}",
            code=2,
        )

    resolved = resolve_session(args)
    if isinstance(resolved, int):
        return resolved
    agent_name, parser, session = resolved

    want_messages = bool(getattr(args, "messages", False))
    want_tokens = bool(getattr(args, "with_tokens", False))
    want_subagents = bool(getattr(args, "include_subagents", False))
    message_dicts: Optional[List[dict[str, Any]]] = None
    raw_messages: Optional[List[Any]] = None
    message_read_failed = False
    start_index = 1
    # ``--with-tokens`` needs the raw messages too, so read them whenever
    # either flag is set (a single parse feeds both surfaces).
    if want_messages or want_tokens:
        read_messages = getattr(parser, "read_messages", None)
        if read_messages is None:
            print(
                f"ai-r: read_messages unavailable for {agent_name.value}",
                file=sys.stderr,
            )
        else:
            try:
                messages, message_read_failed = read_checked(read_messages, session.uuid)
                raw_messages = messages
                if want_messages:
                    total_msgs = len(messages)
                    if tail is not None and total_msgs > tail:
                        start_index = total_msgs - tail + 1
                        sliced = messages[-tail:]
                    else:
                        sliced = messages
                    message_dicts = _messages_to_dicts(sliced)
            except Exception as exc:  # noqa: BLE001
                message_read_failed = True
                print(
                    f"ai-r: failed to read messages: {exc}",
                    file=sys.stderr,
                )

    # Per-component token estimate — ONLY via the core; the CLI never counts.
    token_block: Optional[dict[str, Any]] = None
    sess_token_block: Optional[dict[str, Any]] = None
    by_model_block: Optional[dict[str, dict[str, Any]]] = None
    subagent_rollup: Optional[dict[str, Any]] = None
    if want_tokens:
        from ai_r.tokens import component_tokens, session_tokens, tokens_by_model

        token_block = component_tokens(raw_messages or [], agent=agent_name)
        sess_token_block = session_tokens(session, messages=raw_messages)
        by_model_block = tokens_by_model(session, messages=raw_messages)
        if want_subagents:
            subagent_rollup = _subagent_rollup(session.uuid, token_block)

    if args.json:
        payload = _session_to_dict(session)
        payload["completeness"] = session.after_read(raw_messages, message_read_failed)
        if want_messages and message_dicts is not None:
            payload["messages"] = message_dicts
        # Emission-time redaction (F2.1): mask secrets in the title + message
        # bodies before they leave the process.  Token/subagent blocks are
        # integers + ai-r labels only, so they stay outside the pass.
        payload = _redact_obj(payload, args)
        if want_tokens:
            payload["tokens"] = token_block
            payload["session_tokens"] = sess_token_block
            if by_model_block is not None:
                payload["tokens_by_model"] = by_model_block
            if want_subagents:
                payload["subagent_rollup"] = subagent_rollup
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
        return 0

    # Emission-time redaction (F2.1): the rendered detail carries the session
    # title and (truncated) message bodies — mask before printing.
    print(
        _redact_str(
            _format_session_detail(
                session, messages=message_dicts, start_index=start_index
            ),
            args,
        )
    )
    if want_tokens:
        print()
        print(_format_token_table(token_block))
        if by_model_block is not None:
            print()
            print(_format_tokens_by_model(by_model_block))
        if want_subagents:
            print()
            print(_format_subagent_block(subagent_rollup))
    return 0


def _format_tokens_by_model(by_model: dict[str, dict[str, Any]]) -> str:
    """Render per-model exact token usage as a compact section."""
    lines: List[str] = ["Exact usage by model:"]
    for model, vals in by_model.items():
        parts = [f"total={vals.get('total')}"]
        for key, label in (
            ("input", "in"),
            ("output", "out"),
            ("reasoning", "reasoning"),
            ("cache_read", "cache_read"),
            ("cache_write", "cache_write"),
        ):
            val = vals.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                parts.append(f"{label}={val}")
        lines.append(f"  {model}: {', '.join(parts)}")
    return "\n".join(lines)


def _format_subagent_block(rollup: Optional[dict[str, Any]]) -> str:
    """Render the ``--include-subagents`` children after the token table.

    One line per spawned child: uuid, agent, persona (``subagent_type``)
    and the model(s) it ran on — the identity facts the cost join reads
    from the child's own files.
    """
    if not isinstance(rollup, dict):
        return "no subagent data"
    children = rollup.get("children") or []
    header = f"Subagents ({len(children)} children)"
    if not children:
        return header
    lines = [header]
    for child in children:
        if not isinstance(child, dict):
            continue
        bits = [str(child.get("uuid", "?")), f"({child.get('agent', '?')})"]
        if child.get("subagent_type"):
            bits.append(f"persona: {child['subagent_type']}")
        models = child.get("models")
        if models:
            bits.append(f"models: {', '.join(str(m) for m in models)}")
        lines.append(f"  - {' · '.join(bits)}")
    return "\n".join(lines)


def _subagent_rollup(
    parent_uuid: str, parent_block: Optional[dict[str, Any]]
) -> dict[str, Any]:
    """Roll up the parent + spawned children component_tokens (CLI parity).

    Reuses the same core the MCP ``read_session(include_subagents=True)``
    uses — :func:`ai_r.session_stats.children_of` +
    :func:`ai_r.tokens.rollup_component_tokens` (the SSOT fold that drops the
    parent's double-counted ``task`` bucket when children are present and
    reports ``total: None`` when nothing is measurable) — so the CLI never
    re-implements the rollup.
    """
    from ai_r.parsers import PARSERS
    from ai_r.session_stats import children_of, subagent_cost_facts
    from ai_r.tokens import component_tokens, rollup_component_tokens

    children_out: List[dict[str, Any]] = []
    child_blocks: List[Optional[dict[str, Any]]] = []
    for child in children_of(parent_uuid):
        child_parser = PARSERS.get(child.agent)
        child_msgs: List[Any] = []
        if child_parser is not None:
            try:
                child_msgs = child_parser.read_messages(child.uuid)
            except Exception:  # noqa: BLE001
                child_msgs = []
        child_block = component_tokens(child_msgs, agent=child.agent)
        # Identity facts read from the child's OWN files (the same SSOT
        # join the MCP include_subagents rollup uses): persona + models.
        facts = subagent_cost_facts(child, messages=child_msgs)
        child_out: dict[str, Any] = {
            "uuid": child.uuid,
            "agent": child.agent.value.lower(),
            "component_tokens": child_block,
            "tokens": facts["tokens"],
        }
        if facts.get("subagent_type"):
            child_out["subagent_type"] = facts["subagent_type"]
        if facts.get("models"):
            child_out["models"] = facts["models"]
        children_out.append(child_out)
        child_blocks.append(child_block)
    return {
        "parent": parent_block,
        "children": children_out,
        "total": rollup_component_tokens(parent_block, child_blocks),
    }
