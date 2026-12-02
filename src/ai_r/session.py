"""Runtime session_id detection from env vars and per-session flag files.

Mirrors the cascade in the agents sh layer's ``lib/detect-session.sh``.
Used by the ``ai-r detect-session`` CLI subcommand and by the
``session_note`` validator to re-derive the id and FAIL on mismatch.
"""
from __future__ import annotations

import os
import re
import time
import warnings
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple

from ai_r.agents import detect_agent
from ai_r.parsers.models import AgentName

__all__ = [
    "AmbiguousSessionError",
    "SessionCandidate",
    "detect_session_candidates",
    "detect_session_id",
    "detect_session_id_with_source",
    "_is_valid_session_id",
    "_session_id_matches_agent",
]


_AGENT_BY_ENV: "dict[AgentName, str]" = {
    AgentName.CLAUDE: "CLAUDE_CODE_SESSION_ID",
    AgentName.CODEX: "CODEX_THREAD_ID",
    AgentName.OPENCODE: "OPENCODE_SESSION_ID",
}


_AGENT_FLAG_NAMES: "tuple[AgentName, ...]" = (
    AgentName.CLAUDE,
    AgentName.CODEX,
    AgentName.OPENCODE,
    AgentName.ANTIGRAVITY,
    AgentName.PI,
    AgentName.ZCODE,
)


_AGENT_SESSION_REGEX: "dict[AgentName, str]" = {
    AgentName.OPENCODE: r"^ses_[A-Za-z0-9]{6,}$",
    AgentName.CLAUDE: r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    AgentName.CODEX: r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    AgentName.ZCODE: (
        r"^sess_(subagent_agent_)?"
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    ),
}


_SESSION_ID_CHARSET = re.compile(r"^[A-Za-z0-9_-]+$")
_MIN_SESSION_ID_LEN = 6


class AmbiguousSessionError(RuntimeError):
    """Raised by ``detect_session_id(..., mode='strict')`` on >1 candidate."""


def _is_valid_session_id(value: str) -> bool:
    """Return True when ``value`` matches the sh-layer session_id shape."""
    if not value:
        return False
    if len(value) < _MIN_SESSION_ID_LEN:
        return False
    return _SESSION_ID_CHARSET.match(value) is not None


def _session_id_matches_agent(value: str, agent: AgentName) -> bool:
    """Return True when ``value`` fits ``agent``'s known session-id shape.

    Agents without a registered pattern accept any syntactically valid id.
    """
    pattern = _AGENT_SESSION_REGEX.get(agent)
    if pattern is None:
        return True
    return re.match(pattern, value) is not None


