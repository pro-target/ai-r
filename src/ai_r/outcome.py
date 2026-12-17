"""Session outcome classification (F2.3).

Answers "did this session end well?" from two *cheap, honest* signals and
returns ``"unknown"`` when neither is present — the status is never guessed:

1. **Tool-call error rate** — the share of tool results the agent itself
   flagged as failed.  The flag is a *real* source signal for Claude
   (``tool_result.is_error``), Pi (``isError``), OpenCode/ZCode (``state.status == "error"``),
   and Antigravity (v1.5+ ``MODEL/GENERIC`` status/error in
   ``transcript_full.jsonl`` / ``conversations/<uuid>.db``; legacy
   ``overview.txt`` sessions carry no tool results); Codex runtime headers
   give partial evidence, so its ``tool_errors`` /
   ``error_rate`` are ``None`` (absence is honest, mirrors
   ``find_tool_calls.is_error_reliable``).
2. **User-verdict dictionary** — bilingual (ru + en) success/failure
   markers matched against the *tail user turns* (the user's own closing
   words).  Only user text is scanned — assistant self-reports ("Готово,
   всё зелёное") are systematically optimistic and are never trusted.

Dictionary provenance: seeded from the web-harvested reference
(``_docs/reference-6c18b957/cass_memory/src/outcome.ts`` —
POSITIVE/NEGATIVE_PATTERNS) and **calibrated against this host's real
history** (audit 2026-07-04, 107 Claude + 48 OpenCode sessions):

* real tail turns are Russian → the dictionary is ru-first with the
  reference's English patterns kept;
* «повтори» was *dropped* from the negative set: in real history it
  overwhelmingly means "I interrupted by accident, run it again", not a
  failure verdict;
* error-rate thresholds: the audited corpus has median error rate
  0.09 (Claude) / 0.02 (OpenCode) and p90 ≈ 0.22 / 0.08, so
  ``rate >= 0.5`` is far outside normal noise; requiring ``>= 4``
  results stops a 1-error-of-2-calls micro-session from flipping.

Decision table (each contributing reason is spelled out in ``signals``)::

    user verdict  errors dominant   status
    ------------  ---------------   ---------
    negative      (any)             failure
    positive      no                success
    positive      yes               mixed
    neutral       yes               failure
    neutral       no                unknown

The emitted dict contains only ai-r-authored strings and dictionary
marker labels — never raw session text — so it needs no redaction pass.
"""

from __future__ import annotations

import re
from typing import Any, Optional, Sequence

from ai_r.parsers.models import AgentName, Message

__all__ = [
    "ERROR_FLAG_RELIABLE_AGENTS",
    "session_outcome",
]


# Agents whose parsers surface a *real* per-result error flag (see
# ``parsers/models.py`` → ``Message.tool_result.is_error``).  Shared SSOT
# imported by ``find_tool_calls`` for ``is_error_reliable``.
ERROR_FLAG_RELIABLE_AGENTS: frozenset[AgentName] = frozenset(
    {
        AgentName.CLAUDE,
        AgentName.OPENCODE,
        AgentName.ZCODE,
        AgentName.PI,
        AgentName.ANTIGRAVITY,
    }
)

# How many closing *human* user turns the verdict dictionary scans.  The
# reference scans the transcript tail; the last few user turns are the
# purest equivalent (the user's reaction to the final state).
_TAIL_USER_TURNS = 3

# Calibrated error-rate thresholds (see module docstring).
_MIN_RESULTS_FOR_ERROR_SIGNAL = 4
_ERROR_RATE_DOMINANT = 0.5

# User-turn texts that are not human speech: XML-ish tool wrappers
# (``<command-name>``, ``<system-reminder>``), harness placeholders
# (``[Request interrupted by user]``) and the IDE caveat preamble.
_NON_HUMAN_PREFIXES = ("<", "[", "Caveat:")

# Harness wrapper markers that identify a non-human turn ANYWHERE in the
# text, not only at position 0: real Claude Code user records prepend the
# caveat / a timestamp / concatenated content blocks before the wrapper, so
# a prefix check alone lets a ``<local-command-stdout>`` dump (full of words
# like "error"/"failed") pass as a human verdict and flip the outcome.
_NON_HUMAN_MARKERS = (
    "<local-command-",
    "<task-notification>",
    "<command-name>",
    # ZCode harness insertion (system-reminder style, mid-conversation):
    # a TodoWrite nudge, never the user's own words.
    "The TodoWrite tool hasn't been used recently",
)

# A "user turn" longer than this is pasted/injected content (a log, a diff,
# a whole document), not the user's own closing words — a human verdict is
# a short reaction.  Such turns are skipped entirely: they neither occupy a
# tail slot nor contribute markers.
_MAX_HUMAN_TEXT_CHARS = 10_000


