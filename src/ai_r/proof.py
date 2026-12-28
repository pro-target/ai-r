"""Cryptographic proof links (``proof:<sid>:<sha16>``) for session messages.

Provides deterministic canonicalization of user turns (plain and composite
messages carrying ``conversation_quotes`` / ``qa`` / ``user_refs``), token
minting (``proof_mint``), and verification (``proof_verify``) against both
the session transcript and the L1 HMAC-chained ``history.jsonl`` anchor log.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Tuple

from ai_r.events._body import _resolve_session_stream, _route_order
from ai_r.find_file_edits import to_utc_aware
from ai_r.parsers import PARSERS, coerce_agent, iso
from ai_r.redact import redact_text
from ai_r.session import detect_session_candidates, detect_session_id
from ai_r.tokens import estimate_tokens
from ai_r.user_refs import extract_user_refs_from_text

__all__ = [
    "canonical_user_text",
    "load_hmac_key",
    "parse_proof_token",
    "proof_mint",
    "proof_verify",
]

_SID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_SHA16_RE = re.compile(r"^[0-9a-f]{16}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_DEFAULT_MAX_TEXT_CHARS = 600
_MAX_VERIFY_OUTPUT_TOKENS = 400


def _default_home() -> Path:
    env_home = os.environ.get("AI_R_HOME", "").strip()
    return Path(env_home) if env_home else Path.home()


def _key_file_path() -> Path:
    override = os.environ.get("AI_R_PROOF_KEY_FILE", "").strip()
    if override:
        return Path(override)
    return _default_home() / ".session-watch" / "proof-hmac.key"


def _state_root_path() -> Path:
    override = os.environ.get("SW_STATE_ROOT", "").strip()
    if override:
        return Path(override)
    return _default_home() / ".session-watch" / "state"


def load_hmac_key() -> Optional[bytes]:
    """Load the L1 HMAC key from ``AI_R_PROOF_KEY_FILE`` or the default path.

    Returns ``None`` when the key file is absent, unreadable, or empty.
    """
    path = _key_file_path()
    try:
        raw = path.read_text("utf-8").strip().encode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return raw or None


def parse_proof_token(token: str) -> Tuple[str, str]:
    """Parse ``proof:<sid>:<sha16>`` and return ``(sid, sha16)``.

    Raises ``ValueError`` on any malformed token (including tokens that embed
    an event index ``:N``).
    """
    if not isinstance(token, str) or not token:
        raise ValueError("proof token must be a non-empty string")
    parts = token.split(":")
    if len(parts) != 3 or parts[0] != "proof":
        raise ValueError(
            f"invalid proof token {token!r}: expected proof:<sid>:<16-hex>"
        )
    sid, sha16 = parts[1], parts[2]
    if not _SID_RE.match(sid):
        raise ValueError(
            f"invalid session id {sid!r} in proof token {token!r}"
        )
    if not _SHA16_RE.match(sha16):
        raise ValueError(
            f"invalid sha16 digest {sha16!r} in proof token {token!r}: expected 16 lowercase hex chars"
        )
    return sid, sha16


def _norm(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    return text.replace("\r\n", "\n").strip()


def canonical_user_text(msg: Any) -> Tuple[str, dict[str, Any]]:
    """Return ``(canonical_text, parts_metadata)`` for a :class:`Message`.

    Plain user messages produce ``msg.text.replace("\\r\\n", "\\n").strip()``
    unchanged so hashes match raw ``UserPromptSubmit`` hook inputs byte-for-byte.
    Structured composite parts (``conversation_quotes``, ``qa``, ``user_refs``)
    are appended deterministically and flagged in ``parts_metadata`` (U4).
    """
    base = _norm(getattr(msg, "text", ""))
    extra = getattr(msg, "extra", None)
    raw_quotes = (
        extra.get("conversation_quotes") if isinstance(extra, dict) else None
    )
    conv_quotes = [q for q in raw_quotes if isinstance(q, dict)] if isinstance(raw_quotes, list) else []
    qa_items = [q for q in (getattr(msg, "qa", ()) or ()) if isinstance(q, dict)]
    struct_refs = [r for r in (getattr(msg, "user_refs", ()) or ()) if isinstance(r, dict)]

    text_refs = extract_user_refs_from_text(base)
    inline_quote = "<conversation_quote" in base
    ide_or_doc_in_text = any(
        r.get("kind") == "ide_context" or "<doc " in base.lower()
        for r in text_refs
    )

    sections: list[str] = [base] if base else []
    part_kinds: list[str] = ["text"] if base else []

    if conv_quotes:
        part_kinds.append("conversation_quote")
    # Inline selections already occur in the raw turn. Appending them again
    # would invalidate proof tokens minted before the parser exposed them.
    if conv_quotes and not (isinstance(extra, dict) and extra.get("conversation_quotes_inline")):
        for q in conv_quotes:
            qt = _norm(q.get("text"))
            qc = _norm(q.get("comment"))
            if qt and qc:
                sections.append(
                    f"<conversation_quote>\n{qt}\n</conversation_quote>\n{qc}"
                )
            elif qt:
                sections.append(
                    f"<conversation_quote>\n{qt}\n</conversation_quote>"
                )
            elif qc:
                sections.append(qc)

    if qa_items:
        part_kinds.append("qa")
    # Asynchronous Codex replies already include the questions and answers.
    if qa_items and not (isinstance(extra, dict) and extra.get("qa_tool_use_id")):
        for qa in qa_items:
            q_str = _norm(qa.get("question"))
            a_str = _norm(qa.get("answer"))
            sections.append(f"<qa question={q_str!r}>\n{a_str}\n</qa>")

    if struct_refs:
        part_kinds.append("user_ref")
        for ur in struct_refs:
            kind = str(ur.get("kind") or "")
            target = str(ur.get("target") or "")
            sections.append(f"<user_ref kind={kind} target={target}>")

    if not conv_quotes and not qa_items and not struct_refs:
        canonical = base
    else:
        canonical = _norm("\n\n".join(s for s in sections if s))

    has_quotes = bool(conv_quotes) or inline_quote
    user_refs_count = len(struct_refs) + len(text_refs)
    has_attachments = any(
        r.get("kind") in ("image", "file", "attachment")
        for r in (*struct_refs, *text_refs)
    )
    composite_parts = bool(
        has_quotes or qa_items or struct_refs or ide_or_doc_in_text
    )

    parts_meta: dict[str, Any] = {
        "composite_parts": composite_parts,
        "has_quotes": has_quotes,
        "conversation_quotes_count": len(conv_quotes),
        "qa_count": len(qa_items),
        "user_refs_count": user_refs_count,
        "has_attachments": has_attachments,
        "part_kinds": part_kinds,
    }
    return canonical, parts_meta


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _compute_hmac(key_bytes: bytes, sid: str, sha256_hex: str) -> str:
    return hmac.new(
        key_bytes, f"{sid}:{sha256_hex}".encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _verify_history_chain(
    hist_path: Path,
    sid: str,
    sha256_hex: str,
    canonical_len: int,
    key_bytes: Optional[bytes],
) -> Tuple[str, Optional[str]]:
    """Verify ``history.jsonl`` chain integrity and L1 HMAC membership.

    Returns ``(verdict, reason)`` where ``verdict`` is one of
    ``"ANCHORED"``, ``"TRANSCRIPT"``, or ``"HMAC_INVALID"``.
    """
    if not hist_path.is_file():
        return "TRANSCRIPT", None
    try:
        raw_bytes = hist_path.read_bytes()
    except OSError as exc:
        return "HMAC_INVALID", f"failed to read history.jsonl: {exc}"

    raw_lines = [ln for ln in raw_bytes.split(b"\n") if ln.strip()]
    if not raw_lines:
        return "TRANSCRIPT", None

    parsed: list[Tuple[bytes, dict[str, Any]]] = []
    for raw_line in raw_lines:
        try:
            obj = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return "HMAC_INVALID", "corrupt JSON line in history.jsonl"
        if not isinstance(obj, dict):
            return "HMAC_INVALID", "non-object JSON line in history.jsonl"
        parsed.append((raw_line, obj))

    # Pre-P2 legacy session-watch logs carry ``category`` without chain fields.
    is_legacy_only = all(
        "category" in obj
        and not any(k in obj for k in ("event", "seq", "prev", "hmac"))
        for _, obj in parsed
    )
    if is_legacy_only:
        return "TRANSCRIPT", None

    expected_hmac = (
        _compute_hmac(key_bytes, sid, sha256_hex)
        if key_bytes is not None
        else None
    )
    expected_seq = 1
    expected_prev = "GENESIS"
    saw_user_prompt = False
    matched_anchor = False

    for raw_line, obj in parsed:
        seq = obj.get("seq")
        prev = obj.get("prev")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq != expected_seq:
            return "HMAC_INVALID", f"non-monotonic seq in history.jsonl (expected {expected_seq})"
        if not isinstance(prev, str) or prev != expected_prev:
            return "HMAC_INVALID", f"broken prev chain link at seq={expected_seq}"

        if obj.get("event") == "user-prompt" or "hmac" in obj:
            saw_user_prompt = True
            rec_sid = obj.get("sid")
            if not isinstance(rec_sid, str) or rec_sid != sid:
                return "HMAC_INVALID", f"sid mismatch at seq={expected_seq}"
            rec_hmac = obj.get("hmac")
            if not isinstance(rec_hmac, str) or not _SHA256_RE.match(rec_hmac):
                return "HMAC_INVALID", f"malformed hmac at seq={expected_seq}"
            if expected_hmac is not None and hmac.compare_digest(
                rec_hmac, expected_hmac
            ):
                if "len" in obj:
                    rec_len = obj.get("len")
                    if (
                        isinstance(rec_len, bool)
                        or not isinstance(rec_len, int)
                        or rec_len != canonical_len
                    ):
                        return "HMAC_INVALID", f"canonical length mismatch at seq={expected_seq}"
                matched_anchor = True

        expected_seq += 1
        expected_prev = hashlib.sha256(raw_line.strip()).hexdigest()

    if key_bytes is None:
        return "TRANSCRIPT", None
    if matched_anchor:
        return "ANCHORED", None
    if saw_user_prompt:
        return "HMAC_INVALID", "no matching HMAC anchor in history.jsonl"
    return "TRANSCRIPT", None


def _preview_80(text: str, redact: bool) -> Tuple[str, dict[str, int]]:
    if redact:
        src, counts = redact_text(text)
        src_str = src if isinstance(src, str) else text
    else:
        src_str, counts = text, {}
    single = " ".join(src_str.split())
    if len(single) > 80:
        return single[:79] + "…", counts
    return single, counts


def _parse_event_ref(ref: str) -> Tuple[str, int]:
    if not isinstance(ref, str) or ":" not in ref:
        raise ValueError(
            f"invalid event ref {ref!r}: expected <session-uuid>:<N>"
        )
    sid, _, tail = ref.rpartition(":")
    if not _SID_RE.match(sid) or not tail.isdigit():
        raise ValueError(
            f"invalid event ref {ref!r}: expected <session-uuid>:<N>"
        )
    return sid, int(tail)


def _load_session_messages(agent_lc: str, sid: str) -> list[Any]:
    parser = PARSERS[coerce_agent(agent_lc)]
    return list(parser.read_messages(sid))


def proof_mint(
    ref: str = "",
    *,
    last_user: bool = False,
    agent: Optional[str] = None,
    redact: bool = True,
) -> dict[str, Any]:
    """Mint a ``proof:<sid>:<sha16>`` token for a ``user_turn`` event.

    Primary form takes ``ref="<uuid>:<N>"``.  ``last_user=True`` is reserved
    for ``UserPromptSubmit`` hook integration where ``<N>`` is not yet known.
    """
    if last_user:
        if ref:
            if ":" in ref:
                raise ValueError(
                    f"do not include :<N> with last_user=True (got {ref!r})"
                )
            if not _SID_RE.match(ref):
                raise ValueError(f"invalid session id {ref!r}")
            session_id = ref
        else:
            detected: Optional[str] = None
            if agent is not None:
                target_agent = coerce_agent(agent)
                for cand in detect_session_candidates():
                    if cand.agent == target_agent:
                        detected = cand.session_id
                        break
            if not detected:
                detected = detect_session_id()
            if not detected:
                raise ValueError(
                    "could not detect current session_id for last_user=True"
                )
            session_id = detected
    else:
        session_id, _seq_num = _parse_event_ref(ref)

    ordered, err = _route_order(session_id, agent)
    if err is not None:
        raise ValueError(err["message"])

    resolved_agent, stream = _resolve_session_stream(session_id, ordered)
    if not stream or not resolved_agent:
        return {"error": "not_found", "id": ref or session_id}

    if last_user:
        event = next(
            (e for e in reversed(stream) if e.type == "user_turn"),
            None,
        )
        if event is None:
            return {
                "error": "not_found",
                "id": session_id,
                "message": f"no user_turn found in session {session_id}",
            }
    else:
        event = next((e for e in stream if e.id == ref), None)
        if event is None:
            return {"error": "not_found", "id": ref}

    messages = _load_session_messages(resolved_agent, session_id)
    msg_idx = event.message_index
    msg = messages[msg_idx] if 0 <= msg_idx < len(messages) else None

    if event.type != "user_turn":
        role = getattr(msg, "role", None) or "assistant"
        return {
            "error": "not_user_turn",
            "verdict": f"ROLE:{role}",
            "role": role,
            "event_id": event.id,
            "event_type": event.type,
            "agent": resolved_agent,
            "session_id": session_id,
            "message": (
                f"event {event.id} is {event.type} (ROLE:{role}), expected user_turn"
            ),
        }

    if msg is None:
        return {"error": "not_found", "id": event.id}

    canonical, parts = canonical_user_text(msg)
    sha256_hex = _sha256_hex(canonical)
    token = f"proof:{session_id}:{sha256_hex[:16]}"
    preview, redactions = _preview_80(canonical, redact=redact)

    out: dict[str, Any] = {
        "token": token,
        "event_id": event.id,
        "sha256": sha256_hex,
        "preview_80": preview,
        "agent": resolved_agent,
        "session_id": session_id,
        "ts": event.ts,
        "parts": parts,
    }
    if redactions:
        out["redactions"] = redactions
    return out


def _age_seconds(ts_iso: Optional[str]) -> Optional[int]:
    if not ts_iso:
        return None
    try:
        dt = datetime.fromisoformat(ts_iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))


def _cap_text_for_budget(
    result: dict[str, Any], raw_emitted: str, max_chars: int
) -> None:
    """Cap ``result['text']`` to ``max_chars`` AND keep JSON <= 400 tokens (U7)."""
    cap = min(max_chars, _DEFAULT_MAX_TEXT_CHARS) if max_chars > 0 else _DEFAULT_MAX_TEXT_CHARS
    truncated = False
    text = raw_emitted
    if len(text) > cap:
        text = text[: max(1, cap - 1)] + "…" if cap > 1 else text[:cap]
        truncated = True
    result["text"] = text
    result["text_truncated"] = truncated

    # Enforce U7 total output ceiling (<= 400 tokens) even on dense unicode/symbols.
    while text and estimate_tokens(json.dumps(result, ensure_ascii=False))[0] > _MAX_VERIFY_OUTPUT_TOKENS:
        next_len = max(0, len(text) - max(16, len(text) // 4))
        text = (text[: max(0, next_len - 1)] + "…") if next_len > 1 else ""
        result["text"] = text
        result["text_truncated"] = True


def proof_verify(
    token: str,
    *,
    claim: Optional[str] = None,
    agent: Optional[str] = None,
    redact: bool = True,
    max_text_chars: int = _DEFAULT_MAX_TEXT_CHARS,
) -> dict[str, Any]:
    """Verify a ``proof:<sid>:<sha16>`` token against transcript and L1 HMAC.

    Verdicts: ``ANCHORED``, ``HMAC_INVALID``, ``TRANSCRIPT``, ``ROLE:<role>``,
    ``MISMATCH``, ``NOT_FOUND``.  ``claim`` and SHA-256 are always evaluated on
    the RAW canonical text before output redaction (U2, U9).
    """
    sid, sha16 = parse_proof_token(token)
    if isinstance(max_text_chars, bool) or not isinstance(max_text_chars, int) or max_text_chars < 0:
        raise ValueError(f"max_text_chars must be a non-negative int, got {max_text_chars!r}")

    ordered, err = _route_order(sid, agent)
    if err is not None:
        raise ValueError(err["message"])

    resolved_agent, stream = _resolve_session_stream(sid, ordered)
    if not stream or not resolved_agent:
        return {
            "verdict": "NOT_FOUND",
            "anchored": False,
            "token": token,
            "session_id": sid,
            "agent": None,
            "event_id": None,
            "role": None,
            "ts": None,
            "age_sec": None,
            "sha256": None,
            "text": None,
            "text_truncated": False,
            "parts": None,
            "claim_match": False if claim is not None else None,
            "get_body_hint": None,
        }

    messages = _load_session_messages(resolved_agent, sid)

    user_event_by_idx = {
        e.message_index: e for e in stream if e.type == "user_turn"
    }
    any_event_by_idx: dict[int, Any] = {}
    for e in stream:
        any_event_by_idx.setdefault(e.message_index, e)

    matched_idx: Optional[int] = None
    matched_msg: Any = None
    matched_canonical = ""
    matched_parts: dict[str, Any] = {}
    matched_sha256 = ""

    # 1. Search user messages first.
    for idx, msg in enumerate(messages):
        if getattr(msg, "role", None) != "user":
            continue
        canonical, parts = canonical_user_text(msg)
        full_sha = _sha256_hex(canonical)
        if full_sha[:16] == sha16:
            matched_idx = idx
            matched_msg = msg
            matched_canonical = canonical
            matched_parts = parts
            matched_sha256 = full_sha
            break

    # 2. If no user message matched, check non-user roles (U8).
    if matched_msg is None:
        for idx, msg in enumerate(messages):
            role = getattr(msg, "role", None)
            if role == "user":
                continue
            canonical, parts = canonical_user_text(msg)
            full_sha = _sha256_hex(canonical)
            if full_sha[:16] == sha16:
                matched_idx = idx
                matched_msg = msg
                matched_canonical = canonical
                matched_parts = parts
                matched_sha256 = full_sha
                break

    if matched_msg is None:
        return {
            "verdict": "MISMATCH",
            "anchored": False,
            "token": token,
            "session_id": sid,
            "agent": resolved_agent,
            "event_id": None,
            "role": None,
            "ts": None,
            "age_sec": None,
            "sha256": None,
            "text": None,
            "text_truncated": False,
            "parts": None,
            "claim_match": False if claim is not None else None,
            "get_body_hint": None,
        }

    role = getattr(matched_msg, "role", None) or "unknown"
    assert matched_idx is not None
    if role == "user":
        ev = user_event_by_idx.get(matched_idx) or any_event_by_idx.get(matched_idx)
    else:
        ev = any_event_by_idx.get(matched_idx)

    event_id = ev.id if ev is not None else None
    ts_iso = ev.ts if ev is not None else None
    if ts_iso is None:
        msg_ts = to_utc_aware(getattr(matched_msg, "timestamp", None))
        ts_iso = iso(msg_ts) if msg_ts is not None else None

    reason: Optional[str] = None
    if role != "user":
        verdict = f"ROLE:{role}"
    else:
        hist_path = _state_root_path() / resolved_agent / sid / "history.jsonl"
        verdict, reason = _verify_history_chain(
            hist_path,
            sid,
            matched_sha256,
            len(matched_canonical),
            load_hmac_key(),
        )

    # U2 + U9: deterministic comparison on RAW canonical text before redaction.
    claim_match: Optional[bool] = None
    if claim is not None:
        claim_norm = _norm(claim)
        claim_match = bool(claim_norm) and (claim_norm in matched_canonical)

    if redact:
        emitted_raw, redactions = redact_text(matched_canonical)
        emitted_str = emitted_raw if isinstance(emitted_raw, str) else matched_canonical
    else:
        emitted_str, redactions = matched_canonical, {}

    out: dict[str, Any] = {
        "verdict": verdict,
        "anchored": verdict == "ANCHORED",
        "token": token,
        "event_id": event_id,
        "agent": resolved_agent,
        "session_id": sid,
        "role": role,
        "ts": ts_iso,
        "age_sec": _age_seconds(ts_iso),
        "sha256": matched_sha256,
        "text": "",
        "text_truncated": False,
        "parts": matched_parts,
        "claim_match": claim_match,
        "get_body_hint": f"get_body {event_id}" if event_id else None,
    }
    if redactions:
        out["redactions"] = redactions
    if reason:
        out["reason"] = reason

    _cap_text_for_budget(out, emitted_str, max_text_chars)
    return out
