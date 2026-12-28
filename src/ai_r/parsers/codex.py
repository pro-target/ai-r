"""Codex session parser.

Source layout (recursive)::

    ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl[.zst]
    ~/.codex/archived_sessions/YYYY/MM/DD/rollout-*.jsonl[.zst]

Each line is a JSON object with one of the following ``type`` values:

* ``"session_meta"``   — payload has the session ``id``, ``cwd``
  (surfaced as ``Session.project_dir``) and ``originator`` (the launch
  surface, e.g. ``"codex_vscode"`` / ``"Codex Desktop"``, surfaced
  verbatim as ``Session.launch_surface``); this is the canonical UUID.
* ``"response_item"``  — payload is a message (``type: "message"``,
  ``role: "user"``/``"assistant"``, ``content: [...]``).
* ``"event_msg"``      — extracted when ``payload.type == "user_message"``
  (also recorded in some response items). System-noise
  prefixes (``<permissions``, ``<system-reminder>``, ``<command-message>``,
  ``## Apps``) are filtered out before projection.
* ``"custom_tool_call"`` and ``custom_tool_call_output`` inside response_item carry raw tool input and results.

Only matching user records in opposite wire formats within a turn are mirrors.

The first ``session_meta`` record is authoritative; later ones (rare)
are ignored.  The first user message text becomes the title, with a
fallback to ``payload.cwd`` if no user message is found.

The base directory can be overridden by ``base_dir`` or by setting
``$AI_R_HOME/.codex/sessions`` (the sibling ``archived_sessions``
directory is scanned automatically).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterator, List, Optional, Tuple

from ._codex_files import discover_files
from ._codex_forms import link_async_forms
from ._codex_selection import _selection_metadata
from ._common import (
    _is_valid_uuid,
    _parse_iso_timestamp,
    _qa_from_codex,
    _tool_link,
    fold_orphan_thinking,
    is_workspace_rules,
    iter_jsonl_records,
)
from ..redact import truncate_title
from ._history import JsonlDiagnostics, file_stamp, mark_interrupted
from .models import AgentName, Message, Session
from ..user_refs import make_user_ref


_TITLE_MAX_LEN = 100


def _resolve_base_dir(base_dir: Optional[str]) -> List[Path]:
    """Resolve Codex session roots: ``sessions/`` and the sibling ``archived_sessions/``."""
    if base_dir:
        primary = Path(base_dir).expanduser()
    else:
        env_home = os.environ.get("AI_R_HOME")
        if env_home:
            primary = Path(env_home).expanduser() / ".codex" / "sessions"
        else:
            primary = Path("~/.codex/sessions").expanduser()
    return [primary, primary.parent / "archived_sessions"]


def source_roots(base_dir: Optional[str] = None) -> List[str]:
    """Candidate source root(s) for Codex sessions (may not exist).

    Used by :mod:`ai_r.diagnostics` to explain empty results.
    """
    return [str(p) for p in _resolve_base_dir(base_dir)]


def _extract_text_from_parts(parts: object) -> str:
    """Concatenate ``input_text``/``output_text``/``text`` parts."""
    if not isinstance(parts, list):
        return ""
    chunks: List[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        part_type = part.get("type", "")
        if part_type in ("input_text", "output_text", "text", ""):
            text = part.get("text", "")
            if isinstance(text, str) and text:
                chunks.append(text)
    return "\n".join(chunks)


def _is_system_noise(text: str) -> bool:
    stripped = text.lstrip()
    return (
        stripped.startswith("<permissions")
        or stripped.startswith("## Apps")
        or stripped.startswith("<command-message>")
        or stripped.startswith("<system-reminder>")
    )


def _is_workspace_context(payload: dict) -> bool:
    """Match the two injected parts only. A pasted heading or extra prompt stays."""
    if payload.get("type") != "message" or payload.get("role") != "user":
        return False
    parts = payload.get("content")
    if not isinstance(parts, list) or len(parts) != 2:
        return False
    if not all(isinstance(p, dict) and p.get("type") == "input_text" for p in parts):
        return False
    rules, env = (p.get("text") for p in parts)
    return (
        isinstance(rules, str) and isinstance(env, str)
        and is_workspace_rules(rules)
        and env.startswith("<environment_context>") and env.rstrip().endswith("</environment_context>")
    )


def _parent_id(payload: dict) -> Optional[str]:
    parent_val = payload.get("parent_thread_id")
    if not isinstance(parent_val, str) or not parent_val:
        source = payload.get("source")
        spawn = (
            source.get("subagent", {}).get("thread_spawn", {})
            if isinstance(source, dict)
            and isinstance(source.get("subagent"), dict)
            else {}
        )
        parent_val = (
            spawn.get("parent_thread_id")
            if isinstance(spawn, dict) else None
        )
    return parent_val if isinstance(parent_val, str) and parent_val else None


def _session_records(path: Path, diagnostics: Optional[JsonlDiagnostics] = None) -> Iterator[dict]:
    """Share the same session view across metadata, messages and usage."""
    # Full-history forks prepend a child header directly to the copied
    # parent rollout. Do not infer a fork from parent_id alone (fresh
    # children also carry it). Truncated copies have no proven child work.
    child = parent = None
    inherited = False
    for index, record in enumerate(iter_jsonl_records(path, diagnostics=diagnostics)):
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = record.get("type")
        if index == 0 and kind == "session_meta":
            child, parent = payload.get("id"), _parent_id(payload)
        elif index == 1 and kind == "session_meta" and child and parent:
            inherited = payload.get("id") == parent and child != parent
        if inherited:
            if (kind == "event_msg" and payload.get("type") == "thread_settings_applied"
                    and payload.get("thread_id") == child):
                inherited = False
            continue
        if kind == "response_item" and _is_workspace_context(payload):
            continue
        yield record


def _scan_file(jsonl_path: Path) -> Optional[Session]:
    """Parse a Codex rollout file into a :class:`Session`."""
    uuid: Optional[str] = None
    cwd: Optional[str] = None
    originator: Optional[str] = None
    timestamp: Optional[datetime] = None
    title: Optional[str] = None
    parent_uuid: Optional[str] = None
    is_subagent = False
    message_count = 0
    has_events = False
    # Unique ``turn_context`` model values, in order of first appearance
    # (Codex records the model per turn, not per message) → ``Session.models``.
    models: List[str] = []

    diagnostics = JsonlDiagnostics()
    for record in _session_records(jsonl_path, diagnostics):
        rec_type = record.get("type")
        payload = record.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        # Applying desktop settings can append to a completed rollout.
        if rec_type == "event_msg" and payload.get("type") == "thread_settings_applied":
            continue
        line_ts = _parse_iso_timestamp(record.get("timestamp", ""))
        if line_ts is not None:
            timestamp = line_ts

        if rec_type == "turn_context":
            model = payload.get("model")
            if isinstance(model, str) and model.strip():
                model = model.strip()
                if model not in models:
                    models.append(model)
            continue

        if rec_type == "session_meta" and uuid is None:
            uuid = payload.get("id") if isinstance(payload.get("id"), str) else None
            if not uuid:
                # session_meta without a usable id is unusable
                return None
            cwd_val = payload.get("cwd")
            if isinstance(cwd_val, str):
                cwd = cwd_val
            # ``originator`` names the surface that spawned the session
            # (observed values: "codex_vscode", "Codex Desktop", CLI
            # builds).  Passed through verbatim as ``launch_surface`` —
            # no invented taxonomy on top of the raw signal.
            originator_val = payload.get("originator")
            if isinstance(originator_val, str) and originator_val.strip():
                originator = originator_val.strip()
            meta_ts = _parse_iso_timestamp(payload.get("timestamp", ""))
            if meta_ts is not None:
                timestamp = meta_ts
            # Subagent signal: ``thread_source ∈ {"user", "subagent"}`` plus a
            # flat ``parent_thread_id``; older/newer layouts may carry the
            # parent only in the nested ``source.subagent.thread_spawn`` blob,
            # so read both (flat wins when present).
            if payload.get("thread_source") in ("subagent", "guardian_review"):
                is_subagent = True
            parent_val = _parent_id(payload)
            if parent_val:
                parent_uuid = parent_val
                is_subagent = True
            continue

        if rec_type == "compacted":
            diagnostics.compactions += 1
        if rec_type == "event_msg" and payload.get("type") == "user_message":
            msg = payload.get("message")
            if isinstance(msg, str) and msg.strip() and not _is_system_noise(msg):
                has_events = True
        if (
            rec_type == "response_item"
            and payload.get("type") == "message"
        ):
            role = payload.get("role", "")
            text = _codex_message_text(payload)
            if not text or _is_system_noise(text):
                continue
            message_count += 1
            if title is None and role == "user":
                candidate = text.strip()
                if candidate and not candidate.startswith("<") \
                        and not candidate.startswith("#"):
                    first_line = candidate.splitlines()[0].strip()
                    if first_line:
                        title = first_line

    if uuid is None:
        return None

    if title:
        final_title = truncate_title(title.replace("\n", " ").replace("\r", " ").strip(), _TITLE_MAX_LEN)
    elif cwd:
        final_title = truncate_title(cwd, _TITLE_MAX_LEN)
    else:
        final_title = "Untitled"

    if timestamp is None:
        try:
            timestamp = datetime.fromtimestamp(
                jsonl_path.stat().st_mtime, tz=timezone.utc
            )
        except OSError:
            return None

    return Session(
        uuid=uuid,
        agent=AgentName.CODEX,
        title=final_title,
        date=timestamp,
        path=str(jsonl_path),
        message_count=message_count,
        parent_uuid=parent_uuid,
        kind="subagent" if is_subagent else "agent",
        project_dir=cwd,
        launch_surface=originator,
        models=tuple(models),
        extra={"cwd": cwd} if cwd else {},
        completeness=diagnostics.completeness(message_count or int(has_events)),
    )


_FileSignature = Tuple[int, int, int, int, int]


@lru_cache(maxsize=4096)
def _header_uuid(path: Path, signature: _FileSignature) -> str:
    uid = _peek_session_uuid(path)
    if uid is None:
        raise FileNotFoundError("no readable session header")
    return uid


class _IncompleteSummary(Exception):
    def __init__(self, session: Session) -> None:
        self.session = session


@lru_cache(maxsize=4096)
def _cacheable_summary(
    path: Path, signature: _FileSignature,
) -> Session:
    """Reuse only metadata for unchanged files when a live rollout grows."""
    session = _scan_file(path)
    if session is None:
        # Exceptions are not cached. A failed read may succeed on retry.
        raise FileNotFoundError("no session metadata")
    if session.completeness.get("issues", {}).get("unavailable"):
        raise _IncompleteSummary(session)
    return session


def _inventory_summary(path: Path, signature: _FileSignature) -> Session:
    try:
        return _cacheable_summary(path, signature)
    except _IncompleteSummary as exc:
        return exc.session


def list_sessions(base_dir: Optional[str] = None) -> List[Session]:
    """Return every Codex session visible under ``base_dir``."""
    return candidate_sessions(None, base_dir)


def candidate_sessions(
    skip: Callable[[str, _FileSignature, str | None], str | None] | None, base_dir: Optional[str] = None,
) -> List[Session]:
    """Resolve duplicate rollouts before excluding verified non-matches."""
    roots = _resolve_base_dir(base_dir)
    chosen: dict[str, Session] = {}
    excluded: set[str] = set()
    for path in discover_files(roots):
        try:
            stamp = file_stamp(path)
            if skip is not None:
                verified = skip(str(path), stamp, None)
                if verified is not None and verified not in chosen:
                    excluded.add(verified)
                    continue
                sid = verified or _header_uuid(path, stamp)
                previous = chosen.get(sid)
                if sid in excluded or (previous is not None and not _interrupted(previous)):
                    continue
                if previous is None and skip(str(path), stamp, sid) is not None:
                    excluded.add(sid)
                    continue
            candidate = _inventory_summary(path, stamp)
        except OSError:
            mark_interrupted()
            continue
        if candidate.uuid not in excluded and _prefer(candidate, chosen.get(candidate.uuid)):
            chosen[candidate.uuid] = candidate
    sessions = [_copy_summary(session) for session in chosen.values()]
    sessions.sort(key=lambda s: s.date, reverse=True)
    return sessions


def _interrupted(session: Session) -> bool:
    return bool(session.completeness.get("issues", {}).get("unavailable"))


def _prefer(candidate: Session, previous: Session | None) -> bool:
    if previous is None:
        return True
    if not _interrupted(previous):
        return False
    if candidate.completeness.get("status") == "complete":
        return True
    return candidate.message_count > previous.message_count


def _copy_summary(session: Session) -> Session:
    status = session.completeness
    return replace(session, extra=session.extra.copy(),
                   completeness={**status, "issues": status.get("issues", {}).copy()})


def _peek_session_uuid(path: Path) -> Optional[str]:
    """Read only up to the ``session_meta`` header to identify a file's
    session, without parsing the whole rollout.  Returns the session id or
    ``None`` when no valid header is present.  Keeps a by-uuid lookup from
    reading every candidate file end-to-end (audit: O(N^2) corpus rescan)."""
    for record in iter_jsonl_records(path):
        if record.get("type") != "session_meta":
            continue
        payload = record.get("payload")
        if isinstance(payload, dict) and isinstance(payload.get("id"), str):
            return payload["id"]
        return None
    return None


def _find_session_file(
    uuid: str, base_dir: Optional[str]
) -> Tuple[Path, Session]:
    if not _is_valid_uuid(uuid):
        raise ValueError(f"Invalid Codex session uuid: {uuid!r}")
    roots = _resolve_base_dir(base_dir)
    best: Session | None = None
    for path in discover_files(roots):
        try:
            signature = file_stamp(path)
            if _header_uuid(path, signature) != uuid:
                continue
            session = _inventory_summary(path, signature)
        except OSError:
            continue
        if _prefer(session, best):
            best = session
            if not _interrupted(session):
                break
    if best is not None:
        return Path(best.path), _copy_summary(best)
    raise FileNotFoundError(f"Codex session {uuid!r} not found under {roots}")


def read_session(uuid: str, base_dir: Optional[str] = None) -> Session:
    """Read a single Codex session by ``uuid``.

    Raises:
        FileNotFoundError: no file with this id exists.
        ValueError: ``uuid`` is malformed.
    """
    _, session = _find_session_file(uuid, base_dir)
    return session



def _codex_message_text(payload: dict) -> str:
    """Concatenate the text parts of a Codex message payload."""
    content = payload.get("content", [])
    return content if isinstance(content, str) else _extract_text_from_parts(content)


def _codex_user_refs(payload: dict) -> List[dict]:
    """Collect structured user attachments from a Codex message payload.

    Codex encodes a user-attached image as an ``input_image`` content part
    carrying only an inline ``image_url`` data-URL (no filename/path), so
    ``target`` is honestly ``None`` (never fabricated).  The ``input_file``
    part is absent from the observed corpus, so no branch is written for it
    (honest absence).  Returns ``[]`` when the content carries no such part.
    """
    content = payload.get("content")
    if not isinstance(content, list):
        return []
    refs: List[dict] = []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "input_image":
            refs.append(make_user_ref("image", None, "structured"))
    return refs


def _safe_json(blob: object) -> object:
    """Best-effort ``json.loads`` returning ``None`` on any failure."""
    if not isinstance(blob, str) or not blob.strip():
        return None
    try:
        return json.loads(blob)
    except (TypeError, ValueError, RecursionError):
        # RecursionError: a pathologically nested blob (the decoder gives up)
        # — treated like any other unparseable payload.
        return None


def _result_failed(payload: dict, output: str, *, spawn_result: bool = False) -> bool:
    """Only interpret structured flags and runtime headers, never arbitrary stderr."""
    for key in ("is_error", "isError"):
        if isinstance(payload.get(key), bool):
            return bool(payload[key])
    if payload.get("status") in ("failed", "error") or payload.get("error"):
        return True
    if spawn_result and output == "agent_name must use only lowercase letters, digits, and underscores":
        return True
    if output.startswith(("Script failed\n", "exec_command failed:", "apply_patch verification failed:")):
        return True
    match = re.match(r"(?:Chunk ID: [^\n]+\n)?(?:Wall time: [^\n]+\n)?(?:Exit code: |Process exited with code )(-?\d+)(?:\n|$)", output)
    return bool(match and match[1].lstrip("-0"))


def _extract_messages_from_rollout(path: Path, expected_id: str = "") -> List[Message]:
    """Read a Codex rollout JSONL into structured :class:`Message` objects.

    Codex rollouts store ``response_item`` records.  ``message`` payloads
    become user/assistant :class:`Message` objects.  ``function_call``
    payloads (and the ``local_shell_call`` family) become assistant
    ``tool_use`` entries; ``function_call_output`` payloads become
    ``tool`` messages with a ``tool_result`` entry.  ``reasoning``
    payloads with a non-empty plaintext ``summary`` become assistant
    messages carrying :attr:`Message.thinking`. Tool outcomes use explicit
    flags or runtime headers when available. Task errors are separate.

    Lines that are not valid JSON are silently skipped; an
    :class:`OSError` returns whatever was collected so far.
    """
    messages: List[Message] = []
    mirror: Optional[tuple[str, str]] = None
    # Pending request_user_input calls: call_id -> structured questions.
    # The chosen answers arrive later in the matching function_call_output,
    # so we buffer the questions and pair them by call_id when the output
    # lands (the answer text is keyed by question id, not positional).
    pending_questions: dict[str, list] = {}
    has_async_forms = False
    pending_spawns: set[str] = set()
    # The active model: Codex records it on ``turn_context`` records (one
    # per turn, BEFORE the turn's response items), not per message — every
    # assistant item until the next ``turn_context`` was produced by it.
    # ``None`` until the first ``turn_context`` (honest absence).
    current_model: Optional[str] = None
    for record in _session_records(path):
        rec_type = record.get("type")
        payload = record.get("payload") or {}
        if not isinstance(payload, dict):
            continue

        subtype = payload.get("type")
        if rec_type == "session_meta" and expected_id:
            if payload.get("id") != expected_id:
                raise FileNotFoundError("Codex session changed during inventory read")
            expected_id = ""
        if rec_type == "event_msg" and subtype in ("task_started", "task_complete"):
            mirror = None
            error = payload.get("error")
            if subtype == "task_complete" and error:
                detail = error.get("message") if isinstance(error, dict) else error
                messages.append(Message(
                    role="assistant", text=str(detail or error),
                    timestamp=_parse_iso_timestamp(record.get("timestamp", "")),
                    extra={"type": "task_complete", "error": error},
                ))
            continue
        if rec_type == "response_item" and not (
            subtype == "message" and payload.get("role") == "user"
        ):
            mirror = None
        if rec_type == "turn_context":
            model = payload.get("model")
            if isinstance(model, str) and model.strip():
                current_model = model.strip()
            continue

        if rec_type == "response_item":
            ptype = payload.get("type")
            env_ts = _parse_iso_timestamp(record.get("timestamp", ""))
            if ptype == "message":
                role = payload.get("role")
                if role not in ("user", "assistant"):
                    continue
                text = _codex_message_text(payload)
                if role == "user":
                    if mirror == ("event_msg", text):
                        # Prefer the structured record (it can carry image refs).
                        messages.pop()
                        mirror = None
                    else:
                        mirror = (rec_type, text)
                messages.append(Message(
                    role=role,
                    text=text,
                    timestamp=env_ts,
                    model=current_model if role == "assistant" else None,
                    extra=_selection_metadata(text) if role == "user" else {},
                    # ``input_image`` parts the user attached in this turn
                    # (assistant messages carry none) → structured refs.
                    user_refs=(
                        tuple(_codex_user_refs(payload))
                        if role == "user"
                        else ()
                    ),
                ))
            elif ptype == "agent_message":
                messages.append(Message(
                    role="assistant", text=_codex_message_text(payload), timestamp=env_ts,
                    extra={"type": ptype, "author": payload.get("author"),
                           "recipient": payload.get("recipient")},
                ))
            elif ptype in ("function_call", "local_shell_call", "custom_tool_call"):
                name = payload.get("name") or ptype
                call_id = payload.get("call_id")
                if isinstance(call_id, str) and call_id:
                    if name == "spawn_agent":
                        pending_spawns.add(call_id)
                    else:
                        pending_spawns.discard(call_id)
                input_key = "input" if ptype == "custom_tool_call" else "arguments"
                arguments = payload.get(input_key, "")
                if isinstance(arguments, str):
                    input_str = arguments
                else:
                    try:
                        input_str = json.dumps(arguments, ensure_ascii=False)
                    except (TypeError, ValueError):
                        input_str = str(arguments)
                # request_user_input is Codex's interactive-question
                # tool: buffer its questions so the later output can
                # be paired into a question->answer ``qa``.
                if name == "request_user_input_async":
                    has_async_forms = True
                elif name == "request_user_input":
                    call_id = payload.get("call_id")
                    parsed_args = (
                        arguments
                        if isinstance(arguments, dict)
                        else _safe_json(input_str)
                    )
                    if isinstance(call_id, str) and isinstance(parsed_args, dict):
                        questions = parsed_args.get("questions")
                        if isinstance(questions, list):
                            pending_questions[call_id] = questions
                messages.append(
                    Message(
                        role="assistant",
                        text="",
                        tool_use=({"name": name, "input": input_str, **_tool_link(payload.get("call_id"))},),
                        timestamp=env_ts,
                        model=current_model,
                    )
                )
            elif ptype == "reasoning":
                # Codex stores model reasoning as ``reasoning`` response
                # items: the plaintext lives in ``summary[].text`` while
                # ``encrypted_content`` is opaque ciphertext (no plaintext
                # → skipped, absence is honest).  Verified against real
                # ~/.codex/sessions rollouts (2026-07 snapshot): ``summary``
                # is the only plaintext carrier and is often empty ([]),
                # so summary-less items are skipped rather than emitted as
                # blank assistant messages.  No per-message usage exists in
                # the format (cumulative ``token_count`` only) → tokens
                # stays None.
                summary = payload.get("summary")
                thinking_chunks: List[str] = []
                if isinstance(summary, list):
                    for entry in summary:
                        if not isinstance(entry, dict):
                            continue
                        text = entry.get("text", "")
                        if isinstance(text, str) and text:
                            thinking_chunks.append(text)
                if thinking_chunks:
                    messages.append(
                        Message(
                            role="assistant",
                            text="",
                            thinking="\n".join(thinking_chunks),
                            timestamp=env_ts,
                            model=current_model,
                        )
                    )
            elif ptype == "web_search_call":
                # Codex's native web access is not a function_call: the
                # rollout stores a ``web_search_call`` response item whose
                # ``action`` object carries the target (``search`` →
                # ``query``/``queries``, ``open_page``/``find_in_page`` →
                # ``url``).  Surface it as a ``web_search`` tool_use so the
                # F3.1 classifier marks it ``tool_kind="web"`` and the F4.3
                # network audit sees Codex egress like everyone else's.
                # No result record exists → no tool_result (is_error stays
                # unknown — honest).
                action = payload.get("action")
                if isinstance(action, dict):
                    try:
                        input_str = json.dumps(action, ensure_ascii=False)
                    except (TypeError, ValueError):  # pragma: no cover
                        input_str = str(action)
                else:
                    input_str = ""
                messages.append(
                    Message(
                        role="assistant",
                        text="",
                        tool_use=({"name": "web_search", "input": input_str},),
                        timestamp=env_ts,
                        model=current_model,
                    )
                )
            elif ptype in ("function_call_output", "local_shell_call_output", "custom_tool_call_output"):
                output = payload.get("output", "")
                if isinstance(output, list):
                    output = _extract_text_from_parts(output)
                if not isinstance(output, str):
                    try:
                        output = json.dumps(output, ensure_ascii=False)
                    except (TypeError, ValueError):
                        output = str(output)
                call_id = payload.get("call_id")
                qa: tuple = ()
                spawn_result = isinstance(call_id, str) and call_id in pending_spawns
                if spawn_result:
                    pending_spawns.discard(call_id)
                if isinstance(call_id, str) and call_id in pending_questions:
                    questions = pending_questions.pop(call_id)
                    answers_obj = _safe_json(output)
                    qa = tuple(_qa_from_codex(questions, answers_obj))
                messages.append(
                    Message(
                        role="tool",
                        text="",
                        tool_result=({"content": output, "is_error": _result_failed(payload, output, spawn_result=spawn_result),
                                      **_tool_link(call_id)},),
                        timestamp=env_ts,
                        qa=qa,
                    )
                )
        # verified against Codex CLI 2026-05 snapshot; recheck on schema change
        elif rec_type == "event_msg" and payload.get("type") == "user_message":
            msg = payload.get("message")
            if not isinstance(msg, str) or not msg.strip():
                continue
            if _is_system_noise(msg):
                continue
            if mirror == ("response_item", msg):
                mirror = None
                continue
            mirror = (rec_type, msg)
            env_ts = _parse_iso_timestamp(record.get("timestamp", ""))
            messages.append(Message(role="user", text=msg, timestamp=env_ts,
                                    extra=_selection_metadata(msg)))
    if expected_id:
        raise FileNotFoundError("Missing Codex session header")
    if has_async_forms:
        link_async_forms(messages)
    return messages


def read_messages(
    uuid: str, base_dir: Optional[str] = None
) -> List[Message]:
    """Return the full message list for a Codex session.

    Reuses :func:`read_session` for path resolution.  Function/shell
    calls and their outputs are preserved on the returned
    :class:`Message` objects.

    Raises:
        FileNotFoundError: the session does not exist.
        ValueError: ``uuid`` is malformed.
    """
    session = read_session(uuid, base_dir)
    return read_resolved_messages(session)


def read_resolved_messages(session: Session) -> List[Message]:
    """Read an already resolved inventory entry without searching for its ID again."""
    return fold_orphan_thinking(_extract_messages_from_rollout(Path(session.path), session.uuid))


def _usage_counts(raw: object) -> dict[str, int]:
    """Validate each response before deduplicating or aggregating counters."""
    if not isinstance(raw, dict):
        return {}
    counts = {
        key: raw[key] for key in (
            "input_tokens", "output_tokens", "cached_input_tokens",
            "reasoning_output_tokens", "total_tokens",
        ) if type(raw.get(key)) is int and raw[key] >= 0
    }
    if "total_tokens" not in counts:
        if raw.get("total_tokens") is not None or not counts.keys() & {"input_tokens", "output_tokens"}:
            return {}
        counts["total_tokens"] = counts.get("input_tokens", 0) + counts.get("output_tokens", 0)
    return counts


def _request_counts(raw: object) -> dict[str, int]:
    """Only complete, internally consistent counters can establish parity."""
    counts = _usage_counts(raw)
    if not isinstance(raw, dict) or "total_tokens" not in raw:
        return {}
    if not {"input_tokens", "cached_input_tokens", "output_tokens"} <= counts.keys():
        return {}
    if (counts["cached_input_tokens"] > counts["input_tokens"]
            or counts["total_tokens"] != counts["input_tokens"] + counts["output_tokens"]
            or counts.get("reasoning_output_tokens", 0) > counts["output_tokens"]
            or ("reasoning_output_tokens" in raw and "reasoning_output_tokens" not in counts)):
        return {}
    return counts


def read_token_usage(
    uuid: str, base_dir: Optional[str] = None
) -> Optional[dict]:
    """Return the session's recorded token usage, or ``None`` without signal.

    Codex rollouts interleave ``event_msg`` records whose payload
    ``type == "token_count"`` carries ``info.total_token_usage`` — a
    **cumulative** counter for the whole session, so the LAST valid one
    wins for ordinary sessions. After compaction, verify unique local requests
    against the independent thread counter before replacing a short snapshot.
    Unverified discrepancies yield no exact usage.

    Normalized fields (format-native semantics): ``input`` =
    ``input_tokens`` (which Codex counts **including** the cached part),
    ``output`` = ``output_tokens`` (including reasoning), ``reasoning`` =
    ``reasoning_output_tokens``, ``cache_read`` = ``cached_input_tokens``;
    Codex has no cache-creation counter → ``cache_write`` is ``None``.
    ``total`` is the recorded ``total_tokens`` (fallback: input + output).
    Returns ``None`` when the rollout has no usage signal or the
    total is zero — absence is honest.

    Raises:
        FileNotFoundError: the session does not exist.
        ValueError: ``uuid`` is malformed.
    """
    path, _ = _find_session_file(uuid, base_dir)
    last_usage: dict[str, int] = {}
    fallback: dict[str, int] = {}
    response_ids: set[str] = set()
    requests: dict[str, dict[str, int]] = {}
    compacted = invalid = False
    thread_total: Optional[dict[str, int]] = None
    diagnostics = JsonlDiagnostics()
    for record in _session_records(path, diagnostics):
        kind = record.get("type")
        payload = record["payload"]
        if kind not in ("compacted", "token_usage_record", "event_msg"):
            continue
        if payload.get("thread_id", uuid) != uuid or payload.get("guardian") is not None:
            continue
        if kind == "compacted":
            compacted = True
            continue
        if kind == "token_usage_record":
            # A child's session_id can still refer to the root session.
            owner = payload.get("thread_id", payload.get("session_id", uuid))
            if owner != uuid:
                continue
            rid = payload.get("response_id")
            counters = _request_counts(payload.get("usage"))
            if not isinstance(rid, str) or not rid.strip() or not counters:
                invalid = True
            elif rid in requests:
                invalid |= requests[rid] != counters
            else:
                requests[rid] = counters
                thread_total = _request_counts(payload.get("thread_token_usage"))
            continue
        if payload.get("type") == "token_count":
            info = payload.get("info")
            if isinstance(info, dict):
                last_usage = _usage_counts(info.get("total_token_usage")) or last_usage
        elif not last_usage and payload.get("type") == "raw_response_completed":
            counters = _usage_counts(payload.get("token_usage"))
            if not counters:
                continue
            rid = payload.get("response_id")
            if isinstance(rid, str) and rid:
                if rid in response_ids:
                    continue
                response_ids.add(rid)
            for key, value in counters.items():
                fallback[key] = fallback.get(key, 0) + value

    if diagnostics.unavailable or diagnostics.total_limit:
        return None
    usage = last_usage or fallback
    if compacted and (requests or invalid):
        if invalid:
            return None
        # Sum each field independently. Cached input and reasoning already
        # belong to input and output respectively. Never add two sources.
        fields = set(next(iter(requests.values())))
        for row in requests.values():
            fields.intersection_update(row)
        summed = {key: sum(row[key] for row in requests.values()) for key in fields}
        if thread_total:
            if any(thread_total.get(k) != v for k, v in summed.items()):
                return None
            if last_usage.get("total_tokens", 0) > summed["total_tokens"]:
                return None
            usage = summed
        elif any(last_usage.get(k) != v for k, v in summed.items()):
            return None
    total = usage.get("total_tokens", 0)
    if total <= 0:
        return None
    return {
        "input": usage.get("input_tokens"),
        "output": usage.get("output_tokens"),
        "reasoning": usage.get("reasoning_output_tokens"),
        "cache_read": usage.get("cached_input_tokens"),
        "cache_write": None,
        "total": total,
    }


def search(query: str, base_dir: Optional[str] = None) -> List[Session]:
    """Case-insensitive substring search across Codex session titles."""
    needle = (query or "").strip().lower()
    if not needle:
        return []
    return [
        session
        for session in list_sessions(base_dir)
        if needle in session.title.lower()
    ]


def session_exists(uuid: str, base_dir: Optional[str] = None) -> bool:
    if not _is_valid_uuid(uuid):
        return False
    try:
        _find_session_file(uuid, base_dir)
    except (FileNotFoundError, ValueError):
        return False
    return True