def _marker(label: str, pattern: str) -> tuple[str, "re.Pattern[str]"]:
    return label, re.compile(pattern, re.IGNORECASE)


# Success markers.  Labels (not the matched raw text) are what the result
# carries, so the output stays free of session content.
_POSITIVE_MARKERS: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    # -- Russian (calibrated on real host history) --
    _marker("работает", r"\bзаработал[оа]?\b|\bработает\b|\bсработало\b"),
    _marker("готово", r"\bготово\b"),
    _marker("отлично", r"\bотлично\b|\bсупер\b|\bкласс\b|\bогонь\b|\bидеально\b"),
    _marker("спасибо", r"\bспасибо\b|\bблагодарю\b"),
    _marker("ок", r"\bок\b|\bокей\b"),
    _marker("молодец", r"\bмолодец\b|\bкрасава\b"),
    _marker("всё чисто/верно", r"вс[её] чисто|вс[её] верно|вс[её] ок"),
    # -- English (from the cass_memory reference dictionary) --
    _marker("that worked", r"that worked|it works\b|works now"),
    _marker("perfect", r"\bperfect\b"),
    _marker("thanks", r"\bthanks\b|\bthank you\b"),
    _marker("great", r"\bgreat\b"),
    _marker("solved", r"\bsolved\b"),
    _marker("lgtm", r"\blgtm\b|looks good"),
    _marker("nice work", r"nice work|well done"),
    _marker("ship it", r"\bship it\b"),
)

# Failure markers.
_NEGATIVE_MARKERS: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    # -- Russian (calibrated on real host history) --
    _marker(
        "не работает",
        r"не работает|не заработало|не сработало|перестало работать",
    ),
    _marker("сломано", r"\bсломал(ось|ась|о|а)?\b|\bполомал"),
    _marker("откати", r"\bоткати(ть)?\b|верни как было"),
    _marker(
        "неправильно",
        r"\bневерно\b|\bнеправильно\b|не то сделал|вс[её] не так",
    ),
    _marker("переделай", r"\bпеределай\b|начни заново|начать заново"),
    _marker(
        "не помогло",
        r"не помогло|стало хуже|та же ошибка|опять ошибка|снова ошибка",
    ),
    _marker("негатив-лексика", r"говн|хуйн|херн|фигн|ерунд|\bчушь\b|\bбред\b"),
    _marker("косяк", r"\bкосяк"),
    # -- English (from the cass_memory reference dictionary) --
    _marker(
        "doesn't work",
        r"doesn'?t work|does not work|not working|still (fails|failing|broken)",
    ),
    _marker("broke", r"\bbroke\b|\bbroken\b"),
    _marker("wrong", r"\bwrong\b"),
    _marker("not what i wanted", r"not what i (wanted|asked)"),
    _marker("try again", r"\btry again\b"),
    _marker("undo/revert", r"\bundo\b|\brevert\b|roll ?back|start over"),
)


# Tail-exchange patterns (SP-1, calibrated on ses_04deb587). A late user
# scope-question + an adjacent agent admission of non-achievement is a
# strong signal that the originally-promised priority was *not* met, even
# if a positive marker ("ок") appears earlier in the dialog. Without this
# signal the classifier reported ``success``, masking the unfinished
# priority and misleading the next session/auditor.
#
# Patterns are intentionally narrow: a generic "что?" mid-dialog or a
# benign "частично" in a progress update must NOT trip the exchange — the
# pair (user-prompted scope check + agent admission) is what makes it a
# retreat from the originally-promised scope.

# How many trailing messages to scan for the (user, assistant) pair.
_TAIL_EXCHANGE_WINDOW = 10

# User-side scope-question patterns. The user is *checking* whether the
# promised scope was delivered — phrased as a question or status request.
_SCOPE_QUESTION_MARKERS: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    # -- Russian --
    _marker(
        "scope-closed-ru",
        r"закрыт\w* ли|что закрыт|главное закрыт|цели закрыт"
        r"|закрыт\w* .* (цели|цель|задач|хвост)"
        r"|(главные|все|какие) (цели|задачи|хвосты) закрыт\w*",
    ),
    _marker(
        "scope-achieved-ru",
        r"что достигнут|цель достигнут|приоритет выполнен"
        r"|главн\w* цель\w*|достигнут\w* ли",
    ),
    _marker("scope-status-ru", r"каков статус|какой статус|что по итогу"),
    # Narrow on purpose: a bare "итог" is a common connector; only the
    # explicit question forms prompt a scope-check answer.
    _marker("scope-summary-ru", r"что в итоге|какой итог|итог\?"),
    # -- English --
    _marker(
        "scope-closed-en",
        r"are (they|the|all|these) .* closed|is it (done|closed)|what's done",
    ),
    _marker(
        "scope-achieved-en",
        r"did we (achieve|finish|complete)|goals? (achieved|met|closed)",
    ),
    _marker("scope-summary-en", r"summary of|what was accomplished"),
)

