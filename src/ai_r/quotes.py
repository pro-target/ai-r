"""The ``quotes`` preset (F5.2) — user quotes of prior in-session content.

Answers "where did the user quote something the agent said, and what did they
say about it?" in one call.  When a user selects a chunk of a prior message
and comments on it (the "attach selection as context" / quote-reply flow), the
quoted text may be embedded verbatim in their turn. Without a structured
selection it is recovered by matching the user's turn against
the text that came before it. Structured selections retain their individual
comments and, for Codex annotations, a shared request. A plain-text match uses
the longest normalized run shared with a preceding assistant turn.

This is a preset over the existing core, NOT a second engine (project preset
rule):

1. **Step 1 — candidates** come from ``query`` scans (``type="user_turn"`` for
   the commenter, ``type="assistant_turn"`` for the source) — session
   iteration, agent/session/date/noise/project_dir facets and event ids are
   all the query core's.
2. **Deterministic matching** — the reviewed content length uses
   :func:`ai_r.events.model._normalize_rendered_text` (markdown/whitespace
   normalization, reused from the plan-feedback anchorer) and
   :func:`difflib.SequenceMatcher` finds the longest verbatim run.  Zero LLM,
   zero guessing: a run below :data:`MIN_QUOTE_CHARS` is not a quote (honest
   ``null``); text pasted from OUTSIDE the session matches nothing and is
   never fabricated into a quote.
3. **Token budget** — emitted ``quote``/``comment`` strings are char-capped,
   ``limit`` bounds the record count, full context stays on-demand via the
   event ids.

This is the cross-agent, chat-wide generalization of ``plan(feedback)``: that
verb surfaces «plan quote → user comment» pairs, but ONLY for Claude's
interactive plan-approval flow.  ``quotes`` surfaces «any prior message quote →
user comment» pairs for every agent, since it operates on the normalized event
stream + full message text, not on any client-specific quoting markup.

Honesty rules (same as the rest of the package): all agents are equal — any
parser whose user turns carry text participates; a quote whose source is not in
the session (external paste) yields no record, never a guessed one.  v1 sources
are assistant *prose* (the common case — a user quoting what the agent said);
quoting a tool's raw output is a documented future extension.  The emitted
``quote``/``comment`` are taken from the NORMALIZED text (markdown stripped),
so they are readable but not byte-identical to the raw turn — the raw bodies
stay reachable via the event ids.
"""

from __future__ import annotations

import difflib
import re
from typing import Any, List, Optional, Sequence, Tuple

from ai_r.events.model import _normalize_rendered_text, _scoped_messages
from ai_r.events.query import query as _query
from ai_r.parsers import PARSERS, Message, target_agents
from ai_r._quote_records import quote_response

__all__ = [
    "MIN_QUOTE_CHARS",
    "SOURCE_KINDS",
    "find_verbatim_quote",
    "quotes",
]


# --- knobs (deterministic, calibrated) ---------------------------------------
# The shortest verbatim run that counts as a quote.  Below this, a shared run
# is boilerplate (a path, a common phrase) rather than a deliberate quotation.
# Calibrated 2026-07-09 on a real session where a user quoted a 281-char span
# of the agent's summary and commented on it — the one true quote surfaced,
# with no boilerplate false positives at 40.
MIN_QUOTE_CHARS: int = 40

# How many prior assistant turns before a user turn the match scan covers.  A
# quote references content the user recently saw; a bounded window keeps the
# pairwise diff cost linear in the number of user turns.
_LOOKBACK_ASSISTANT_TURNS: int = 60

# The source-kind vocabulary — what the quoted text was taken from.  v1:
# assistant prose only (a user quoting the agent).  ``structured`` (2026-11)
# is the harness's own record of the selection — ZCode DB logs
# ``conversationQuotes`` and Antigravity logs ``@[Quote] is a [Text Block]:``
# blocks on the turn, so those turns skip the verbatim heuristic entirely and
# no source event is invented.  The ``source_kind`` filter validates against
# this set.
SOURCE_KINDS: frozenset[str] = frozenset({"assistant", "structured"})

