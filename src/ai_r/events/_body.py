"""Fast-routed ``get_body`` implementation (prefix + ``session_exists`` routing).

Keeps :mod:`ai_r.events.plan` and :mod:`ai_r.events.model` untouched while
avoiding cross-agent ``zcode`` DB scans whenever an explicit ``agent`` is
supplied or the session id resolves cleanly via cheap prefix /
``session_exists`` probes.
"""

from __future__ import annotations

from typing import Any, List, Optional, Sequence, Tuple

import re

from ai_r.events._common import Event, _plan_ref_value
from ai_r.events.model import iter_events
from ai_r.events.query import query
from ai_r.parsers import PARSERS, AgentName, coerce_agent

_BODY_CHARS_CAP = 500_000
_FEEDBACK_ID_RE = re.compile(r"^(?P<sid>.+):pf(?P<ord>\d+)$")

# Fast file/indexed parsers before the heavy ZCode SQLite store.
_DEFAULT_ROUTE_ORDER: Tuple[AgentName, ...] = (
    AgentName.ANTIGRAVITY,
    AgentName.CLAUDE,
    AgentName.CODEX,
    AgentName.PI,
    AgentName.OPENCODE,
    AgentName.ZCODE,
)


def _route_order(
    session_id: str, agent: Optional[str]
) -> Tuple[List[AgentName], Optional[dict[str, Any]]]:
    """Return ordered candidate agents for ``session_id``, or an error dict."""
    if agent is not None:
        if not isinstance(agent, str):
            return [], {
                "error": "invalid_argument",
                "message": f"agent must be a string or None, got {agent!r}",
            }
        if agent.strip():
            try:
                return [coerce_agent(agent)], None
            except ValueError as exc:
                return [], {"error": "invalid_argument", "message": str(exc)}

    if session_id.startswith("ses_"):
        head = AgentName.OPENCODE
        return [head] + [a for a in _DEFAULT_ROUTE_ORDER if a is not head], None
    if session_id.startswith("sess_"):
        head = AgentName.ZCODE
        return [head] + [a for a in _DEFAULT_ROUTE_ORDER if a is not head], None
    return list(_DEFAULT_ROUTE_ORDER), None


def _resolve_session_stream(
    session_id: str, ordered: Sequence[AgentName]
) -> Tuple[Optional[str], List[Event]]:
    """Probe ``ordered`` parsers via ``session_exists`` and load the stream."""
    for agent_name in ordered:
        parser = PARSERS.get(agent_name)
        if parser is None:
            continue
        exists_fn = getattr(parser, "session_exists", None)
        read_fn = getattr(parser, "read_session", None)
        if callable(exists_fn) and not callable(read_fn):
            try:
                if not exists_fn(session_id):
                    continue
            except (FileNotFoundError, ValueError, OSError):
                continue
        agent_lc = agent_name.value.lower()
        stream = list(iter_events(agent=agent_lc, session=session_id))
        if stream:
            return agent_lc, stream
    return None, []


def _feedback_body_routed(
    session_id: str,
    ordinal: int,
    ordered: Sequence[AgentName],
    *,
    max_chars: int,
    redact: bool,
) -> dict[str, Any]:
    """Resolve ``<session>:pf<N>`` using only the routed agent."""
    from ai_r.events.plan import (
        _cap_body_fields,
        _redact_body_fields,
        _session_plan_context,
    )

    ref = f"{session_id}:pf{ordinal}"
    resolved_agent, stream = _resolve_session_stream(session_id, ordered)
    if not stream:
        return {"error": "not_found", "id": ref}
    plan_ids = [e.id for e in stream if e.type == "plan_event"]
    signals, responses = _session_plan_context(
        session_id, resolved_agent or stream[0].agent
    )
    if not (0 <= ordinal < len(responses)):
        return {"error": "not_found", "id": ref}
    resp = responses[ordinal]
    plan_id: Optional[str] = None
    for i, sig in enumerate(signals):
        if sig.tool_use_id == resp.tool_use_id and i < len(plan_ids):
            plan_id = plan_ids[i]
            break
    result: dict[str, Any] = {
        "id": ref,
        "type": "plan_feedback",
        "verdict": resp.verdict,
        "plan_id": plan_id,
        "text": resp.raw,
        "pairs": [
            {"quote": quote, "comment": comment}
            for quote, comment in resp.pairs
        ],
        "ts": resp.ts,
    }
    result = _redact_body_fields(result, redact)
    return _cap_body_fields(result, max_chars, ("text",))


