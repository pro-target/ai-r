"""The ``audit_brief`` preset — a token-lean session digest for auditors.

Answers "what happened in this session, verbatim where it matters" in ONE call,
inside a hard character budget.  An auditor reconstructing a session today has
to chain ``read_session`` + ``query`` + ``plan`` + ``find_file_edits`` +
``session_stats`` by hand and then trim the output; this preset bakes exactly
that chain with a deterministic selection algorithm and a token budget — the
project preset rule (one call = a fixed chain of base verbs with an algorithm
inside, never a second engine).

The baked chain (existing projections only, no new event taxonomy):

1. **User turns, VERBATIM** — ``query(type="user_turn", session=…)``.  The
   user's words are the auditor's ground truth (rule: "auditor collects user
   turns"), so they are emitted in full and are **NEVER truncated** by the
   budget.
2. **Plans / decisions** — the ``plan`` projection (atoms + the final body)
   plus ``plan_feedback`` («plan quote → user comment» verdict pairs).
3. **Tool-call footprint** — the SAME ``query`` scan's ``tool_call`` rows,
   folded by ``aggregate(group_by="tool_kind")`` (counts, not dumps) + the
   notable errors (rows whose correlated result carried ``is_error``).
4. **File footprint** — the edit/write rows' ``file`` refs from that same
   scan, folded to distinct files with edit counts.  (The ``find_file_edits``
   core has no session facet and scans the whole corpus by ``path`` substring,
   so the session-scoped footprint reuses the event stream's existing file
   refs instead — same classifier, zero new scanning code.)
5. **Token breakdown** — :func:`ai_r.tokens.session_tokens` +
   :func:`ai_r.tokens.component_tokens`, the SAME per-session SSOT
   ``session_stats(with_tokens)`` and ``read_session(with_tokens)`` read.

Deterministic budget algorithm (two-step: build full → tighten in a FIXED
ladder until the serialized digest fits ``budget_chars``):

1. drop tool-call error details (counts stay);
2. drop the per-file edit list (counts stay);
3. drop plan bodies + feedback quote/comment texts (references stay — bodies
   on-demand via ``get_body``).

If the digest still exceeds the budget after the full ladder, the user turns
alone (plus the summary counts) are over it: they stay VERBATIM and the
response carries an honest ``over_budget: true`` + a ``note`` pointing at the
full projections — never a silently clipped ground truth.

Honesty rules (house-wide): absence is honest (``tokens.source`` ``null``
without a signal, empty ``plans`` for agents with no plan signal), matching
runs on RAW text while emitted text is redacted by default (F2.1), and the
budget is measured on the ACTUAL serialized JSON — the WHOLE emitted payload,
``budget``/``redactions`` blocks included (they are attached before the
ladder runs, and ``used_chars`` is folded to a fixed point so it equals the
final serialized length) — not a guess.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional, Tuple

from ai_r.events import (
    aggregate as _aggregate,
    plan as _plan,
    plan_feedback as _plan_feedback,
    query as _query,
)
from ai_r.locate import locate as _locate
from ai_r.parsers import PARSERS, Session, iso, target_agents
from ai_r.parsers._common import cached_read_messages
from ai_r.redact import merge_redaction_counts, redact_text
from ai_r.resume import resume_command
from ai_r.tokens import component_tokens, session_tokens

__all__ = ["DEFAULT_BUDGET_CHARS", "audit_brief"]


# --- knobs (deterministic, all caps are ai-r-authored bounds) ----------------
# The hard character budget the serialized digest must fit (0 = unlimited).
# ~15k chars ≈ ~4k tokens — a digest an auditor can afford per session.
DEFAULT_BUDGET_CHARS: int = 15_000

# Level-0 inline caps — applied BEFORE the budget ladder, so a single huge
# plan body cannot eat the whole budget on its own.  Cut with the house
# ``…[truncated]`` marker; the full body stays on-demand via ``get_body``.
_PLAN_BODY_CHARS_CAP = 4_000
_FEEDBACK_CHARS_CAP = 500

# Detail-list caps (the "notable" selection is deterministic: first N in
# chronological / count order; the *_count fields always carry the full total).
_ERROR_RECORDS_CAP = 10
_FILE_RECORDS_CAP = 20

# Ambiguous id-prefix resolution: how many candidates the error names.
_PREFIX_CANDIDATES_CAP = 5

_TRUNCATION_MARKER = "…[truncated]"


def _measure(payload: Any) -> int:
    """The digest's budget currency: chars of its serialized JSON."""
    return len(json.dumps(payload, ensure_ascii=False, default=str))


