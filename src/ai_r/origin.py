"""Classify user-role records using source metadata and harness markers."""
from __future__ import annotations

import re

from ai_r.parsers._common import is_workspace_rules
from ai_r.parsers.models import Message

ORIGIN_VALUES = frozenset({"human", "harness", "ambiguous"})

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


_USER_REQUEST_RE = re.compile(
    r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL
)


def unwrap_user_request(text: str) -> str:
    """Extract inner human speech from Antigravity ``<USER_REQUEST>`` wrappers."""
    stripped = text.lstrip()
    if stripped.startswith("<USER_REQUEST>"):
        match = _USER_REQUEST_RE.search(stripped)
        if match:
            return match.group(1).strip()
    return text


def _legacy_workspace_context(text: str) -> bool:
    """Older Codex rollouts joined pathless rules and environment into one turn."""
    if not text.startswith("# AGENTS.md instructions\n\n<INSTRUCTIONS>"):
        return False
    _, end, tail = text.partition("</INSTRUCTIONS>")
    tail = tail.strip()
    return bool(end) and (
        not tail or (
            tail.startswith("<environment_context>")
            and tail.endswith("</environment_context>")
        )
    )


def is_verdict_text(text: str) -> bool:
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
    candidate = unwrap_user_request(text)
    if (not candidate or candidate.startswith(_NON_HUMAN_PREFIXES)
            or is_workspace_rules(candidate) or _legacy_workspace_context(candidate)):
        return False
    if len(candidate) > _MAX_HUMAN_TEXT_CHARS:
        return False
    return not any(marker in candidate for marker in _NON_HUMAN_MARKERS)


def classify_origin(msg: Message) -> str:
    """Return provenance for a user-role message. Plain text is a fallback."""
    raw = getattr(msg, "extra", None)
    extra = raw if isinstance(raw, dict) else {}
    signals = set()
    source = extra.get("origin")
    if isinstance(source, str) and source in ORIGIN_VALUES:
        signals.add(source)
    kind = extra.get("claude_origin_kind")
    if kind == "human":
        signals.add("human")
    elif isinstance(kind, str) and kind:
        signals.add("harness" if kind in (
            "task-notification", "system", "hook", "hook-context", "local-command",
        ) else "ambiguous")
    semantics = extra.get("semantics")
    if isinstance(semantics, dict):
        value = {"real_user": "human", "agent_runtime": "harness", "system": "harness"}.get(
            str(semantics.get("origin"))
        )
        if "origin" in semantics:
            signals.add(value or "ambiguous")
    if len(signals) > 1 or "ambiguous" in signals:
        return "ambiguous"
    if "harness" in signals:
        return "harness"
    text = unwrap_user_request((msg.text or "").strip())
    marked = text.startswith(("<system-reminder", "<environment_context", "<codex_delegation",
                              "[Request interrupted", "Caveat:")) or any(
        marker in text for marker in _NON_HUMAN_MARKERS
    )
    if marked:
        return "ambiguous" if "human" in signals else "harness"
    # Length and punctuation alone cannot override recorded human provenance.
    if "human" in signals or is_verdict_text(text):
        return "human"
    return "ambiguous"