def get_body(
    id: str,
    shallow: bool = False,
    *,
    max_chars: int = _BODY_CHARS_CAP,
    redact: bool = True,
    include_thinking: bool = False,
    tool_result: bool = False,
    agent: Optional[str] = None,
) -> dict[str, Any]:
    """Return the on-demand body for an event / plan / plan-feedback id.

    Accepts an optional ``agent`` hint to restrict lookup to that single
    parser; when ``agent`` is omitted, parsers are ordered by id prefix
    (``ses_`` → ``opencode``; ``sess_`` → ``zcode``; otherwise fast local
    parsers before ``zcode``) and probed with ``session_exists`` before any
    ``list_sessions`` scan runs.
    """
    if not id or ":" not in id:
        return {"error": "invalid_argument", "message": f"invalid id {id!r}"}

    from ai_r.events.plan import (
        _assign_plan_kinds,
        _cap_body_fields,
        _redact_body_fields,
        _reread_thinking,
        _session_plan_context,
        _tool_call_body,
    )

    feedback_match = _FEEDBACK_ID_RE.match(id)
    session_id = (
        feedback_match.group("sid") if feedback_match else id.rsplit(":", 1)[0]
    )
    ordered, err = _route_order(session_id, agent)
    if err is not None:
        return err

    if tool_result and feedback_match:
        return {"error": "invalid_argument", "message": "tool_result requires a tool call"}
    if feedback_match:
        try:
            ordinal = int(feedback_match.group("ord"))
        except ValueError:
            return {"error": "not_found", "id": id}
        return _feedback_body_routed(
            session_id,
            ordinal,
            ordered,
            max_chars=max_chars,
            redact=redact,
        )

    _resolved_agent, stream = _resolve_session_stream(session_id, ordered)
    event = next((e for e in stream if e.id == id), None)
    if event is None:
        return {"error": "not_found", "id": id}

    if event.type.startswith("tool_call"):
        return _tool_call_body(
            event, stream, max_chars=max_chars, redact=redact, tool_result=tool_result
        )

    if tool_result:
        return {"error": "invalid_argument", "message": "tool_result requires a tool call"}
    if event.type != "plan_event":
        out: dict[str, Any] = {"id": id, "type": event.type, "text": event.text}
        if include_thinking:
            thinking = _reread_thinking(event)
            if thinking:
                out["thinking"] = thinking
        cap_fields = ("text", "thinking") if include_thinking else ("text",)
        out = _redact_body_fields(out, redact)
        return _cap_body_fields(out, max_chars, cap_fields)

    plan_ids = [e.id for e in stream if e.type == "plan_event"]
    try:
        ordinal = plan_ids.index(event.id)
    except ValueError:
        ordinal = -1
    signals, _ = _session_plan_context(session_id, event.agent)
    sig = signals[ordinal] if 0 <= ordinal < len(signals) else None
    title = _plan_ref_value(event.refs, "title") or event.text or ""
    path = _plan_ref_value(event.refs, "path")
    result: dict[str, Any] = {
        "id": id,
        "type": "plan_event",
        "title": title,
        "path": path,
        "shallow": bool(shallow),
    }
    if sig is not None:
        result["body"] = sig.body
        if sig.steps:
            result["steps"] = [dict(s) for s in sig.steps]
        if sig.status:
            result["status"] = sig.status

    if shallow:
        task_plans = _assign_plan_kinds(
            query(
                type="plan_event",
                session=session_id,
                agent=event.agent,
                redact=False,
            )
        )
        my = next((p for p in task_plans if p.id == id), None)
        if my is not None:
            final = next(
                (
                    p
                    for p in task_plans
                    if p.task_id == my.task_id
                    and p.kind in ("final", "completed_major")
                ),
                None,
            )
            if final is not None and final.id != id:
                try:
                    final_ordinal = plan_ids.index(final.id)
                except ValueError:
                    final_ordinal = -1
                final_sig = (
                    signals[final_ordinal]
                    if 0 <= final_ordinal < len(signals)
                    else None
                )
                result["id"] = final.id
                result["title"] = final.title
                result["path"] = final.path
                result["body"] = final_sig.body if final_sig else None
                if final_sig and final_sig.steps:
                    result["steps"] = [dict(s) for s in final_sig.steps]
                if final_sig and final_sig.status:
                    result["status"] = final_sig.status
            result["dropped_drafts"] = [
                p.id
                for p in task_plans
                if p.task_id == my.task_id
                and p.kind == "draft"
                and p.id != result["id"]
            ]

    result = _redact_body_fields(result, redact)
    return _cap_body_fields(result, max_chars, ("body",))