def _identity_base() -> Path:
    """Resolve the directory holding per-agent flag files.

    Honours ``AI_R_SESSION_IDENTITY_DIR`` (empty string is treated
    as unset and falls back to ``$HOME/.agents/.session-identity``).
    """
    override = os.environ.get("AI_R_SESSION_IDENTITY_DIR", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".agents" / ".session-identity"


def _agent_dir(agent: AgentName) -> Path:
    return _identity_base() / agent.value.lower()


def _agent_current_flag(agent: AgentName) -> Path:
    return _agent_dir(agent) / "current"


def _read_flag(path: Path) -> Optional[str]:
    """Symlink-safe read of a flag file; returns the trimmed body or None."""
    if path.is_symlink() or not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    value = text.strip()
    return value or None


def _per_session_flags(agent: AgentName) -> list[tuple[str, float]]:
    """Return ``(session_id, mtime)`` per per-session flag file for ``agent``.

    Skips ``current`` and any ``.<dotfile>`` (sidecar data).  Each
    returned name has passed :func:`_is_valid_session_id` so callers do
    not need to re-validate.  Symlinks are excluded (defense-in-depth).
    The mtime feeds the freshness gate — the sh-layer hook refreshes a
    live session's flag on every event, so a frozen mtime means the
    session went quiet (D2).
    """
    base = _agent_dir(agent)
    if not base.is_dir():
        return []
    out: list[tuple[str, float]] = []
    for entry in base.iterdir():
        if entry.name == "current":
            continue
        if entry.name.startswith("."):
            continue
        if entry.is_symlink() or not entry.is_file():
            continue
        if not _is_valid_session_id(entry.name):
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        out.append((entry.name, mtime))
    return out


# --- Flag-file freshness gate (D2, forensics 2026-09-29) --------------------
#
# The sh-layer hub hook writes a per-session flag file but nothing ever
# removes it, so the registry accumulates flags of LONG-DEAD sessions.  The
# shared MCP HTTP daemon (no caller env) fell into step 3 with no other
# signal and returned a days-old session as "current" (readdir order put
# the oldest flag first) while also suppressing the step-6 store-recency
# fallback.  A flag is therefore kept only while it is provably live:
# refreshed within the stale window, or the agent's own store shows the
# session written inside the A3 fresh window (the same recency signal
# `_store_recent_candidates` trusts).

FLAG_STALE_SEC_ENV = "AI_R_FLAG_STALE_SEC"
DEFAULT_FLAG_STALE_SEC = 3600.0


def resolve_flag_stale_sec(
    env: Optional[Mapping[str, str]] = None,
) -> Optional[float]:
    """Flag-file stale threshold in seconds; ``None`` disables the gate.

    ``AI_R_FLAG_STALE_SEC`` overrides (0/negative disables — the legacy
    keep-everything behaviour); unset/blank → :data:`DEFAULT_FLAG_STALE_SEC`.
    A malformed value fails loud (fail-closed style of ``resolve_transport``).
    """
    env = os.environ if env is None else env
    raw = (env.get(FLAG_STALE_SEC_ENV) or "").strip()
    if not raw:
        return DEFAULT_FLAG_STALE_SEC
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(
            f"invalid {FLAG_STALE_SEC_ENV}={raw!r}: expected seconds "
            "(0 disables the flag freshness gate)"
        )
    return value if value > 0 else None


def _flag_fresh_entries(
    agent: AgentName,
    entries: list[tuple[str, float]],
    stale_sec: float,
) -> list[tuple[str, float]]:
    """Drop provably-stale flag entries; survivors ordered newest-first.

    Stale-by-mtime entries survive only when the agent's store shows that
    session updated inside the A3 fresh window (belt-and-braces for a hook
    that does not refresh mtimes).  Store cross-check happens at most once
    per agent and only when something is actually stale.
    """
    now = time.time()
    fresh: list[tuple[str, float]] = []
    stale: list[tuple[str, float]] = []
    for entry in entries:
        (fresh if (now - entry[1]) <= stale_sec else stale).append(entry)
    if stale:
        recent = _store_recent_uuids(agent)
        fresh.extend(e for e in stale if e[0] in recent)
    fresh.sort(key=lambda e: (-e[1], e[0]))
    return fresh


def _read_self(flag_dir: Path, session_id: str) -> Optional[Tuple[int, int]]:
    """Parse the ``.self`` sidecar; return ``(opencode_pid, opencode_ppid)``.

    File format (5 tab-separated fields, one line)::

        <agent>\\t<session_id>\\t<process_name>\\t<opencode_pid>\\t<opencode_ppid>

    Returns ``None`` on missing file, symlink, malformed content, or
    non-integer PIDs.
    """
    path = flag_dir / f"{session_id}.self"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    line = text.splitlines()[0] if text else ""
    parts = line.split("\t")
    if len(parts) < 5:
        return None
    try:
        pid = int(parts[3].strip())
        ppid = int(parts[4].strip())
    except ValueError:
        return None
    return pid, ppid


def _read_fingerprint(flag_dir: Path, session_id: str) -> Optional[str]:
    """Parse the ``.fingerprint`` sidecar; return sha256 prefix (8 chars).

    File format (4 tab-separated fields, one line)::

        <agent>\\t<session_id>\\t<sha256_hash>\\t<timestamp>

    Returns ``None`` on missing file, symlink, or malformed content.
    """
    path = flag_dir / f"{session_id}.fingerprint"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    line = text.splitlines()[0] if text else ""
    parts = line.split("\t")
    if len(parts) < 3:
        return None
    hash_value = parts[2].strip()
    if not hash_value:
        return None
    return hash_value[:8]


def _pid_comm_starts_with(pid: int, prefix: str) -> bool:
    """Return True when ``/proc/<pid>/comm`` exists and starts with ``prefix``.

    Linux-only; returns ``False`` on any OSError (covers non-Linux
    platforms and dead PIDs whose ``/proc`` entry has been reaped).
    """
    try:
        with open(f"/proc/{pid}/comm", "r", encoding="utf-8") as fh:
            return fh.read().strip().startswith(prefix)
    except (OSError, UnicodeDecodeError):
        return False


def _is_self_session(agent: AgentName, flag_dir: Path, session_id: str) -> bool:
    """Return True when ``session_id``'s ``.self`` sidecar names a live
    opencode process in our tree.

    Only meaningful for opencode — non-opencode agents never write
    ``.self`` files, so this returns ``False`` for them.  Reads the
    ``opencode_pid`` and ``opencode_ppid`` fields; for each, checks
    that ``/proc/<pid>/comm`` is readable AND starts with ``"opencode"``.
    """
    if agent is not AgentName.OPENCODE:
        return False
    parsed = _read_self(flag_dir, session_id)
    if parsed is None:
        return False
    opencode_pid, opencode_ppid = parsed
    return _pid_comm_starts_with(opencode_pid, "opencode") or _pid_comm_starts_with(
        opencode_ppid, "opencode"
    )


def _candidate_from_flag_file(
    agent: AgentName, session_id: str, source: str
) -> Optional[SessionCandidate]:
    """Build a :class:`SessionCandidate` from a flag-file-discovered id.

    Returns ``None`` when the id fails shape validation for ``agent``.
    """
    if not _is_valid_session_id(session_id):
        return None
    if not _session_id_matches_agent(session_id, agent):
        return None
    flag_dir = _agent_dir(agent)
    is_self = _is_self_session(agent, flag_dir, session_id)
    fingerprint = _read_fingerprint(flag_dir, session_id)
    return SessionCandidate(
        session_id=session_id,
        agent=agent,
        source=source,
        verified=True,
        is_self=is_self,
        fingerprint=fingerprint,
    )


@dataclass(frozen=True)
class SessionCandidate:
    """One possible current ``session_id`` from the detection cascade.

    Attributes
    ----------
    session_id:
        The candidate id string.
    agent:
        Owning agent, or ``None`` for the universal ``AI_SESSION_ID``
        override (which carries no agent context).
    source:
        Origin label — one of:

        * ``"AI_SESSION_ID"`` (env override)
        * ``"CLAUDE_CODE_SESSION_ID"`` / ``"CODEX_THREAD_ID"`` /
          ``"OPENCODE_SESSION_ID"`` (per-agent env var)
        * ``"ts_file:<agent>"`` (per-session file in the identity dir)
        * ``"flag/<agent>"`` (legacy ``current`` pointer, deprecated)
        * ``"ai-r-list"`` (heuristic last-resort)
        * ``"<agent>-recent"`` (store freshness heuristic — the session(s)
          that agent's store shows being written right now; today
          ``"zcode-recent"`` / ``"pi-recent"``)

    verified:
        ``True`` when the id passed charset + agent-shape validation
        AND (if it came from a flag file) the file exists on disk.
    is_self:
        ``True`` when the candidate's ``.self`` sidecar names a live
        opencode process whose ``/proc/<pid>/comm`` starts with
        ``"opencode"``.  Only set for opencode candidates with a
        ``.self`` sidecar; ``False`` for everything else.
    fingerprint:
        First 8 chars of the sha256 hash from the ``.fingerprint``
        sidecar, or ``None`` when no sidecar exists.
    """

    session_id: str
    agent: Optional[AgentName]
    source: str
    verified: bool
    is_self: bool
    fingerprint: Optional[str]


def _env_candidates() -> list[SessionCandidate]:
    """Step 1+2: emit one candidate per env var that carries a valid id.

    ``AI_SESSION_ID`` is universal (no agent cross-check).  Per-agent
    env vars cross-check against :func:`_session_id_matches_agent` —
    the candidate is dropped silently on shape mismatch.
    """
    out: list[SessionCandidate] = []
    raw = os.environ.get("AI_SESSION_ID", "").strip()
    if raw and _is_valid_session_id(raw):
        out.append(
            SessionCandidate(
                session_id=raw,
                agent=None,
                source="AI_SESSION_ID",
                verified=True,
                is_self=False,
                fingerprint=None,
            )
        )
    for agent_name, env_var in _AGENT_BY_ENV.items():
        raw = os.environ.get(env_var, "").strip()
        if not raw:
            continue
        if not _is_valid_session_id(raw):
            continue
        if not _session_id_matches_agent(raw, agent_name):
            continue
        out.append(
            SessionCandidate(
                session_id=raw,
                agent=agent_name,
                source=env_var,
                verified=True,
                is_self=False,
                fingerprint=None,
            )
        )
    return out


def _per_session_candidates(
    priority_agent: Optional[AgentName],
) -> list[SessionCandidate]:
    """Step 3: emit one candidate per LIVE per-session flag file.

    When ``priority_agent`` is known from the runtime environment, ONLY
    that agent is scanned so foreign harnesses' flags never leak in
    (L-28).  When ``priority_agent`` is ``None`` (e.g. a shared daemon),
    every agent in ``_AGENT_FLAG_NAMES`` is scanned.  Symlinks, ``current``,
    and dotfiles are skipped.  Per-agent shape validation applies.  The
    D2 freshness gate drops flags that are provably stale (see
    :func:`_flag_fresh_entries`); survivors are ordered newest-flag-first
    so a dead session's leftover flag can no longer shadow a live one by
    directory order.
    """
    stale_sec = resolve_flag_stale_sec()
    out: list[SessionCandidate] = []
    seen: set[tuple[AgentName, str]] = set()
    order: list[AgentName] = (
        [priority_agent] if priority_agent in _AGENT_FLAG_NAMES else []
    ) if priority_agent is not None else list(_AGENT_FLAG_NAMES)
    for agent_name in order:
        entries = _per_session_flags(agent_name)
        if stale_sec is not None:
            entries = _flag_fresh_entries(agent_name, entries, stale_sec)
        for session_id, _mtime in entries:
            key = (agent_name, session_id)
            if key in seen:
                continue
            seen.add(key)
            cand = _candidate_from_flag_file(
                agent_name, session_id, f"ts_file:{agent_name.value.lower()}"
            )
            if cand is not None:
                out.append(cand)
    return out


def _current_candidates(
    priority_agent: Optional[AgentName],
) -> list[SessionCandidate]:
    """Step 4: emit one deprecated ``current`` candidate per agent.

    Emits a :class:`warnings.warn` for the set (once, not per agent) so
    callers that care about the deprecation see it in stderr / test
    capsys output.  Source label stays ``flag/<agent>`` for backward
    compat with callers that grep on the legacy label.
    """
    out: list[SessionCandidate] = []
    order: list[AgentName] = (
        [priority_agent] if priority_agent in _AGENT_FLAG_NAMES else []
    ) if priority_agent is not None else list(_AGENT_FLAG_NAMES)
    for agent_name in order:
        raw = _read_flag(_agent_current_flag(agent_name))
        if raw is None:
            continue
        if not _is_valid_session_id(raw):
            continue
        if not _session_id_matches_agent(raw, agent_name):
            continue
        out.append(
            SessionCandidate(
                session_id=raw,
                agent=agent_name,
                source=f"flag/{agent_name.value.lower()}",
                verified=True,
                is_self=False,
                fingerprint=None,
            )
        )
    if out:
        warnings.warn(
            "current pointer is deprecated, use per-session files "
            "(set AI_R_SESSION_IDENTITY_DIR for sh-layer hook)",
            DeprecationWarning,
            stacklevel=3,
        )
    return out


def _aireader_list_candidate() -> Optional[SessionCandidate]:
    """Step 5: last-resort heuristic — query ``ai-r list``.

    Reuses :func:`detect_agent` to scope the search to a single agent;
    on non-Linux, or when the CLI is missing, the heuristic silently
    yields nothing.  Source is ``"ai-r-list"``; ``verified`` is
    ``False`` to flag heuristic provenance to callers.
    """
    agent = detect_agent()
    if agent is None:
        return None
    try:
        from ai_r.cli import _PARSERS  # type: ignore
        from ai_r.parsers import cached_list_sessions

        parser = _PARSERS[agent]
    except Exception:
        return None
    try:
        for session in cached_list_sessions(agent, parser):
            sid = session.uuid
            if sid and _is_valid_session_id(sid):
                return SessionCandidate(
                    session_id=sid,
                    agent=agent,
                    source="ai-r-list",
                    verified=False,
                    is_self=False,
                    fingerprint=None,
                )
    except Exception:
        return None
    return None


# Agents whose sessions the runtime environment cannot address: they
# export no session-id env var (see ``_AGENT_BY_ENV``) and the sh layer's
# flag-file registry does not know them, so cascade steps 1-4 emit nothing
# for their callers.  For these — and only these — the session store's own
# write-recency is a legitimate last-resort signal.
_STORE_FALLBACK_AGENTS: "tuple[AgentName, ...]" = (AgentName.ZCODE, AgentName.PI)

# Bounded emission for the store-recency fallback: enough to surface a
# parent + its subagent child + one parallel session, never a flood.
_STORE_RECENT_MAX = 3


def _store_fresh_sessions(agent: AgentName) -> "list[Any]":
    """``agent`` sessions updated inside the A3 fresh window, newest first.

    The ONE store-recency signal shared by cascade steps 3 and 6 (DRY):
    scans the agent's session store via its parser (already date-sorted
    descending) and returns every session whose ``date`` falls inside the
    A3 fresh window (:func:`ai_r.activity.stall_seconds`, default 600s).
    Uncapped — callers apply their own limits.  ``[]`` on any failure
    (missing store, parser error): an unreadable store never breaks the
    cascade, it just cannot confirm freshness.
    """
    try:
        from ai_r.activity import stall_seconds
        from ai_r.parsers import PARSERS

        parser = PARSERS[agent]
    except Exception:
        return []
    try:
        sessions = parser.list_sessions()  # already sorted date desc
    except Exception:
        return []
    now = datetime.now(timezone.utc)
    window = stall_seconds()
    out: "list[Any]" = []
    for session in sessions:
        if session.date is None or not session.uuid:
            continue
        if (now - session.date).total_seconds() > window:
            break  # date-desc sort: everything after is older still
        out.append(session)
    return out


def _store_recent_uuids(agent: AgentName) -> "set[str]":
    """Uuids :func:`_store_fresh_sessions` shows written RIGHT NOW."""
    return {s.uuid for s in _store_fresh_sessions(agent)}


def _store_recent_candidates(agent: AgentName) -> "list[SessionCandidate]":
    """Step 6: store-recency fallback — ``agent`` sessions updated RIGHT NOW.

    For the agents in :data:`_STORE_FALLBACK_AGENTS` (today zcode and pi)
    the runtime environment carries no session-id signal at all: they
    export no session-id env var (zcode's ``ZCODE_APP_VERSION`` & friends
    are agent markers only — no sid reaches spawned processes; pi has
    nothing either), and the sh layer's per-session flag-file writer does
    not know them.  The shared MCP HTTP daemon compounds it: one process
    serves every session, so its env never carries ANY caller's markers.
    The one signal the agent's own store records is *which sessions were
    just written to* — the last honest fact left.  Scans the agent's
    session store via its parser (already date-sorted descending) and
    emits every session whose ``date`` falls inside the A3 fresh window
    (:func:`ai_r.activity.stall_seconds`, default 600s), newest first,
    capped at :data:`_STORE_RECENT_MAX`, with ``verified=False``
    (heuristic provenance) and source ``"<agent>-recent"``.

    Subagent children are NOT excluded — a subagent tool call IS the
    current session from its own perspective, and during a turn the
    newest-updated session is the one producing the very call.  Ids come
    from the store itself, so per-agent shape validation
    (:data:`_AGENT_SESSION_REGEX`) is not re-applied — only charset
    sanity, like the generic ``ai-r-list`` heuristic.

    KNOWN LIMITATION (accepted): candidates carry ``verified=false``;
    with N>=2 simultaneously ACTIVE sessions the newest-first ordering
    can, between turns, point at a neighbouring session instead of the
    caller's own — exact disambiguation requires the per-session flag
    file written by the sh-layer hub hook (``~/.agents/.session-identity/
    <agent>/<sid>``, which cascade step 3 already prefers over this
    fallback).
    """
    source = f"{agent.value.lower()}-recent"
    out: "list[SessionCandidate]" = []
    for session in _store_fresh_sessions(agent):
        if not _is_valid_session_id(session.uuid):
            continue
        out.append(
            SessionCandidate(
                session_id=session.uuid,
                agent=agent,
                source=source,
                verified=False,
                is_self=False,
                fingerprint=None,
            )
        )
        if len(out) >= _STORE_RECENT_MAX:
            break
    return out


_ZCODE_SUBAGENT_PREFIX = "sess_subagent_agent_"
_CHILD_BOOL_ENV_VARS: "tuple[str, ...]" = (
    "IS_SUBAGENT",
    "ZCODE_SUBAGENT",
    "CLAUDE_CODE_SUBAGENT",
    "CLAUDE_SUBAGENT",
)


def _child_env_active() -> bool:
    """Return True when runtime env markers declare a spawned child process."""
    for var in _CHILD_BOOL_ENV_VARS:
        raw = (os.environ.get(var) or "").strip().lower()
        if raw and raw not in ("0", "false", "no"):
            return True
    return bool((os.environ.get("CLAUDE_AGENT_TYPE") or "").strip())


def _promoted_zcode_subagents(
    existing: "list[SessionCandidate]",
) -> "list[SessionCandidate]":
    """Surface active ZCode subagent children ahead of parent ``ts_file:zcode`` flags.

    ZCode Task-spawned subagents inherit ``ZCODE_APP_VERSION`` and run inside
    the parent's workspace without firing ``SessionStart``/``UserPromptSubmit``,
    so only the parent's ``sess_<parent>`` flag sits in ``.session-identity/zcode/``.
    When the ZCode store has a fresh ``sess_subagent_agent_*`` session that is
    either explicitly inside a subagent env OR strictly fresher than the
    parent flag/session, do not let the parent flag shadow the child.
    """
    if any(c.source == "AI_SESSION_ID" for c in existing):
        return []
    parent_flags = [
        c
        for c in existing
        if c.agent is AgentName.ZCODE and c.source == "ts_file:zcode"
    ]
    if not parent_flags:
        return []
    if any(c.session_id.startswith(_ZCODE_SUBAGENT_PREFIX) for c in parent_flags):
        return []

    fresh_sessions = _store_fresh_sessions(AgentName.ZCODE)
    if not fresh_sessions:
        return []

    subagent_env = _child_env_active()
    parent_ids = {c.session_id for c in parent_flags}
    flag_mtime_by_id = dict(_per_session_flags(AgentName.ZCODE))
    store_date_by_id = {
        s.uuid: s.date for s in fresh_sessions if getattr(s, "date", None) is not None
    }
    seen_ids = {
        c.session_id for c in existing if c.agent is AgentName.ZCODE
    }

    promoted: "list[SessionCandidate]" = []
    for child in fresh_sessions:
        sid = getattr(child, "uuid", "")
        if not sid.startswith(_ZCODE_SUBAGENT_PREFIX):
            continue
        if sid in seen_ids or not _is_valid_session_id(sid):
            continue
        child_parent = getattr(child, "parent_uuid", None)
        if child_parent and child_parent not in parent_ids:
            continue

        if not subagent_env:
            child_dt = getattr(child, "date", None)
            if child_dt is None:
                continue
            if child_dt.tzinfo is None:
                child_dt = child_dt.replace(tzinfo=timezone.utc)
            child_ts = child_dt.timestamp()
            target_parents = (
                [child_parent] if child_parent in parent_ids else list(parent_ids)
            )
            fresher_than_parent = False
            for pid in target_parents:
                p_date = store_date_by_id.get(pid)
                if p_date is not None:
                    p_dt = (
                        p_date.replace(tzinfo=timezone.utc)
                        if p_date.tzinfo is None
                        else p_date
                    )
                    if child_dt <= p_dt:
                        continue
                p_mtime = flag_mtime_by_id.get(pid)
                if p_mtime is not None and child_ts <= p_mtime:
                    continue
                fresher_than_parent = True
                break
            if not fresher_than_parent:
                continue

        seen_ids.add(sid)
        promoted.append(
            SessionCandidate(
                session_id=sid,
                agent=AgentName.ZCODE,
                source="zcode-recent",
                verified=False,
                is_self=False,
                fingerprint=None,
            )
        )
        if len(promoted) >= _STORE_RECENT_MAX:
            break
    return promoted


def detect_session_candidates() -> list[SessionCandidate]:
    """Return ALL candidate session_ids, parallel-safe.

    Cascade (each step appends to the list — never short-circuits):

    1. ``AI_SESSION_ID`` env override — one candidate, ``agent=None``.
    2. Per-agent env vars — one candidate per set var.
    3. Per-session flag files in ``$HOME/.agents/.session-identity/<agent>/``
       — when env specifies an agent, ONLY that agent is scanned (L-28);
       when unknown, all agents in ``_AGENT_FLAG_NAMES`` are scanned;
       the D2 freshness gate drops flags not refreshed within
       ``AI_R_FLAG_STALE_SEC`` (default 3600 s; 0 disables) unless the
       agent's store shows the session written inside the A3 fresh
       window, and survivors are ordered newest-flag-first.
    4. ``current`` pointer (deprecated) — emits a :class:`DeprecationWarning`
       the first time at least one ``current`` candidate is appended.
    5. ``ai-r list`` heuristic — at most one candidate, ``verified=False``.
    6. Store-recency fallback — sessions of an agent with no env/flag
       channel (zcode, pi) updated within the A3 fresh window (newest
       first, capped), ``verified=False``, source ``"<agent>-recent"``;
       only when steps 1-5 yielded nothing AND the detected agent is one
       of ``_STORE_FALLBACK_AGENTS`` or unknown (they have no session-id
       env var, and the shared MCP HTTP daemon sees no caller env at all
       — the store's own write-recency is the only signal left).

    The result may be empty when nothing matches.  All candidates are
    deduplicated by ``(agent, session_id)``; env-var candidates shadow
    flag-file candidates for the same id (env vars come first in the
    list, so callers taking ``[0]`` get the env-var provenance).
    """
    out: list[SessionCandidate] = []
    out.extend(_env_candidates())

    env_agent: Optional[AgentName] = None
    for cand in out:
        if cand.agent is not None and cand.source in (
            "CLAUDE_CODE_SESSION_ID",
            "CODEX_THREAD_ID",
            "OPENCODE_SESSION_ID",
        ):
            env_agent = cand.agent
            break
    if env_agent is None:
        env_agent = detect_agent()

    out.extend(_per_session_candidates(env_agent))
    out.extend(_current_candidates(env_agent))

    if env_agent in (AgentName.ZCODE, None):
        promoted = _promoted_zcode_subagents(out)
        if promoted:
            env_prefix = [
                c
                for c in out
                if c.source == "AI_SESSION_ID" or c.source in _AGENT_BY_ENV.values()
            ]
            rest = [c for c in out if c not in env_prefix]
            out = env_prefix + promoted + rest

    # Heuristic only when no env agent was declared AND no per-session
    # or current candidate surfaced.  Mirrors the old "declared agent
    # with no flag → return None" behaviour so callers that set
    # CLAUDECODE / OPENCODE / CODEX_HOME but have no flag file are not
    # silently pointed at a heuristic guess.
    if not out and env_agent is None:
        heuristic = _aireader_list_candidate()
        if heuristic is not None:
            out.append(heuristic)

    # Store-recency fallback — the agent-specific last resort for agents
    # with no env/flag channel (see ``_STORE_FALLBACK_AGENTS``: today
    # zcode and pi).  Such a caller reaches this point with nothing, and
    # the shared MCP HTTP daemon reaches it too because its env never
    # carries any caller's markers.  A declared OTHER agent with no flag
    # keeps its honest "no guess" behaviour; an unknown caller (the
    # daemon) takes the first fallback agent whose store shows fresh
    # sessions — deterministic priority order, documented limitation.
    if not out and (env_agent is None or env_agent in _STORE_FALLBACK_AGENTS):
        fallback_order = (
            _STORE_FALLBACK_AGENTS if env_agent is None else (env_agent,)
        )
        for fb_agent in fallback_order:
            out.extend(_store_recent_candidates(fb_agent))
            if out:
                break

    return out


def detect_session_id(agent: Optional[AgentName] = None) -> Optional[str]:
    """Return the running session id, or None if no signal can be derived.

    Thin wrapper over :func:`detect_session_id_with_source` preserved
    for backward compatibility.  Honours the ``AI_SESSION_OUTPUT`` env
    var:

    * ``"list"`` (default) — return the first candidate; print a WARN
      to stderr when more than one candidate exists.
    * ``"first"`` — return the first candidate, no warning.
    * ``"strict"`` — return the first candidate; raise
      :class:`AmbiguousSessionError` when more than one exists.
    * ``"self"`` — return the first candidate with ``is_self=True``,
      else ``None``.
    * ``"fingerprint:<hash>"`` — return the first candidate whose
      ``fingerprint`` matches ``<hash>``, else ``None``.
    """
    return _select_from_candidates(detect_session_candidates())


def _select_from_candidates(candidates: list[SessionCandidate]) -> Optional[str]:
    mode = (os.environ.get("AI_SESSION_OUTPUT", "list") or "list").strip().lower()
    if not candidates:
        return None
    if mode == "first":
        return candidates[0].session_id
    if mode == "strict":
        if len(candidates) > 1:
            raise AmbiguousSessionError(
                f"ambiguous session_id: {len(candidates)} candidates; "
                "set AI_SESSION_OUTPUT=self or fingerprint:<hash> to disambiguate"
            )
        return candidates[0].session_id
    if mode == "self":
        for cand in candidates:
            if cand.is_self:
                return cand.session_id
        return None
    if mode.startswith("fingerprint:"):
        target = mode.split(":", 1)[1].strip()
        for cand in candidates:
            if cand.fingerprint == target:
                return cand.session_id
        return None
    if mode != "list":
        import sys

        print(
            f"ai-r: unknown AI_SESSION_OUTPUT={mode!r}; falling back to 'list'",
            file=sys.stderr,
        )
    if len(candidates) > 1:
        import sys

        print(
            "ai-r: WARN: multiple session_id candidates; "
            "returning first. Pass AI_SESSION_OUTPUT=strict|self|fingerprint:<hash> "
            "for disambiguation.",
            file=sys.stderr,
        )
    return candidates[0].session_id


def detect_session_id_with_source(
    agent: Optional[AgentName] = None,
) -> "Tuple[Optional[str], Optional[str], Optional[AgentName]]":
    """Return ``(session_id, source_label, agent)`` from the cascade.

    Backward-compat wrapper — returns the first candidate's tuple, or
    ``(None, None, None)`` when the cascade is empty.  Honours
    ``AI_SESSION_OUTPUT`` semantics for the same modes that
    :func:`detect_session_id` does; the legacy tuple shape means the
    "self" and "fingerprint:<hash>" modes can return ``(None, None, None)``
    when the targeted match is not present.
    """
    candidates = detect_session_candidates()
    if not candidates:
        return None, None, None
    mode = (os.environ.get("AI_SESSION_OUTPUT", "list") or "list").strip().lower()
    if mode == "self":
        for cand in candidates:
            if cand.is_self:
                return cand.session_id, cand.source, cand.agent
        return None, None, None
    if mode.startswith("fingerprint:"):
        target = mode.split(":", 1)[1].strip()
        for cand in candidates:
            if cand.fingerprint == target:
                return cand.session_id, cand.source, cand.agent
        return None, None, None
    cand = candidates[0]
    return cand.session_id, cand.source, cand.agent