_DEFAULT_LIMIT = 50
_ADDITIONAL_METADATA_BLOCK_RE = re.compile(
    r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.DOTALL
)


# --- verbatim matching (exposed for tests) -----------------------------------


def find_verbatim_quote(
    user_text: str, source_text: str, min_chars: int = MIN_QUOTE_CHARS
) -> Optional[Tuple[int, str, str]]:
    """The longest verbatim run shared between ``user_text`` and ``source_text``.

    Both sides are normalized (markdown/emphasis stripped, whitespace collapsed
    — :func:`_normalize_rendered_text`) before matching, so a quote survives
    light re-rendering.  Returns ``(size, quote, comment)`` where ``quote`` is
    the shared run and ``comment`` is the user's normalized text with the quote
    elided, or ``None`` when the longest run is below ``min_chars`` (not a
    quote).  Pure :func:`difflib.SequenceMatcher` — deterministic, no guessing.
    """
    nu = _normalize_rendered_text(user_text or "")
    ns = _normalize_rendered_text(source_text or "")
    if len(nu) < min_chars or len(ns) < min_chars:
        return None
    # Every run of at least 2*k-1 characters contains one complete block
    # aligned to a multiple of k. Reject only provably disjoint pairs;
    # SequenceMatcher still decides the longest run and resolves all ties.
    block = (min_chars + 1) // 2
    if block > 0:
        short, long = (nu, ns) if len(nu) <= len(ns) else (ns, nu)
        if not any(short[i:i + block] in long for i in range(0, len(short) - block + 1, block)):
            return None
    matcher = difflib.SequenceMatcher(None, nu, ns, autojunk=False)
    match = matcher.find_longest_match(0, len(nu), 0, len(ns))
    if match.size < min_chars:
        return None
    quote = nu[match.a:match.a + match.size]
    comment = (nu[:match.a] + " … " + nu[match.a + match.size:]).strip()
    return match.size, quote, comment


# --- helpers ------------------------------------------------------------------


def _seq_of(event_id: Optional[str]) -> int:
    try:
        return int(str(event_id).rsplit(":", 1)[-1])
    except (TypeError, ValueError):
        return -1


def _text_at(messages: Sequence[Any], idx: int) -> str:
    if 0 <= idx < len(messages):
        t = getattr(messages[idx], "text", "") or ""
        if isinstance(t, str):
            return t
    return ""


# --- the preset ---------------------------------------------------------------