# Agent-side admission of non-achievement. The agent concedes that the
# promised scope was NOT met (not a benign progress update).
_ADMISSION_MARKERS: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    # -- Russian --
    _marker("not-closed-ru", r"не закрыт|не закрыла|не закрыло"),
    _marker("not-achieved-ru", r"не достиг|не выполнен|не успел|не получилось"),
    # Narrow on purpose: bare "частично" is benign progress; require a
    # scope-qualifier (mirrors the English `partially (done|closed)` form).
    _marker(
        "partial-ru",
        r"частично (закрыт|выполнен|сделан|готов)"
        r"|только \d+ из|0 из \d+|0 полностью",
    ),
    # -- English --
    _marker(
        "not-closed-en",
        r"not (closed|done|reached|achieved|finished|completed)",
    ),
    _marker("partial-en", r"only \d+ of|0 of \d+|0 fully|partially (done|closed)"),
)


_USER_REQUEST_RE = re.compile(
    r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL
)


def _unwrap_user_request(text: str) -> str:
    """Extract inner human speech from Antigravity ``<USER_REQUEST>`` wrappers."""
    stripped = text.lstrip()
    if stripped.startswith("<USER_REQUEST>"):
        match = _USER_REQUEST_RE.search(stripped)
        if match:
            return match.group(1).strip()
    return text


def _is_human_text(text: str) -> bool:
    """Whether a stripped user-turn text reads as the user's own words.

    Rejected as non-human (each is skipped entirely — it neither occupies
    a tail slot nor contributes verdict markers):

    * a tool wrapper / harness placeholder / IDE caveat *prefix*
      (:data:`_NON_HUMAN_PREFIXES`);
    * a harness wrapper marker anywhere in the text
      (:data:`_NON_HUMAN_MARKERS`) — wrappers are not always at char 0;
    * text over :data:`_MAX_HUMAN_TEXT_CHARS` — a paste/injection, not a
      closing human verdict.
    """
    candidate = _unwrap_user_request(text)
    if not candidate or candidate.startswith(_NON_HUMAN_PREFIXES):
        return False
    if len(candidate) > _MAX_HUMAN_TEXT_CHARS:
        return False
    return not any(marker in candidate for marker in _NON_HUMAN_MARKERS)


def _is_agent_runtime_turn(msg: Message) -> bool:
    """Whether ``msg`` is a synthetic harness/runtime turn (e.g. compact summary)."""
    extra = msg.extra if isinstance(msg.extra, dict) else {}
    semantics = extra.get("semantics")
    return isinstance(semantics, dict) and semantics.get("origin") in ("agent_runtime", "system")


def _tail_user_texts(messages: Sequence[Message]) -> list[str]:
    """The last :data:`_TAIL_USER_TURNS` *human* user-turn texts.

    Human = ``role == "user"`` with non-empty text that passes
    :func:`_is_human_text` (not a tool wrapper / harness placeholder /
    over-long paste) and is not an ``agent_runtime`` turn.  Tool-result-only
    user records (Claude embeds results in user records) have empty ``text``
    and drop out naturally.
    """
    texts: list[str] = []
    for msg in messages:
        if msg.role != "user" or _is_agent_runtime_turn(msg):
            continue
        text = (msg.text or "").strip()
        if not _is_human_text(text):
            continue
        texts.append(_unwrap_user_request(text))
    return texts[-_TAIL_USER_TURNS:]


def _match_markers(
    texts: Sequence[str],
    markers: Sequence[tuple[str, "re.Pattern[str]"]],
) -> list[str]:
    """Labels of every marker that fires in at least one text (dict order)."""
    joined = "\n".join(texts)
    return [label for label, pattern in markers if pattern.search(joined)]


def _detect_tail_exchange(
    messages: Sequence[Message],
) -> tuple[list[str], list[str]] | None:
    """Find a tail-exchange pair: a *human* user scope-question followed
    (within :data:`_TAIL_EXCHANGE_WINDOW`) by an adjacent assistant turn
    carrying an admission of non-achievement.

    The pair pattern (user-prompted scope check + agent admission) is what
    distinguishes a real retreat from the originally-promised scope from a
    benign progress update or a mid-dialog question. Returns
    ``(scope_question_labels, admission_labels)`` if a pair is found,
    else ``None``.
    """
    if len(messages) < 2:
        return None
    tail = list(messages[-_TAIL_EXCHANGE_WINDOW:])

    user_indices = [
        i
        for i, msg in enumerate(tail)
        if msg.role == "user"
        and not _is_agent_runtime_turn(msg)
        and _is_human_text((msg.text or "").strip())
    ]
    if not user_indices:
        return None
    asst_indices = [
        i for i, msg in enumerate(tail) if msg.role == "assistant" and (msg.text or "").strip()
    ]
    if not asst_indices:
        return None

    for ui in user_indices:
        user_text = _unwrap_user_request(tail[ui].text or "")
        sq_hits = [
            label
            for label, pat in _SCOPE_QUESTION_MARKERS
            if pat.search(user_text)
        ]
        if not sq_hits:
            continue
        # The next assistant turn after this user turn answers the question.
        next_asst = next((ai for ai in asst_indices if ai > ui), None)
        if next_asst is None:
            continue
        asst_text = tail[next_asst].text or ""
        adm_hits = [
            label for label, pat in _ADMISSION_MARKERS if pat.search(asst_text)
        ]
        if adm_hits:
            return sq_hits, adm_hits
    return None


