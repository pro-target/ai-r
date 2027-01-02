"""On-demand event bodies, resolved against one snapshot per session in a batch."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cached_property
from typing import Any, List, Optional, Sequence, Tuple

from ai_r.events._common import Event, _plan_ref_value
from ai_r.events.model import (
    _PlanResponse, _PlanSignal, _plan_responses_for_session, _plan_signals_for_session,
    _wanted_session_snapshots, iter_events,
)
from ai_r.events._projection import _event_to_dict
from ai_r.parsers import PARSERS, AgentName, Message, coerce_agent
from ai_r.parsers._common import cached_read_messages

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


@dataclass
class _SessionBodies:
    """Events and their original messages from one request-local snapshot."""

    agent: str
    events: list[Event]
    messages: Sequence[Message]
    path: str

    @cached_property
    def by_id(self) -> dict[str, Event]:
        return {event.id: event for event in self.events}

    @cached_property
    def plan_ids(self) -> list[str]:
        return [e.id for e in self.events if e.type == "plan_event"]

    @cached_property
    def signals(self) -> list[_PlanSignal]:
        return _plan_signals_for_session(self.messages, agent=self.agent, session_path=self.path)

    @cached_property
    def responses(self) -> list[_PlanResponse]:
        return _plan_responses_for_session(self.messages, agent=self.agent)

    def tool(self, event: Event) -> Optional[dict]:
        if event.tool_index is None or not 0 <= event.message_index < len(self.messages):
            return None
        calls = self.messages[event.message_index].tool_use
        if not 0 <= event.tool_index < len(calls):
            return None
        tool = calls[event.tool_index]
        return tool if isinstance(tool, dict) else None


def _resolve_session(session_id: str, ordered: Sequence[AgentName]) -> Optional[_SessionBodies]:
    for name in ordered:
        parser = PARSERS.get(name)
        if parser is None:
            continue
        agent = name.value.lower()
        exists = getattr(parser, "session_exists", None)
        if callable(exists) and callable(getattr(parser, "read_session", None)):
            for session, messages, events in _wanted_session_snapshots(
                name, parser, frozenset([session_id]), noise="include", project_dir=None
            ):
                if events:
                    return _SessionBodies(agent, events, messages, session.path)
        else:
            # Inventory-only adapters use iter_events' canonical fallback.
            if callable(exists):
                try:
                    if not exists(session_id):
                        continue
                except (FileNotFoundError, ValueError, OSError):
                    continue
            events = list(iter_events(agent=agent, session=session_id))
            if events:
                messages = cached_read_messages(name.value, parser, session_id)
                return _SessionBodies(agent, events, messages, "")
    return None


def _resolve_session_stream(
    session_id: str, ordered: Sequence[AgentName],
) -> Tuple[Optional[str], List[Event]]:
    session = _resolve_session(session_id, ordered)
    return (session.agent, session.events) if session else (None, [])


def _feedback_body_routed(
    session_id: str,
    ordinal: int,
    session: _SessionBodies,
    *,
    max_chars: int,
    redact: bool,
) -> dict[str, Any]:
    """Resolve ``<session>:pf<N>`` using only the routed agent."""
    from ai_r.events.plan import (
        _cap_body_fields,
        _redact_body_fields,
    )

    ref = f"{session_id}:pf{ordinal}"
    plan_ids = session.plan_ids
    signals, responses = session.signals, session.responses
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
    return get_bodies([id], shallow, max_chars=max_chars, redact=redact,
                      include_thinking=include_thinking, tool_result=tool_result, agent=agent)[0]


def get_bodies(
    ids: Sequence[str],
    shallow: bool = False,
    *,
    max_chars: int = _BODY_CHARS_CAP,
    redact: bool = True,
    include_thinking: bool = False,
    tool_result: bool = False,
    agent: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Resolve each session once. Preserve input order, duplicates and per-ID errors."""
    groups: dict[str, list[int]] = {}
    results: list[dict[str, Any]] = [{} for _ in ids]
    for i, event_id in enumerate(ids):
        if not event_id or ":" not in event_id:
            results[i] = {"error": "invalid_argument", "message": f"invalid id {event_id!r}"}
            continue
        groups.setdefault(event_id.rsplit(":", 1)[0], []).append(i)
    for session_id, positions in groups.items():
        ordered, err = _route_order(session_id, agent)
        session = _resolve_session(session_id, ordered) if err is None else None
        for i in positions:
            results[i] = err or _body_from_session(
                ids[i], session, shallow=shallow, max_chars=max_chars, redact=redact,
                include_thinking=include_thinking, tool_result=tool_result,
            )
    return results


def _body_from_session(
    id: str, session: Optional[_SessionBodies], *, shallow: bool, max_chars: int,
    redact: bool, include_thinking: bool, tool_result: bool,
) -> dict[str, Any]:
    from ai_r.events.plan import _cap_body_fields, _redact_body_fields, _tool_call_body

    feedback_match = _FEEDBACK_ID_RE.match(id)
    if tool_result and feedback_match:
        return {"error": "invalid_argument", "message": "tool_result requires a tool call"}
    if session is None:
        return {"error": "not_found", "id": id}
    if feedback_match:
        try:
            ordinal = int(feedback_match.group("ord"))
        except ValueError:
            return {"error": "not_found", "id": id}
        return _feedback_body_routed(
            feedback_match.group("sid"),
            ordinal,
            session,
            max_chars=max_chars,
            redact=redact,
        )

    event = session.by_id.get(id)
    if event is None:
        return {"error": "not_found", "id": id}

    if event.type.startswith("tool_call"):
        return _tool_call_body(
            event, session.tool(event), session.messages,
            max_chars=max_chars, redact=redact, tool_result=tool_result
        )

    if tool_result:
        return {"error": "invalid_argument", "message": "tool_result requires a tool call"}
    if event.type != "plan_event":
        out: dict[str, Any] = {"id": id, "type": event.type, "text": event.text}
        if include_thinking and 0 <= event.message_index < len(session.messages):
            thinking = getattr(session.messages[event.message_index], "thinking", "")
            if isinstance(thinking, str) and thinking:
                out["thinking"] = thinking
        cap_fields = ("text", "thinking") if include_thinking else ("text",)
        out = _redact_body_fields(out, redact)
        return _cap_body_fields(out, max_chars, cap_fields)

    return _plan_body(event, session, shallow=shallow, max_chars=max_chars, redact=redact)


def _plan_body(
    event: Event, session: _SessionBodies, *, shallow: bool, max_chars: int, redact: bool,
) -> dict[str, Any]:
    from ai_r.events.plan import _assign_plan_kinds, _cap_body_fields, _redact_body_fields

    id = event.id
    plan_ids = session.plan_ids
    try:
        ordinal = plan_ids.index(event.id)
    except ValueError:
        ordinal = -1
    signals = session.signals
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
            [_event_to_dict(session.by_id[pid]) for pid in plan_ids]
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