def _ref_value(refs: Any, key: str) -> Any:
    for r in refs or ():
        if isinstance(r, dict) and key in r:
            return r[key]
    return None


def _cap(text: Optional[str], cap: int) -> Optional[str]:
    if isinstance(text, str) and len(text) > cap:
        return text[:cap] + _TRUNCATION_MARKER
    return text


def _resolve_session(
    session: str, agent: Optional[str], redact: bool = True
) -> Tuple[Session, Any]:
    """Resolve ``session`` to its :class:`Session` + owning parser.

    Same agent-optional semantics as ``read_session``: the id is looked up
    across every parser (scoped when ``agent`` is given).  A non-exact id
    then falls back to the SAME id-prefix matching :func:`ai_r.locate.locate`
    runs (uuid / path-stem prefix, e.g. the 8-hex head) — reused wholesale,
    not a duplicate matcher: a unique prefix match resolves to its full uuid;
    an ambiguous one raises :class:`ValueError` naming the candidates
    (capped at :data:`_PREFIX_CANDIDATES_CAP`); zero matches raise
    :class:`FileNotFoundError` carrying locate's closest-title suggestions.
    The MCP wrapper maps those to ``invalid_argument`` / ``not_found``.
    """
    for agent_name in target_agents(agent):
        parser = PARSERS[agent_name]
        try:
            if parser.session_exists(session):
                return parser.read_session(session), parser
        except (ValueError, OSError):
            continue
    found = _locate(session, agent=agent, limit=0, redact=redact)
    id_matches = [
        m for m in found.get("matches") or () if m.get("match") == "id"
    ]
    if len(id_matches) == 1 and id_matches[0].get("uuid") != session:
        resolved = id_matches[0]
        return _resolve_session(resolved["uuid"], resolved["agent"], redact)
    if len(id_matches) > 1:
        listed = ", ".join(
            f"{m.get('uuid')} ({m.get('title') or 'untitled'})"
            for m in id_matches[:_PREFIX_CANDIDATES_CAP]
        )
        raise ValueError(
            f"session prefix {session!r} is ambiguous — "
            f"{len(id_matches)} matches: {listed}"
        )
    scope = agent or "any supported agent"
    message = f"session {session!r} not found under {scope}"
    suggestions = found.get("suggestions") or []
    if suggestions:
        message += "; closest titles: " + ", ".join(
            repr(s) for s in suggestions
        )
    raise FileNotFoundError(message)


# --- budget-ladder droppers (fixed order; each returns True when it removed
# something, so the emitted ``dropped`` list never over-claims) ---------------


def _drop_tool_error_details(resp: Dict[str, Any]) -> bool:
    tools = resp.get("tools") or {}
    if tools.get("errors"):
        tools["errors"] = None
        tools["errors_dropped"] = True
        return True
    return False


def _drop_file_details(resp: Dict[str, Any]) -> bool:
    files = resp.get("files") or {}
    dropped = False
    if files.get("edited"):
        files["edited"] = None
        files["edited_dropped"] = True
        dropped = True
    if files.get("read"):
        files["read"] = None
        files["read_dropped"] = True
        dropped = True
    return dropped