def quotes(
    *,
    agent: Optional[str] = None,
    session: Optional[Any] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    source_kind: Optional[str] = None,
    limit: int = _DEFAULT_LIMIT,
    noise: str = "include",
    project_dir: Optional[str] = None,
    redact: bool = True,
) -> dict[str, Any]:
    """Find «user quote → user comment» pairs — chat-wide, cross-agent (F5.2).

    Return recorded selections in order with their comments, shared request
    where available and no inferred source event. For plain text, match the
    longest normalized run against preceding assistant turns.

    Args:
        agent: Optional agent filter (``claude``/``codex``/...); ``None`` = all.
        session: Optional session scope — a uuid or a list of uuids (same
            semantics/validation as the ``query`` facet).
        since / until: ISO-8601 bounds (inclusive) on the user turn's ts.
        source_kind: Optional filter — ``"assistant"`` or ``"structured"``
            (:data:`SOURCE_KINDS`).  Unknown values fail loud.
        limit: Max records returned (``0`` = no cap, default ``50``).
            ``count``/``by_source_kind`` reflect the FULL matched set.
        noise / project_dir: Session-level filters forwarded to ``query``.
        redact: ``True`` (default) masks secrets in the emitted
            ``session_title``/``quote``/``comment``/``request`` and adds a ``redactions``
            type→count dict when anything was masked; ``False`` returns raw.

    Returns:
        A dict::

            {
              "quotes": [
                {
                  "id": "<session>:<seq>",       # the user_turn event id
                  "agent", "session_id", "session_title", "ts",
                  "message_index": int,
                  "source_id": "<session>:<seq>" or null,
                  "source_message_index": int or null,
                  "source_kind": "assistant" or "structured",
                  "quote_chars": int,
                  "quote": "<capped>",
                  "comment": "<capped>",
                  "request": "<capped>",           # Codex annotations only
                }, ...
              ],
              "count": N,
              "by_source_kind": {"assistant": N},
              "truncated": bool,
              "redactions": {...},        # only when something was masked
              "diagnostics": {...}        # only when count == 0
            }

        Records are ordered chronologically (ts ascending, undated last).

    Raises:
        ValueError: on invalid arguments (unknown ``source_kind``/``agent``/
            ``noise``, malformed ``session``/``since``/``until``, negative
            ``limit``, non-bool ``redact``).
    """
    if source_kind is not None and source_kind not in SOURCE_KINDS:
        raise ValueError(
            f"source_kind must be one of {sorted(SOURCE_KINDS)}, "
            f"got {source_kind!r}"
        )
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        raise ValueError(
            f"limit must be a non-negative integer, got {limit!r}"
        )
    if not isinstance(redact, bool):
        raise ValueError(f"redact must be a bool, got {redact!r}")

    # --- Step 1: candidates (user turns) + sources (assistant turns) ------
    scanned_sessions: dict[str, Any] = {}
    common: dict[str, Any] = dict(
        agent=agent, session=session, since=since, until=until, limit=0,
        noise=noise, project_dir=project_dir, redact=False,
    )
    user_events = _query(
        type="user_turn", scanned_sessions_out=scanned_sessions if session is None else None,
        **common,
    )
    # since/until bound the USER turn only; sources need the whole session, so
    # the assistant scan drops those two bounds.  Skipped when caller only
    # wants ``source_kind="structured"``.
    if source_kind != "structured":
        asst_common = dict(common)
        asst_common.pop("since"), asst_common.pop("until")
        asst_events = _query(type="assistant_turn", **asst_common)
    else:
        asst_events = []

    titles: dict[tuple[str, str], Optional[str]] = {}
    for agent_label, sessions in scanned_sessions.items():
        for sess in sessions or ():
            titles[agent_label, sess.uuid] = getattr(sess, "title", None)

    parser_by_agent = {
        name.value.lower(): PARSERS[name] for name in target_agents(None)
    }

    # Group both streams by session; assistant turns sorted by seq for the
    # "preceding" scan.
    users_by_session: dict[tuple[str, str], List[dict]] = {}
    for ev in user_events:
        users_by_session.setdefault((ev["agent"], ev["session_id"]), []).append(ev)
    asst_by_session: dict[tuple[str, str], List[dict]] = {}
    for ev in asst_events:
        asst_by_session.setdefault((ev["agent"], ev["session_id"]), []).append(ev)
    for lst in asst_by_session.values():
        lst.sort(key=lambda e: _seq_of(e.get("id")))

    records: List[dict[str, Any]] = []
    for (agent_label, sid), user_list in users_by_session.items():
        parser = parser_by_agent.get(agent_label)
        if parser is None:  # pragma: no cover — agents come from the scan
            continue
        try:
            if session is None:
                messages: Sequence[Message] = parser.read_messages(sid)
            else:
                resolved = parser.read_session(sid)
                titles[agent_label, sid] = resolved.title
                messages = _scoped_messages(agent_label.upper(), parser, resolved)
        except (FileNotFoundError, ValueError, OSError):
            continue
        sources = asst_by_session.get((agent_label, sid), [])
        for uev in user_list:
            u_seq = _seq_of(uev.get("id"))
            u_idx = uev.get("message_index", -1)
            if not isinstance(u_idx, int):
                continue
            user_text = _text_at(messages, u_idx)
            # Structured quotes (ZCode ``conversationQuotes`` / Antigravity
            # ``@[Quote]``): the harness itself recorded the user's annotated
            # selections on the turn — they take PRIORITY over the heuristic
            # and no source event is guessed.  Turns without the signal fall
            # through to the verbatim matching below, unchanged.
            msg_obj = messages[u_idx] if 0 <= u_idx < len(messages) else None
            extra = getattr(msg_obj, "extra", None) or {}
            structured = extra.get("conversation_quotes")
            request = extra.get("annotation_request")
            if isinstance(structured, list) and structured:
                valid_structured = [
                    sq for sq in structured
                    if isinstance(sq, dict)
                    and isinstance(sq.get("text"), str)
                    and (sq.get("text") or (isinstance(request, str) and sq.get("comment")))
                ]
                if valid_structured:
                    if source_kind == "assistant":
                        # Structured quotes take priority over the verbatim
                        # heuristic and must not be reclassified as "assistant".
                        continue
                    for sq in valid_structured:
                        quote_text = sq["text"]
                        comment = sq.get("comment")
                        records.append({
                            "id": uev.get("id"),
                            "agent": uev.get("agent"),
                            "session_id": sid,
                            "session_title": titles.get((agent_label, sid)),
                            "ts": uev.get("ts"),
                            "message_index": u_idx,
                            "source_id": None,
                            "source_message_index": None,
                            "source_kind": "structured",
                            "quote_chars": len(quote_text),
                            "quote": None,
                            "comment": None,
                            "_raw_quote": quote_text,
                            "_raw_comment": (
                                comment if isinstance(comment, str) else ""
                            ),
                        })
                        if isinstance(request, str):
                            records[-1]["request"] = request
                    continue
                # Non-empty ``conversationQuotes`` where EVERY record was
                # invalid (no usable ``text``) — fall through to the
                # heuristic rather than dropping the turn entirely.
            if source_kind == "structured":
                continue
            user_text = _ADDITIONAL_METADATA_BLOCK_RE.sub("", user_text)
            if len(user_text) < MIN_QUOTE_CHARS:
                continue
            # Preceding assistant turns, nearest first, within the window.
            prior = [a for a in sources if _seq_of(a.get("id")) < u_seq]
            best: Optional[Tuple[int, str, str, dict]] = None
            for aev in reversed(prior[-_LOOKBACK_ASSISTANT_TURNS:]):
                a_idx = aev.get("message_index", -1)
                if not isinstance(a_idx, int):
                    continue
                found = find_verbatim_quote(user_text, _text_at(messages, a_idx))
                if found is None:
                    continue
                size, quote, comment = found
                if best is None or size > best[0]:
                    best = (size, quote, comment, aev)
            if best is None:
                continue
            size, quote, comment, aev = best
            records.append({
                "id": uev.get("id"),
                "agent": uev.get("agent"),
                "session_id": sid,
                "session_title": titles.get((agent_label, sid)),
                "ts": uev.get("ts"),
                "message_index": u_idx,
                "source_id": aev.get("id"),
                "source_message_index": aev.get("message_index"),
                "source_kind": "assistant",
                "quote_chars": size,
                # Placeholders — redacted + capped at emission, only for the
                # records that survive the limit slice.
                "quote": None,
                "comment": None,
                "_raw_quote": quote,
                "_raw_comment": comment,
            })

    response = quote_response(records, limit, redact)
    if not response["count"]:
        from ai_r.diagnostics import empty_result_diagnostics

        response["diagnostics"] = empty_result_diagnostics(
            agent=agent,
            since=since,
            until=until,
            filters={
                "session": session,
                "source_kind": source_kind,
                "noise": None if noise == "include" else noise,
                "project_dir": project_dir,
            },
            scanned_sessions=scanned_sessions,
            redact_active=redact,
            scoped=session is not None,
        )
    return response
