"""Shared helpers for the session parsers.

Several per-agent parser modules (``codex``, ``claude``, ``pi``,
``antigravity``) historically carried byte-for-byte copies of a handful
of small utilities.  This module is the single source of truth for the
ones whose behaviour is genuinely identical across parsers; each parser
re-imports the name it needs so module-level references and test
monkeypatches (e.g. ``codex._is_valid_uuid``) keep working unchanged.

Only behaviourally identical helpers live here.  Parser-specific
variants (e.g. Pi's ``_parse_iso_timestamp`` that also accepts non-str
input, or Claude's ``_normalise_title`` that does not coerce
whitespace-only input to ``"Untitled"``) intentionally stay in their
own modules.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import threading
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, List, Mapping, Optional, Sequence, Tuple

from ..redact import truncate_title
from .models import Message, Session


def is_workspace_rules(text: str) -> bool:
    """Match a complete workspace instruction block without a trailing request."""
    return (
        text.startswith("# AGENTS.md instructions for ")
        and "<INSTRUCTIONS>" in text
        and text.rstrip().endswith("</INSTRUCTIONS>")
    )


# --- JSONL reading caps -------------------------------------------------
#
# Every per-agent parser reads newline-delimited JSON (one record per
# line).  A single pathological file must not be able to exhaust memory:
# a .jsonl with no newlines would otherwise be slurped whole by
# ``for line in fh``.  These caps bound both a single line and the
# cumulative bytes read.  They are exposed as module constants so the
# streaming/event layer (a later refactor) can align on the same limits.

# Largest single line (bytes, measured on the decoded text) we will
# hand to ``json.loads``.  A line longer than this is SKIPPED whole — we
# do not truncate, because a truncated JSON object is not valid JSON and
# would only ever raise ``json.loads`` failure; skipping is the same
# observable outcome without the wasted parse.  16 MiB comfortably fits
# any legitimate transcript record (large tool outputs included) while
# refusing a runaway newline-free blob.
MAX_JSONL_LINE_BYTES = 16 * 1024 * 1024

# Largest cumulative decoded size we will read from one file before
# stopping iteration.  Generous (1 GiB) — real session files are orders
# of magnitude smaller; this only trips on corruption/abuse.
MAX_JSONL_TOTAL_BYTES = 1024 * 1024 * 1024


@dataclasses.dataclass
class _JsonlDiagnostics:
    malformed: int = 0
    non_object: int = 0
    oversized: int = 0
    total_limit: bool = False

    def report(self) -> None:
        if self.malformed or self.non_object or self.oversized or self.total_limit:
            logging.getLogger(__name__).warning(
                "JSONL read incomplete: malformed=%d non_object=%d oversized=%d total_limit=%s",
                self.malformed, self.non_object, self.oversized, self.total_limit,
            )


def iter_jsonl_records(
    path: Path,
    *,
    max_line_bytes: int = MAX_JSONL_LINE_BYTES,
    max_total_bytes: int = MAX_JSONL_TOTAL_BYTES,
    errors: str = "replace",
) -> Iterator[dict]:
    """Yield each valid ``dict`` record from a JSONL file, guarded.

    This is the single source of truth for the read loop every parser
    historically copied: ``strip → skip blank → json.loads → skip on
    failure → skip non-dict``.  Two hardening properties over the old
    hand-rolled loops:

    * **Bounded per line.** The file is read in chunks and split on
      ``\\n`` so a single newline-free multi-gigabyte file cannot be
      slurped into memory.  Any line whose decoded length exceeds
      ``max_line_bytes`` is skipped whole (a truncated JSON object is
      not valid JSON, so truncating would only ever fail to parse).

    * **Encoding-tolerant.** Opened with ``errors="replace"`` so a stray
      non-UTF-8 byte yields a replacement character rather than raising
      ``UnicodeDecodeError`` and making the whole session vanish.

    * **Nesting-tolerant.** A line whose JSON nests deeper than the
      interpreter's decoder can descend is skipped like any other
      malformed line (see :func:`_parse_jsonl_line_str`).

    Reading stops once ``max_total_bytes`` of decoded text has been
    consumed.  ``OSError`` while reading is swallowed (iteration simply
    ends) so callers keep whatever they collected — matching the prior
    per-parser ``except OSError`` behaviour.
    """
    stats = _JsonlDiagnostics()
    try:
        with path.open("r", encoding="utf-8", errors=errors) as fh:
            remaining = max(0, max_total_bytes)
            pending = ""
            over_long = False  # current physical line already exceeded cap
            while True:
                chunk = fh.read(min(1024 * 1024, remaining + 1))
                if not chunk:
                    break
                stats.total_limit = len(chunk) > remaining
                if stats.total_limit:
                    chunk = chunk[:remaining]
                remaining -= len(chunk)
                pending += chunk
                # Emit every complete line (all but the trailing fragment).
                # Advance a cursor instead of copying the whole suffix per record.
                start = 0
                while True:
                    nl = pending.find("\n", start)
                    if nl == -1:
                        break
                    raw = pending[start:nl]
                    start = nl + 1
                    if over_long:
                        # We already decided this physical line is too
                        # long; discard its tail up to the newline.
                        over_long = False
                        continue
                    yield from _parse_jsonl_line_str(raw, max_line_bytes, stats)
                pending = pending[start:]
                # Bound the still-incomplete fragment. In ``over_long`` state we
                # are discarding everything up to the next newline, so the tail
                # accumulated so far can be dropped now — otherwise a
                # newline-free (or long-tailed) file would let ``pending``
                # regrow chunk-by-chunk all the way to ``max_total_bytes``
                # (~1 GiB), defeating the per-line cap. Otherwise, if the
                # fragment alone already blew the cap, start dropping its line.
                if over_long:
                    pending = ""
                elif len(pending) > max_line_bytes:
                    stats.oversized += 1
                    over_long = True
                    pending = ""
                if stats.total_limit:
                    break
            # Flush any final line without a trailing newline.
            if pending and not over_long and not stats.total_limit:
                yield from _parse_jsonl_line_str(pending, max_line_bytes, stats)
    except OSError:
        return
    finally:
        stats.report()


def _parse_jsonl_line_str(raw: str, max_line_bytes: int, stats: _JsonlDiagnostics) -> Iterator[dict]:
    """Parse one physical JSONL line into at most one ``dict`` record."""
    if len(raw) > max_line_bytes:
        stats.oversized += 1
        return
    line = raw.strip()
    if not line:
        return
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        # ValueError is the base of json.JSONDecodeError; also covers the
        # rare non-decode ValueError from json.loads.  RecursionError is
        # what the decoder raises on a pathologically nested blob (CPython
        # <= 3.13: the recursion limit at ~1k levels; 3.14: the C-stack
        # guard) — a corrupt/hostile line, so it is SKIPPED like any other
        # unparseable one instead of killing the whole scan.
        stats.malformed += 1
        return
    if isinstance(record, dict):
        yield record
    else:
        stats.non_object += 1


# Maximum number of characters retained in a normalised session title.
_TITLE_MAX_LEN = 100

# Join token for multi-select answers (one chosen option per element).
_QA_ANSWER_JOIN = " | "

# Matches one ``"question"="answer"`` pair inside the human-readable result
# string emitted by Claude (``Your questions have been answered: ...``) and
# OpenCode (``User has answered your questions: ...``).  Both quote the
# question and answer; answers may themselves contain escaped quotes and
# newlines, so the answer group is non-greedy and we anchor on the closing
# quote that precedes ``,`` / ``.`` / end-of-string.
_QA_PAIR_RE = re.compile(
    r'"(?P<q>(?:[^"\\]|\\.)*)"\s*=\s*"(?P<a>(?:[^"\\]|\\.)*)"',
    re.DOTALL,
)


def _qa_options_from_question(question: dict) -> Tuple[str, ...]:
    """Return the offered option labels for one structured question.

    Accepts the shared interactive-question shape used by Claude
    (``AskUserQuestion``), Codex (``request_user_input``) and OpenCode
    (``question``): ``{"question": str, "options": [{"label": str,
    "description": str}, ...]}``.  Plain-string options are tolerated.
    Returns an empty tuple when no usable labels are present.
    """
    if not isinstance(question, dict):
        return ()
    raw_options = question.get("options")
    if not isinstance(raw_options, list):
        return ()
    labels: List[str] = []
    for opt in raw_options:
        if isinstance(opt, dict):
            label = opt.get("label")
            if isinstance(label, str) and label:
                labels.append(label)
        elif isinstance(opt, str) and opt:
            labels.append(opt)
    return tuple(labels)


def _qa_pairs_from_result_text(text: object) -> List[Tuple[str, str]]:
    """Extract ``(question, answer)`` pairs from a result-string answer blob.

    Claude and OpenCode both serialise the user's choice into a single
    human-readable string of ``"question"="answer"`` pairs.  This is the
    *only* place Claude records the answer text, so parsing it is the
    canonical way to recover the question→answer pairing for Claude.

    Returns an empty list when ``text`` is not a string or contains no
    recognisable pair.  Backslash escapes (``\\"``, ``\\n``) produced by
    JSON-style quoting are unescaped in the captured groups.
    """
    if not isinstance(text, str) or not text:
        return []

    def _unescape(s: str) -> str:
        return s.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")

    pairs: List[Tuple[str, str]] = []
    for match in _QA_PAIR_RE.finditer(text):
        q = _unescape(match.group("q")).strip()
        a = _unescape(match.group("a")).strip()
        if q or a:
            pairs.append((q, a))
    return pairs


def _qa_from_codex(questions: object, answers_obj: object) -> List[dict]:
    """Build ``qa`` entries from a Codex ``request_user_input`` exchange.

    Codex stores the call arguments as ``{"questions": [{"id", "header",
    "question", "options": [...]}]}`` and the answer output as
    ``{"answers": {"<question-id>": {"answers": ["<label>", ...]}}}``.
    Answers are keyed by the question ``id``; a question with no entry
    (the user skipped/dismissed) yields an empty ``answer`` string but is
    still surfaced so the question itself is not lost.

    Returns an empty list when ``questions`` is not a usable list.
    """
    if not isinstance(questions, list):
        return []
    answers_map: dict = {}
    if isinstance(answers_obj, dict):
        inner = answers_obj.get("answers")
        if isinstance(inner, dict):
            answers_map = inner
    out: List[dict] = []
    for q in questions:
        if not isinstance(q, dict):
            continue
        q_text = q.get("question")
        if not isinstance(q_text, str):
            continue
        options = _qa_options_from_question(q)
        qid = q.get("id")
        chosen: List[str] = []
        if isinstance(qid, str):
            ans_entry = answers_map.get(qid)
            if isinstance(ans_entry, dict):
                raw = ans_entry.get("answers")
                if isinstance(raw, list):
                    chosen = [str(a) for a in raw if isinstance(a, (str, int, float))]
        out.append(_qa_entry(q_text.strip(), options, _QA_ANSWER_JOIN.join(chosen)))
    return out


def _qa_from_structured_answers(
    questions: object, answers: object
) -> List[dict]:
    """Build ``qa`` entries from a parallel-array answer structure.

    OpenCode's ``question`` tool stores the offered questions as
    ``state.input.questions`` and the chosen answers as
    ``state.metadata.answers`` — a list parallel to ``questions`` where
    each element is itself a list of chosen labels (multi-select yields
    more than one).  Pairs them positionally.

    Returns an empty list when ``questions`` is not a usable list.
    """
    if not isinstance(questions, list):
        return []
    answer_list = answers if isinstance(answers, list) else []
    out: List[dict] = []
    for idx, q in enumerate(questions):
        if not isinstance(q, dict):
            continue
        q_text = q.get("question")
        if not isinstance(q_text, str):
            continue
        options = _qa_options_from_question(q)
        chosen: List[str] = []
        if idx < len(answer_list):
            raw = answer_list[idx]
            if isinstance(raw, list):
                chosen = [str(a) for a in raw if isinstance(a, (str, int, float))]
            elif isinstance(raw, (str, int, float)):
                chosen = [str(raw)]
        out.append(_qa_entry(q_text.strip(), options, _QA_ANSWER_JOIN.join(chosen)))
    return out


def _qa_entry(question: str, options: Tuple[str, ...], answer: str) -> dict:
    """Build a single normalised ``qa`` entry dict.

    The schema is the cross-agent contract surfaced on
    :class:`~ai_r.parsers.models.Message.qa`: a question paired with the
    answer the user chose, plus the options that were offered.
    """
    return {"question": question, "options": options, "answer": answer}


def _parse_iso_timestamp(raw: str) -> Optional[datetime]:
    """Parse an ISO 8601 timestamp, always returning a tz-aware datetime.

    Returns ``None`` for empty input, non-strings, and unparseable
    values.  The full string is parsed first (so ``Z``/explicit offsets
    are honoured); a 23-character truncation is the fallback for values
    with trailing noise.  Naive results are pinned to UTC — a naive
    datetime would mix with tz-aware ones (e.g. Desktop-overlay epoch
    dates) and break ``sessions.sort(key=s.date)`` with a ``TypeError``.
    """
    if not raw or not isinstance(raw, str):
        return None
    for candidate in (raw, raw[:23]):
        try:
            parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    return None


def _is_valid_uuid(uuid: str) -> bool:
    """Return ``True`` if ``uuid`` is a safe, path-free session identifier.

    Rejects empty values, non-strings, values with surrounding or
    embedded whitespace, and anything containing a path separator.
    """
    if not uuid or not isinstance(uuid, str):
        return False
    stripped = uuid.strip()
    if not stripped or stripped != uuid:
        return False
    if any(c.isspace() for c in stripped) or "/" in stripped or "\\" in stripped:
        return False
    return True


def _normalise_title(raw: str) -> str:
    """Collapse newlines and truncate to ``_TITLE_MAX_LEN`` chars.

    Whitespace-only (and empty) input collapses to ``"Untitled"``.
    """
    cleaned = raw.replace("\n", " ").replace("\r", " ").strip()
    return truncate_title(cleaned, _TITLE_MAX_LEN) or "Untitled"


def project_dir_matches(candidate: Optional[str], wanted: str) -> bool:
    """Whether a session's ``project_dir`` matches a ``project_dir`` filter.

    Semantics (documented in ``docs/methods.md``): the filter matches a
    session whose ``project_dir`` is the SAME directory or a
    **descendant** of it (path-boundary aware — ``/home/u/dev/ai``
    never matches a ``/home/u/dev/ai-r`` session).  Rationale: "sessions
    of this project" must include sessions started in a subdirectory of
    the project root, while a plain prefix test would leak sibling
    directories that merely share a name prefix.

    A session without a ``project_dir`` signal (``None``/empty) never
    matches — absence of a signal is not a wildcard.  Trailing slashes
    on either side are ignored; no other normalisation (``~``, ``..``,
    symlinks) is applied — both sides are compared as recorded.
    """
    if not candidate:
        return False
    base = wanted.rstrip("/") or "/"
    cand = candidate.rstrip("/") or "/"
    if cand == base:
        return True
    prefix = "/" if base == "/" else base + "/"
    return cand.startswith(prefix)


def _is_orphan_thinking(msg: Message) -> bool:
    """Whether ``msg`` is a pure-reasoning assistant record (a "thinking orphan").

    True only for an assistant message that carries reasoning
    (:attr:`Message.thinking` non-blank) but no narrative and no tool call:
    an empty/whitespace :attr:`Message.text` AND no :attr:`Message.tool_use`.
    Every streaming agent that separates the reasoning stream from the
    answer stream produces these — Claude/Pi as a text-less JSONL record,
    Codex/OpenCode as a text-less ``reasoning`` item — leaving the model's
    thinking stranded on a record ``get_body``/``read_session`` naturally
    drop (no visible content), which is exactly the 97%-empty defect.
    """
    if msg.role != "assistant":
        return False
    if not (msg.thinking or "").strip():
        return False
    if (msg.text or "").strip():
        return False
    return not msg.tool_use


def fold_orphan_thinking(messages: List[Message]) -> List[Message]:
    """Move stranded reasoning onto the answer message it belongs to.

    Cross-agent normalisation for the "read the thinking on demand" defect:
    on real transcripts the model's reasoning is streamed as its OWN
    text-less record, separate from the answer text — so the reasoning is
    lost the moment a projection drops content-less messages
    (``read_session``/``get_body``/``has_thinking`` all saw nothing).

    Each orphan (see :func:`_is_orphan_thinking`) has its ``thinking``
    relocated to the NEAREST FOLLOWING assistant message that carries real
    text, searched only up to the next ``user`` message (a turn boundary —
    reasoning never migrates across turns).  Consecutive orphans accumulate
    in order onto that one target; when the target already has its own
    ``thinking`` the strings are joined with ``"\\n"``.  An orphan with no
    text-bearing assistant before the turn boundary (only tool calls, or
    the session simply ends) is left untouched — an honest tail edge.

    The list is never re-ordered, extended or shortened: only the
    ``thinking`` field moves between two existing messages, so every
    ``message_index`` the event layer and ``get_body`` rely on stays
    aligned.  A drained orphan keeps its slot as a now fully-empty message
    (no text, no thinking, no tool call), which downstream projections drop
    exactly as they already dropped it.  Only ``thinking`` is touched —
    ``tokens``/usage, ``tool_use``, ``user_refs`` and every other field are
    preserved verbatim (the usage-dedup that rides the next survivor is
    unaffected).  Returns the same list object when nothing folds.
    """
    # 1. Resolve each orphan to its fold target: the nearest following
    #    text-bearing assistant, stopping at the next user turn boundary.
    #    ``pending`` accumulates orphans awaiting a target in encounter
    #    order; a user message discards any that never found one (tail edge).
    folded_into: dict[int, List[str]] = {}
    drained: set[int] = set()
    pending: List[int] = []
    for idx, msg in enumerate(messages):
        role = msg.role
        if role == "user":
            pending.clear()
            continue
        if role != "assistant":
            continue
        if _is_orphan_thinking(msg):
            pending.append(idx)
            continue
        if pending and (msg.text or "").strip():
            bucket = folded_into.setdefault(idx, [])
            for orphan_idx in pending:
                bucket.append(messages[orphan_idx].thinking)
                drained.add(orphan_idx)
            pending.clear()

    if not drained:
        return messages

    # 2. Apply: drained orphans lose their thinking; targets gain it (their
    #    own thinking, if any, stays first).  Frozen dataclass → ``replace``.
    out: List[Message] = []
    for idx, msg in enumerate(messages):
        if idx in drained:
            out.append(dataclasses.replace(msg, thinking=""))
        elif idx in folded_into:
            parts = [msg.thinking] if (msg.thinking or "").strip() else []
            parts.extend(folded_into[idx])
            out.append(dataclasses.replace(msg, thinking="\n".join(parts)))
        else:
            out.append(msg)
    return out


# --- Per-process read caches (corpus inventory + parsed messages) -----------
#
# Every hot core call (``iter_events`` → ``get_body`` / ``query`` / the plan
# projections / ``audit_brief``) used to re-run the parser's full corpus scan
# (``list_sessions`` reads + parses EVERY session file) and a full message
# parse (``read_messages``) on every invocation — the dominant cost measured
# on a real corpus (4.5 s scan + 0.2 s parse per call; ~20 s per MCP
# ``get_body`` on a loaded server).  Two caches remove the REPEAT cost while
# keeping a HIT byte-identical to a MISS:
#
# * the INVENTORY cache keeps the last ``list_sessions`` result per agent,
#   revalidated by a stat-only signature of the parser's ``source_roots()``;
# * the MESSAGE cache (below) is a bounded LRU of ``read_messages`` results.
#
# The shared http server (``AI_R_MCP_TRANSPORT=http``) is long-lived and
# dispatches sync tools on up to 40 worker threads, so both caches are
# thread-safe: one lock guards the cheap dict touch, the scan/parse itself
# runs outside it, and a concurrent double-parse of the same content is
# harmless (last writer wins, both fresh) — the same locking discipline the
# ``mcp_server`` haystack cache uses.  The inventory cache moved here from
# ``ai_r.mcp_server`` (its only original caller) so the core hot paths and
# the MCP ``list_sessions`` wrapper share ONE entry per agent.

_agent_sessions_cache: "dict[str, tuple[tuple, List[Session]]]" = {}
_agent_sessions_cache_lock = threading.Lock()


def _sessions_scan_signature(roots: Sequence[str]) -> Optional[tuple]:
    """Stat-only change signature for the file trees under ``roots``.

    Returns a hashable tuple of per-file ``(path, mtime_ns, size)`` entries
    plus a ``(root, kind)`` presence marker per root (so a root appearing,
    vanishing, or flipping dir/file changes the signature even when no file
    entry does).  A file root (the OpenCode SQLite DB) is statted directly.
    ``None`` when any stat fails — the caller must treat this round as
    uncacheable rather than risk serving pinned-stale content.
    """
    entries: list[tuple] = []
    try:
        for root in sorted(roots):
            if os.path.isfile(root):
                st = os.stat(root)
                entries.append((root, st.st_mtime_ns, st.st_size))
                continue
            if not os.path.isdir(root):
                entries.append((root, "missing"))
                continue
            entries.append((root, "dir"))
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames.sort()
                for name in sorted(filenames):
                    path = os.path.join(dirpath, name)
                    st = os.stat(path)
                    entries.append((path, st.st_mtime_ns, st.st_size))
    except OSError:
        return None
    return tuple(entries)


def _cached_agent_sessions(agent_key: str, parser: Any) -> List[Session]:
    """Return ``parser.list_sessions()``, reusing the last scan when unchanged.

    Invalidation is STAT-SIGNATURE based (per-file ``mtime_ns`` + ``size``,
    never directory mtimes — appending to a live session file changes the
    file but not its parent directory, which would freeze ``date`` /
    ``message_count`` for exactly the actively-running sessions).  Any
    change — new/removed file, mtime bump, or a same-mtime size change —
    produces a different signature and forces a fresh scan, so a HIT is
    byte-identical to a MISS.  The walk stats every file but reads none.

    The signature is sampled BEFORE the scan: a write racing the scan then
    leaves a pre-change signature next to post-change data, so the next
    call re-validates and rescans — never the reverse.  The lock guards
    only the cheap dict check/store; the signature walk and the (slow)
    corpus scan run outside it.  Callers must treat the returned list as
    immutable — the SAME list is shared across calls.

    ``parser`` is duck-typed (``source_roots()`` + ``list_sessions()``): the
    ``ParserModule`` protocol lives in :mod:`ai_r.parsers` and cannot be
    imported here without a package-load cycle.
    """
    try:
        roots = list(parser.source_roots())
    except (OSError, ValueError):
        roots = []
    signature = _sessions_scan_signature(roots) if roots else None
    if signature is not None:
        with _agent_sessions_cache_lock:
            cached = _agent_sessions_cache.get(agent_key)
            if cached is not None and cached[0] == signature:
                return cached[1]
    sessions = parser.list_sessions()
    if signature is not None:
        with _agent_sessions_cache_lock:
            _agent_sessions_cache[agent_key] = (signature, sessions)
    return sessions


def cached_list_sessions(agent_name, parser):
    """AgentName-keyed public alias of ``_cached_agent_sessions``.

    Kept from the main-side perf track at the zcode-reader merge so core
    callers (find_tool_calls / find_file_edits / session_stats / session /
    locate) and the package export keep working — both APIs share ONE
    cache entry per agent, so mixed call paths observe a single scan.
    """
    return _cached_agent_sessions(agent_name.value, parser)


# main-side internal names alias the SAME dict/callable (one cache, two
# naming tracks from the diverged perf commits; scan-count tests rely on
# the shared storage).
_sessions_scan_cache = _agent_sessions_cache
_sessions_scan_cache_lock = _agent_sessions_cache_lock
sessions_scan_signature = _sessions_scan_signature


# --- Parsed-message LRU cache ------------------------------------------------
#
# ``read_messages`` is a FULL parse of the session transcript (plus, for
# some parsers, its own path-resolution walk).  Repeated reads of an
# unchanged session — exactly what ``get_body``/``query``/the plan
# projections/``audit_brief`` do within one call batch — reuse the cached
# parse, keyed by the session file's STAT IDENTITY
# ``(agent, uuid, path, mtime_ns, size)``.  A live session being appended
# to changes ``mtime_ns``/``size`` → the key changes → fresh parse, so a HIT
# is byte-identical to a MISS (the same invariant the ``mcp_server``
# haystack cache uses; for OpenCode the shared SQLite DB bumps mtime on any
# write, invalidating every OpenCode entry at once — correct, since any
# session may have grown).
#
# Memory is bounded two ways, because the long-lived shared http server
# already carries a large resident footprint:
#
# * entry count (``AI_R_MSG_CACHE_MAX``, default 8) — a parsed transcript
#   costs several times its source size as Python objects, so the default
#   deliberately covers the audit batch pattern (one session + its
#   neighbours), not the whole corpus;
# * summed SOURCE bytes (``AI_R_MSG_CACHE_BYTES_MAX``, default 64 MiB) — an
#   honest proxy for parsed-object size, which is not observable without a
#   deep walk.  The newest entry is never evicted (haystack semantics), so
#   a single over-cap session is served fresh-cached instead of thrashing.
#
# Fail-open, never fail-stale: a uuid the (fresh-validated) inventory
# cannot resolve, or a source path that cannot be statted, bypasses the
# cache and reads directly.

_MSG_CACHE_MAX_DEFAULT = 8


def _resolve_msg_cache_max(env: Optional[Mapping[str, str]] = None) -> int:
    env = os.environ if env is None else env
    raw = env.get("AI_R_MSG_CACHE_MAX")
    if raw:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return _MSG_CACHE_MAX_DEFAULT
        if value > 0:
            return value
    return _MSG_CACHE_MAX_DEFAULT


_MSG_CACHE_BYTES_MAX_DEFAULT = 64 * 1024 * 1024


def _resolve_msg_cache_bytes_max(
    env: Optional[Mapping[str, str]] = None,
) -> int:
    env = os.environ if env is None else env
    raw = env.get("AI_R_MSG_CACHE_BYTES_MAX")
    if raw:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return _MSG_CACHE_BYTES_MAX_DEFAULT
        if value > 0:
            return value
    return _MSG_CACHE_BYTES_MAX_DEFAULT


_MSG_CACHE_MAX = _resolve_msg_cache_max()
_MSG_CACHE_BYTES_MAX = _resolve_msg_cache_bytes_max()

# Keyed by ``(agent_key, uuid, path, mtime_ns, size)``; the value carries
# the parsed messages plus the entry's SOURCE-byte weight for the byte cap.
_msg_cache: "OrderedDict[tuple, Tuple[List[Message], int]]" = OrderedDict()
_msg_cache_bytes = 0
_msg_cache_lock = threading.Lock()


def _evict_msg_cache_locked() -> None:
    """Bound the message cache by entries AND summed source bytes.

    Caller must hold :data:`_msg_cache_lock`.  Oldest-first (LRU) eviction;
    the single newest entry always survives so an over-byte-cap session is
    cached rather than evicted-and-reparsed on every call.
    """
    global _msg_cache_bytes
    while _msg_cache and (
        len(_msg_cache) > _MSG_CACHE_MAX
        or _msg_cache_bytes > _MSG_CACHE_BYTES_MAX
    ):
        if len(_msg_cache) == 1:
            break
        _, (_, size) = _msg_cache.popitem(last=False)
        _msg_cache_bytes -= size


def cached_read_messages(
    agent_key: str,
    parser: Any,
    uuid: str,
    *,
    session_path: Optional[str] = None,
    resolved: Optional[Session] = None,
) -> List[Message]:
    """Return ``parser.read_messages(uuid)``, reusing a fresh cached parse.

    The session's ``Session`` entry is resolved from the (stat-validated)
    inventory cache unless ``session_path`` is supplied directly (used by
    the ``iter_events`` single-session fast path to avoid a corpus walk),
    so the path/mtime/size key reflects the file as it is NOW: any change
    to the transcript produces a different key and a fresh parse.  Callers
    must treat the returned list (and its messages) as immutable — the SAME
    objects are shared across calls.

    Raises whatever ``parser.read_messages`` raises (a failed read is never
    cached); an unread failure simply propagates, mirroring the uncached
    behaviour.
    """
    if resolved is not None:
        if resolved.uuid != uuid or not _is_valid_uuid(uuid):
            raise ValueError("Resolved session ID does not match the requested ID")
        session_path = resolved.path
    if session_path is None:
        path = ""
        for sess in _cached_agent_sessions(agent_key, parser):
            if sess.uuid == uuid:
                path = str(getattr(sess, "path", "") or "")
                break
    else:
        path = str(session_path)
    if not path:
        # Not in the inventory (a Desktop-only ghost, or a parser whose
        # roots the walk could not sign): read directly, never guess a key.
        return parser.read_messages(uuid)
    try:
        st = os.stat(path)
    except OSError:
        # Unstattable source: fail open to a direct read (never pin stale).
        return parser.read_messages(uuid)
    key = (agent_key, uuid, path, st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns)
    with _msg_cache_lock:
        cached = _msg_cache.get(key)
        if cached is not None:
            _msg_cache.move_to_end(key)
            return cached[0]
    reader = getattr(parser, "read_resolved_messages", None)
    messages = reader(resolved) if resolved is not None and reader else parser.read_messages(uuid)
    global _msg_cache_bytes
    with _msg_cache_lock:
        racing = _msg_cache.get(key)
        if racing is not None:
            # A concurrent thread stored the same fresh content: keep ONE
            # object identity per key — serve theirs, drop ours.
            _msg_cache.move_to_end(key)
            return racing[0]
        _msg_cache[key] = (messages, st.st_size)
        _msg_cache_bytes += st.st_size
        _evict_msg_cache_locked()
    return messages



def _tool_link(value: object) -> dict[str, str]:
    """Keep native call ids opaque. Missing ids must never match each other."""
    return {"tool_use_id": value} if isinstance(value, str) and value.strip() else {}