def _drop_subagent_file_details(resp: Dict[str, Any]) -> bool:
    subagents = resp.get("subagents")
    if not isinstance(subagents, dict):
        return False
    dropped = False
    for child in subagents.get("children") or ():
        if isinstance(child, dict) and child.get("files_edited"):
            child["files_edited"] = None
            child["files_edited_dropped"] = True
            dropped = True
    if dropped:
        subagents["file_details_dropped"] = True
    return dropped


def _drop_plan_bodies(resp: Dict[str, Any]) -> bool:
    plans = resp.get("plans") or {}
    dropped = False
    for atom in plans.get("tasks") or ():
        if atom.get("body") is not None:
            atom["body"] = None
            atom["body_dropped"] = True
            dropped = True
    for pair in plans.get("feedback") or ():
        if pair.get("quote") is not None or pair.get("comment") is not None:
            pair["quote"] = None
            pair["comment"] = None
            dropped = True
    if dropped:
        plans["detail_dropped"] = True
    return dropped


# The FIXED tightening ladder: tool details first, then the per-file list,
# then the plan/feedback (assistant-authored) quotes.  User turns are not on
# the ladder — they are never cut.
_LADDER: Tuple[Tuple[str, Callable[[Dict[str, Any]], bool]], ...] = (
    ("tool_error_details", _drop_tool_error_details),
    ("file_details", _drop_file_details),
    ("subagent_file_details", _drop_subagent_file_details),
    ("plan_bodies", _drop_plan_bodies),
)


# --- the preset ---------------------------------------------------------------