def session_outcome(
    messages: Sequence[Message],
    agent: Optional[AgentName],
) -> dict[str, Any]:
    """Classify the outcome of a session from its parsed messages.

    Args:
        messages: The session's full structured message list
            (``parsers.<agent>.read_messages`` output).
        agent: The owning agent — decides whether the tool-result error
            flag is a real source signal (:data:`ERROR_FLAG_RELIABLE_AGENTS`)
            or best-effort noise that must be reported as ``None``.

    Returns:
        A dict::

            {
              "status": "success" | "failure" | "mixed" | "unknown",
              "signals": [<human-readable reason>, ...],   # empty <=> unknown
              "user_verdict": "positive" | "negative" | "neutral",
              "markers": {"positive": [<label>...], "negative": [...]},
              "tool_results": <int>,          # counted for every agent
              "tool_errors": <int> | None,    # None when flag unreliable
              "error_rate": <float> | None,   # errors / results, 4 digits
              "error_rate_reliable": <bool>,
            }

        Contains only ai-r-authored strings / dictionary labels — no raw
        session text — so it is safe to emit without a redaction pass.
    """
    reliable = agent in ERROR_FLAG_RELIABLE_AGENTS

    n_results = 0
    n_errors = 0
    for msg in messages:
        for result in msg.tool_result or ():
            n_results += 1
            if result.get("is_error"):
                n_errors += 1

    error_rate: Optional[float] = None
    tool_errors: Optional[int] = None
    if reliable:
        tool_errors = n_errors
        if n_results:
            error_rate = round(n_errors / n_results, 4)

    errors_dominant = (
        reliable
        and n_results >= _MIN_RESULTS_FOR_ERROR_SIGNAL
        and error_rate is not None
        and error_rate >= _ERROR_RATE_DOMINANT
    )

    tail = _tail_user_texts(messages)
    positive = _match_markers(tail, _POSITIVE_MARKERS)
    negative = _match_markers(tail, _NEGATIVE_MARKERS)
    if len(positive) > len(negative):
        verdict = "positive"
    elif len(negative) > len(positive):
        verdict = "negative"
    else:
        verdict = "neutral"

    signals: list[str] = []
    if verdict != "neutral":
        winning = positive if verdict == "positive" else negative
        signals.append(
            f"user verdict: {verdict} "
            f"(markers in last {_TAIL_USER_TURNS} user turns: "
            f"{', '.join(winning)})"
        )
    if errors_dominant:
        signals.append(
            f"tool error rate {error_rate:.2f} ({n_errors}/{n_results}) "
            f">= {_ERROR_RATE_DOMINANT} across >= "
            f"{_MIN_RESULTS_FOR_ERROR_SIGNAL} tool results"
        )

    if verdict == "negative":
        status = "failure"
    elif verdict == "positive":
        status = "mixed" if errors_dominant else "success"
    elif errors_dominant:
        status = "failure"
    else:
        status = "unknown"

    # Tail-exchange (SP-1): a late user scope-question answered by an agent
    # admission of non-achievement downgrades ``success`` / ``unknown`` to
    # ``mixed`` (never overrides an already-failure verdict). Calibrated on
    # real history (ses_04deb587) where a positive "ок" coexisted with a
    # final exchange in which the agent admitted the primary goal was not
    # closed — without this signal the classifier masked the unfinished
    # priority.
    tail_exchange = _detect_tail_exchange(messages)
    if tail_exchange is not None:
        sq_labels, adm_labels = tail_exchange
        if status != "failure":
            status = "mixed"
        signals.append(
            f"tail-exchange: user scope-question "
            f"({', '.join(sq_labels)}) answered by agent admission "
            f"({', '.join(adm_labels)})"
        )

    return {
        "status": status,
        "signals": signals,
        "user_verdict": verdict,
        "markers": {"positive": positive, "negative": negative},
        "tool_results": n_results,
        "tool_errors": tool_errors,
        "error_rate": error_rate,
        "error_rate_reliable": reliable,
    }
