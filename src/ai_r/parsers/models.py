"""Shared data models for session parsers.

All parser modules return :class:`Session` instances conforming to this
schema.  Adding a new agent is a three-step operation:

1. Add a value to :class:`AgentName`.
2. Implement a parser module under this package exporting the four
   standard functions (``list_sessions``, ``read_session``,
   ``search``, ``session_exists``).
3. Re-export the new module from :mod:`ai_r.parsers`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional, Tuple


class AgentName(str, Enum):
    """Identifier of which AI agent produced a session file."""

    CLAUDE = "CLAUDE"
    CODEX = "CODEX"
    OPENCODE = "OPENCODE"
    ANTIGRAVITY = "ANTIGRAVITY"
    PI = "PI"
    ZCODE = "ZCODE"


@dataclass(frozen=True)
class Session:
    """A discoverable AI agent session.

    Attributes:
        uuid: Unique identifier of the session.  For Claude this is the
            ``<session-uuid>`` portion of the JSONL filename; for Codex
            this is the ``payload.id`` from ``session_meta``; for
            OpenCode this is the ``session.id`` primary key; for
            Antigravity this is the brain directory name; for Pi this
            is the ``session.id`` header field.
        agent: Which agent owns the session.
        title: Human-readable title, truncated to 100 characters and
            with newlines collapsed to spaces.
        date: Last activity timestamp.  Prefer an in-file timestamp
            when one is available, otherwise file mtime (Claude, Codex)
            or DB ``time_updated`` (OpenCode).
        path: Absolute path to the source of truth.  For JSONL parsers
            this is the file path; for OpenCode this is the SQLite
            database path; for Antigravity this is the brain directory.
        message_count: Number of conversation messages.  For Claude and
            Codex this is the number of ``user``/``assistant`` records
            read; for OpenCode this is ``SELECT COUNT(*) FROM message``;
            for Antigravity this is the number of records in the
            overview.txt / transcript.jsonl; for Pi this is the number
            of user/assistant message entries.
        parent_uuid: Parent (spawner) session uuid for spawned
            sub-sessions:
            Claude — the spawner session, taken from the ``subagents/``
            wrapper folder name, else the ``sessionId`` of the inline
            sidechain records (the message-level ``parentUuid`` is a
            message uuid, not a session, and is NOT used),
            OpenCode (``session.parent_id``), Codex
            (``session_meta.payload.parent_thread_id`` or the nested
            ``source.subagent.thread_spawn.parent_thread_id``), Pi
            (the ``parentSession`` header field), Antigravity
            (``conversations/<uuid>.db`` ``trajectory_metadata_blob``
            field ``f5``, with fallbacks to ``.pb``,
            ``conversation_summaries.db``, and parent-brain
            ``subagents/<child>.json``).  ``None`` for top-level
            sessions.
        kind: ``"agent"`` for a normal top-level session, ``"subagent"``
            for a spawned subagent (sidechain) session.  Defaults to
            ``"agent"``.  Detected for Claude, OpenCode, Codex, Pi,
            ZCode, and Antigravity (``parent_uuid`` or ``f6 != uuid``
            in companion metadata).  Kept consistent with ``parent_uuid``
            (a session with a parent is a subagent); the noise criterion
            lives in :mod:`ai_r.parsers._noise`.
        project_dir: Absolute path of the project directory the session
            ran in, when the format records one; ``None`` when the
            format carries no signal (never fabricated).  Sources:
            Claude — the record-level ``cwd`` of the CLI transcript
            (fallback: Desktop metadata ``cwd``/``originCwd``, then a
            filesystem-verified decode of the ``projects/<slug>``
            storage encoding); Codex — ``session_meta.payload.cwd``;
            OpenCode — the ``session.directory`` column (absent on old
            schemas → ``None``); Pi — the session-header ``cwd``;
            Antigravity — ``conversations/<uuid>.db`` workspace URI
            (``f1.1``/``f7``, fallback ``.pb`` /
            ``conversation_summaries.db`` / ``subagents/*.json``;
            ``None`` on legacy brains without companion metadata).
        launch_surface: The surface the session was driven from, when
            the format makes it distinguishable; ``None`` when it does
            not (never fabricated).  Values: Claude —
            ``"claude-cli"`` | ``"claude-desktop"`` (from the F1.3
            Desktop-overlay ``source_root`` signal); Codex — the raw
            ``session_meta.payload.originator`` string (e.g.
            ``"codex_vscode"``, ``"Codex Desktop"``), passed through
            verbatim, no invented taxonomy; Antigravity —
            ``"antigravity-ide"`` (``antigravity`` / ``antigravity-ide``
            roots) | ``"antigravity-cli"`` (``antigravity-cli`` root),
            ``None`` for ``antigravity-backup`` or arbitrary ``base_dir``;
            ZCode — the rollout model-io record's raw ``querySource``
            string (e.g. ``"main_turn"`` | ``"subagent"``), passed
            through verbatim (DB-registered sessions carry no equivalent
            signal → ``None``).  OpenCode and Pi carry no launch-surface
            signal → always ``None``.
        models: Unique model identifiers observed in the session, in
            order of first appearance — the session-level rollup of the
            per-message :attr:`Message.model` signal.  Sources: Claude —
            assistant-record ``message.model`` (the ``<synthetic>``
            placeholder is not a model and is skipped); Codex — the
            ``turn_context`` records' ``model``; OpenCode — assistant
            ``message.data.modelID``; Pi — assistant ``message.model``;
            Antigravity — ``MODEL`` records' ``model`` field in
            ``transcript_full.jsonl`` (empty on legacy brains).  Empty
            when the format carries no signal (never fabricated).
        extra: Free-form metadata bag (project slug for Claude, cwd
            for Codex, etc.).  Optional and not part of the equality
            contract.
    """

    uuid: str
    agent: AgentName
    title: str
    date: datetime
    path: str
    message_count: int
    parent_uuid: Optional[str] = None
    kind: str = "agent"
    project_dir: Optional[str] = None
    launch_surface: Optional[str] = None
    models: Tuple[str, ...] = ()
    extra: dict = field(default_factory=dict, compare=False, repr=False)
    # Source diagnostics are independent of pagination and text redaction.
    completeness: dict = field(default_factory=lambda: {"status": "unknown"}, compare=False)

    def after_read(self, messages: Optional[list], failed: bool) -> dict:
        """Reconcile inventory with a full read before any output slicing."""
        if failed and messages:
            issues = {**self.completeness.get("issues", {}), "unavailable": 1}
            return {**self.completeness, "status": "partial", "issues": issues}
        if failed or (messages == [] and self.completeness["status"] == "complete"):
            return {**self.completeness, "status": "unavailable", "issues": {"unavailable": 1}}
        return self.completeness


@dataclass(frozen=True)
class Message:
    """A single conversation message extracted from a session file.

    Unlike the flat ``{role, content}`` dicts produced for MCP clients,
    :class:`Message` preserves the structured tool-call surface so audit
    consumers can answer questions like "did the agent actually run the
    tests?" by scanning ``tool_use`` entries.

    Attributes:
        role: One of ``"user"``, ``"assistant"`` or ``"tool"``.  Tool
            results emitted by some agents as standalone records use
            ``"tool"``; for agents that embed tool results inside user
            records (Claude) the role stays ``"user"`` and the result
            is exposed via :attr:`tool_result`.
        text: Concatenated plain-text content (may be ``""`` when the
            message is purely a tool call/result).
        tool_use: Tuple of ``{"name": str, "input": str}`` dicts for
            assistant tool invocations.  ``input`` is the raw tool
            input serialized to a string (JSON for structured inputs).
            May additionally carry ``"tool_use_id": str`` when the source
            format exposes a stable call id (Claude ``tool_use.id``,
            Codex ``call_id``, Pi ``toolCallId``, OpenCode ``callID``,
            Antigravity deterministic positional
            ``ag-step-<step>-<k>``) so the event layer can correlate the
            call with its result; absent otherwise.
        tool_result: Tuple of ``{"content": str, "is_error": bool}`` dicts
            for tool return values.  ``is_error`` is ``True`` when the
            agent flagged the call as failed.  It is a *real* signal for
            Claude (the ``tool_result.is_error`` flag, else derived from a
            ``<tool_use_error>`` content prefix or a record-level
            ``toolUseResult: "Error: …"``), OpenCode
            (``state.status == "error"``), and Antigravity
            (``MODEL/GENERIC`` ``status in ("ERROR", "INVALID")`` or
            non-empty ``error``); Pi uses ``isError``. Codex checks runtime
            headers and explicit flags, defaulting to ``False``.  May also carry
            ``"tool_use_id": str`` mirroring the ``tool_use`` id when the
            format exposes one, enabling call↔result correlation.
        qa: Tuple of ``{"question": str, "options": tuple[str, ...],
            "answer": str}`` dicts capturing the user's reply to an
            interactive agent question (Claude ``AskUserQuestion``,
            Codex ``request_user_input``, OpenCode ``question``, ZCode
            ``AskUserQuestion`` — a Claude-shaped tool part whose
            answer lives in the ``state.output`` result string).  Each
            entry pairs the *question text* with the *answer the user
            chose* so a downstream reader never sees a bare "option B"
            without the question it answered.  ``options`` lists the
            offered choices (may be empty when the format omits them);
            ``answer`` is the chosen label(s) joined by ``" | "`` for
            multi-select.  Empty when the message carries no answered
            question, so existing consumers are unaffected.
        thinking: Model reasoning text, where the format marks it as
            such: Claude ``thinking`` content blocks (``redacted_thinking``
            carries no plaintext and is skipped), Codex ``reasoning``
            response items (the plaintext ``summary`` — the
            ``encrypted_content`` blob is opaque), OpenCode ``reasoning``
            parts, Pi ``thinking`` blocks, Antigravity
            ``MODEL/PLANNER_RESPONSE.thinking`` (empty on legacy brains).
            Kept out of :attr:`text` so narrative and reasoning are never
            conflated (nor double-counted by token estimates).
        tokens: The format's own per-assistant-message usage, normalized
            to ``{"input", "output", "reasoning", "cache_read",
            "cache_write", "total"}`` (same shape as the session-level
            ``read_token_usage`` blocks; a counter the format does not
            record is ``None`` or ``0`` per parser contract).  ``None``
            where the format records no per-message usage — Codex
            (cumulative session counter only), legacy Antigravity brains
            without token fields, user messages — absence is honest,
            never fabricated.  Not part of the equality contract.
        model: The model identifier that produced this message, where the
            format records one on assistant output: Claude — the assistant
            record's ``message.model`` (the ``<synthetic>`` placeholder is
            NOT a model and maps to ``None``); Codex — the ``model`` of the
            most recent preceding ``turn_context`` record; OpenCode — the
            assistant ``message.data.modelID``; Pi — the assistant
            ``message.model``; Antigravity — ``MODEL/PLANNER_RESPONSE.model``.
            ``None`` for user/tool messages and where the format carries
            no signal — absence is honest, never fabricated.
        extra: Free-form parser-specific metadata bag for the message.
            Currently used by the ZCode parser for the structured input
            intent the DB records on user turns:
            ``conversation_quotes`` (list of ``{"text", "comment"}`` —
            the user's annotated selections of prior content) and
            ``input_origin`` (e.g. ``"desktop"``).  Empty where the
            format carries no such signal — honest absence.  Not part
            of the equality contract.
        user_refs: Structured references the USER attached in this message —
            image/file/attachment content parts the format exposes as a
            distinct block (Claude ``image``, OpenCode ``file``/``patch``,
            Codex ``input_image``, Antigravity ``USER_INPUT.media``),
            normalized to :func:`ai_r.user_refs.make_user_ref` dicts with
            ``origin="structured"``.  The event layer merges these with the
            ``origin="text"`` refs it extracts from :attr:`text`.  Empty where
            the format exposes no such part — honest absence.  Not part of the
            equality contract.
    """

    role: str
    text: str
    tool_use: Tuple[dict, ...] = ()
    tool_result: Tuple[dict, ...] = ()
    timestamp: Optional[datetime] = None
    qa: Tuple[dict, ...] = ()
    thinking: str = ""
    tokens: Optional[dict] = field(default=None, compare=False)
    model: Optional[str] = None
    user_refs: Tuple[dict, ...] = field(default=(), compare=False)
    extra: dict = field(default_factory=dict, compare=False, repr=False)


__all__ = ["AgentName", "Message", "Session"]