def audit_brief(
    session: str,
    *,
    agent: Optional[str] = None,
    budget_chars: int = DEFAULT_BUDGET_CHARS,
    redact: bool = True,
    include_subagents: bool = False,
) -> dict[str, Any]:
    """One-call, budgeted session digest for auditors (stage-4 preset).

    The baked chain (see module docstring): ONE ``query`` scan over the
    session's events → user turns verbatim + tool/file footprint via
    ``aggregate`` folds; the ``plan``/``plan_feedback`` projections for the
    decision trail; the ``ai_r.tokens`` SSOT for the token breakdown — then a
    deterministic budget ladder tightens the digest until it fits.

    Args:
        session: The session uuid, or a unique id prefix (e.g. the 8-hex
            head) — resolved through the SAME id-prefix matching ``locate``
            uses; the digest's ``session.uuid`` echoes the full resolved id.
        agent: Optional agent hint (``claude``/``codex``/…); ``None`` = the
            id is resolved across every parser (same as ``read_session``).
        budget_chars: Hard budget on the serialized digest, in characters
            (default :data:`DEFAULT_BUDGET_CHARS`; ``0`` = unlimited, the
            ladder never runs).  Measured on the WHOLE emitted payload —
            ``budget``/``redactions`` blocks included; ``used_chars`` equals
            the final serialized length.  User turns are NEVER truncated.
        redact: ``True`` (default) masks secrets in the emitted title / user
            texts / plan bodies / feedback pairs and adds a ``redactions``
            type→count dict when anything was masked; ``False`` returns raw.

    Returns:
        A dict of deterministic sections::

            {
              "session":    {uuid, agent, title, date, project_dir,
                             launch_surface, kind, parent_uuid,
                             message_count, models, resume_command, path},
              "user_turns": [{id, ts, text}, ...],   # verbatim, NEVER cut
              "user_turns_count": N,
              "plans":      {count, tasks: [...], feedback: [...],
                             feedback_count},
              "tools":      {total, by_kind: {kind: n}, errors_count, errors_dropped,
                             errors: [{id, ts, tool, tool_kind}, ...]},
              "files":      {count, edited: [{file, edits}, ...],
                             read_count, read: [{file, reads}, ...]},
              "tokens":     {...session_tokens...},
              "component_tokens": {...} | null,
              "budget":     {budget_chars, used_chars, dropped: [...],
                             over_budget, note_truncation, note?},
              "redactions": {...}    # only when something was masked
            }

    Raises:
        ValueError: invalid arguments (empty ``session``, unknown ``agent``,
            negative/non-int ``budget_chars``, non-bool ``redact``) or an
            AMBIGUOUS id prefix (the message names the candidates).
        FileNotFoundError: the session id/prefix is not found under any
            parser (the message carries closest-title suggestions).
    """
    if not isinstance(session, str) or not session.strip():
        raise ValueError(f"session must be a non-empty uuid string, got {session!r}")
    if (
        not isinstance(budget_chars, int)
        or isinstance(budget_chars, bool)
        or budget_chars < 0
    ):
        raise ValueError(
            f"budget_chars must be a non-negative integer, got {budget_chars!r}"
        )
    if not isinstance(redact, bool):
        raise ValueError(f"redact must be a bool, got {redact!r}")
    if not isinstance(include_subagents, bool):
        raise ValueError(
            f"include_subagents must be a bool, got {include_subagents!r}"
        )

    sess_obj, parser = _resolve_session(session.strip(), agent, redact)
    agent_label = sess_obj.agent.value.lower()
    uuid = sess_obj.uuid

    redactions: dict[str, int] = {}

    def _emit(text: Optional[str]) -> Optional[str]:
        """Emission-time redaction (F2.1) — matching above ran on RAW text."""
        if not redact or not isinstance(text, str) or not text:
            return text
        new_val, counts = redact_text(text)
        if counts and isinstance(new_val, str):
            merge_redaction_counts(redactions, counts)
            return new_val
        return text

    # --- Step 1: ONE query scan over the session's normalized events -------
    # Single-scan (F2): this ONE materialization feeds EVERY projection
    # below — the user/tool rows directly, the plan projections via the
    # ``_events`` seam (plan/plan_feedback reuse these rows instead of
    # each re-running iter_events), and the token breakdown via the core
    # read cache (one parse, shared by the whole call).  The digest is
    # byte-identical to the multi-pass chain it replaced (guarded by
    # ``tests/test_audit_brief_single_scan.py`` + the main suite).
    events = _query(
        session=[uuid], agent=agent_label, limit=0, redact=False
    )
    user_rows = [ev for ev in events if ev.get("type") == "user_turn"]
    tool_rows = [
        ev for ev in events if str(ev.get("type", "")).startswith("tool_call")
    ]
    # The plan projections' ``_events`` input == the rows their internal
    # ``query(type="plan_event", …, redact=False)`` would return (the type
    # gate is an exact match; grouping re-sorts by file order internally).
    plan_rows = [ev for ev in events if ev.get("type") == "plan_event"]

    # (a) user turns — VERBATIM, chronological (the query scan's date order).
    user_turns = [
        {"id": ev.get("id"), "ts": ev.get("ts"), "text": _emit(ev.get("text"))}
        for ev in user_rows
    ]

    # (b) plans / decisions — the existing plan projections, slimmed.
    plan_atoms = _plan(uuid, agent=agent_label, bodies="final", _events=plan_rows)
    tasks: List[dict[str, Any]] = []
    for atom in plan_atoms:
        entry: dict[str, Any] = {
            "id": atom.get("id"),
            "task_id": atom.get("task_id"),
            "kind": atom.get("kind"),
            "version": atom.get("version"),
            "title": _emit(atom.get("title")),
        }
        if atom.get("kind") == "final":
            entry["body"] = _emit(_cap(atom.get("body"), _PLAN_BODY_CHARS_CAP))
            entry["body_source"] = atom.get("body_source")
        tasks.append(entry)
    feedback_pairs = [
        {
            "plan_id": pair.get("plan_id"),
            "plan_version": pair.get("plan_version"),
            "verdict": pair.get("verdict"),
            "round": pair.get("round"),
            "section": pair.get("section"),
            "quote": _emit(_cap(pair.get("quote"), _FEEDBACK_CHARS_CAP)),
            "comment": _emit(_cap(pair.get("comment"), _FEEDBACK_CHARS_CAP)),
            "ts": pair.get("ts"),
            "ref": pair.get("ref"),
        }
        for pair in _plan_feedback(
            uuid, agent=agent_label, _events=plan_rows
        )
    ]

    by_kind_rollup = _aggregate(
        tool_rows, group_by="tool_kind", metrics=("count",)
    )
    by_kind = {
        str(g.get("group")): g.get("count")
        for g in by_kind_rollup.get("groups", ())
    }
    error_rows = [
        ev for ev in tool_rows if _ref_value(ev.get("refs"), "is_error") is True
    ]
    errors = [
        {
            "id": ev.get("id"),
            "ts": ev.get("ts"),
            "tool": _ref_value(ev.get("refs"), "tool"),
            "tool_kind": ev.get("tool_kind"),
        }
        for ev in error_rows[:_ERROR_RECORDS_CAP]
    ]

    # (d) file footprint — the edit/write and read rows' existing file refs, folded.
    file_counts: dict[str, int] = {}
    read_file_counts: dict[str, int] = {}
    for ev in tool_rows:
        kind = ev.get("tool_kind")
        path = _ref_value(ev.get("refs"), "file")
        if not isinstance(path, str) or not path:
            continue
        if kind in ("edit", "write"):
            file_counts[path] = file_counts.get(path, 0) + 1
        elif kind == "read":
            read_file_counts[path] = read_file_counts.get(path, 0) + 1
    edited = [
        {"file": path, "edits": n}
        for path, n in sorted(file_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ][:_FILE_RECORDS_CAP]
    read_files = [
        {"file": path, "reads": n}
        for path, n in sorted(
            read_file_counts.items(), key=lambda kv: (-kv[1], kv[0])
        )
    ][:_FILE_RECORDS_CAP]

    # (e) token breakdown — the same per-session SSOT the token surfaces use.
    try:
        messages = cached_read_messages(sess_obj.agent.value, parser, uuid)
    except (FileNotFoundError, ValueError, OSError):
        messages = []
    tokens_block = session_tokens(sess_obj, messages=messages)
    comp_block = component_tokens(messages, agent=agent_label)

    response: dict[str, Any] = {
        "session": {
            "uuid": uuid,
            "agent": agent_label,
            "title": _emit(sess_obj.title),
            "date": iso(sess_obj.date),
            "project_dir": sess_obj.project_dir,
            "launch_surface": sess_obj.launch_surface,
            "kind": sess_obj.kind,
            "parent_uuid": sess_obj.parent_uuid,
            "message_count": sess_obj.message_count,
            "models": list(sess_obj.models),
            "resume_command": resume_command(sess_obj),
            "path": str(sess_obj.path),
        },
        "user_turns": user_turns,
        "user_turns_count": len(user_turns),
        "plans": {
            "count": len(tasks),
            "tasks": tasks,
            "feedback": feedback_pairs,
            "feedback_count": len(feedback_pairs),
        },
        "tools": {
            "total": len(tool_rows),
            "by_kind": by_kind,
            "errors_count": len(error_rows),
            "errors_dropped": len(errors) < len(error_rows),
            "errors": errors,
        },
        "files": {
            "count": len(file_counts),
            "edited": edited,
            "read_count": len(read_file_counts),
            "read": read_files,
        },
        "tokens": tokens_block,
        "component_tokens": comp_block,
    }

    if include_subagents:
        from ai_r.session_stats import children_of

        children = children_of(uuid, agent=agent_label)
        children_out: List[dict[str, Any]] = []
        for child in children:
            child_agent = child.agent.value.lower()
            child_events = _query(
                session=[child.uuid],
                agent=child_agent,
                limit=0,
                redact=False,
            )
            child_tools = [
                ev
                for ev in child_events
                if str(ev.get("type", "")).startswith("tool_call")
            ]
            child_errors = sum(
                1
                for ev in child_tools
                if _ref_value(ev.get("refs"), "is_error") is True
            )
            child_file_counts: dict[str, int] = {}
            child_read_files: set[str] = set()
            for ev in child_tools:
                kind = ev.get("tool_kind")
                fpath = _ref_value(ev.get("refs"), "file")
                if not isinstance(fpath, str) or not fpath:
                    continue
                if kind in ("edit", "write"):
                    child_file_counts[fpath] = (
                        child_file_counts.get(fpath, 0) + 1
                    )
                elif kind == "read":
                    child_read_files.add(fpath)
            files_edited = [
                fpath
                for fpath, _ in sorted(
                    child_file_counts.items(), key=lambda kv: (-kv[1], kv[0])
                )[:8]
            ]

            child_parser = PARSERS.get(child.agent)
            child_msgs: List[Any] = []
            if child_parser is not None:
                try:
                    child_msgs = cached_read_messages(
                        child.agent.value, child_parser, child.uuid
                    )
                except (FileNotFoundError, ValueError, OSError):
                    child_msgs = []
            child_tok = session_tokens(child, messages=child_msgs)
            child_extra = child.extra if isinstance(child.extra, dict) else {}
            children_out.append(
                {
                    "uuid": child.uuid,
                    "agent": child_agent,
                    "subagent_type": child_extra.get("subagent_type"),
                    "title": _emit(_cap(child.title, 120)),
                    "models": list(child.models),
                    "message_count": child.message_count,
                    "tools_total": len(child_tools),
                    "errors_count": child_errors,
                    "files_edited": files_edited,
                    "files_read_count": len(child_read_files),
                    "tokens": {
                        "total": child_tok.get("total"),
                        "source": child_tok.get("source"),
                    },
                }
            )
        response["subagents"] = {
            "count": len(children_out),
            "children": children_out,
        }

    # --- Step 2: the deterministic budget ladder ---------------------------
    # The budget/redactions blocks are part of the emitted payload, so they
    # are part of the measurement: attach them FIRST, then tighten until the
    # ACTUAL serialized JSON — the whole response, nothing excluded — fits.
    dropped: List[str] = []
    budget_block: dict[str, Any] = {
        "budget_chars": budget_chars,
        "used_chars": 0,
        "dropped": dropped,  # the live list — appends count immediately
        "over_budget": False,
        # Always-present clarity line (its chars are measured too): a cut
        # here is a DIGEST-side cut, never evidence that the transcript
        # lacks the text — an auditor misread exactly this, so the digest
        # now says it out loud on every call.
        "note_truncation": (
            "truncated previews / dropped detail do NOT mean missing "
            f"transcript text; full bodies: get_body(<id>) / read_session('{uuid}')"
        ),
    }
    response["budget"] = budget_block
    if redactions:
        response["redactions"] = redactions

    def _remeasure() -> int:
        """Measure the FULL payload, folding ``used_chars`` to a fixed point.

        ``used_chars`` sits inside the JSON it measures, so its own digit
        count is part of the length; the iteration is monotone (digit count
        never shrinks as the value grows) and stabilizes in a step or two.
        """
        for _ in range(8):
            used = _measure(response)
            if budget_block["used_chars"] == used:
                return used
            budget_block["used_chars"] = used
        return _measure(response)

    if budget_chars:
        for label, dropper in _LADDER:
            if _remeasure() <= budget_chars:
                break
            if dropper(response):
                dropped.append(label)
        if _remeasure() > budget_chars:
            budget_block["over_budget"] = True
            budget_block["note"] = (
                "the remaining digest (user turns verbatim + summary counts) "
                "exceeds budget_chars; user turns are the auditor's ground "
                "truth and are NEVER truncated — emitted whole. Full "
                f"projections: query(type='user_turn', session='{uuid}') / "
                f"read_session('{uuid}')."
            )
    # Final honest fold: used_chars == the serialized length of THIS payload.
    _remeasure()
    return response
