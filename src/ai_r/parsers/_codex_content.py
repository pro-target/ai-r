"""Codex response content and delivery metadata."""
from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from ..user_refs import make_user_ref
from .models import Message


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


def agent_message(payload: dict, timestamp: Optional[datetime]) -> Message:
    """Keep the envelope, without copying the encrypted part into the message."""
    content = payload.get("content")
    encrypted = isinstance(content, list) and any(
        isinstance(part, dict) and part.get("type") == "encrypted_content"
        for part in content
    )
    extra = {"type": "agent_message", "author": payload.get("author"),
             "recipient": payload.get("recipient"), "encrypted": encrypted}
    return Message(role="assistant", text=_codex_message_text(payload), timestamp=timestamp, extra=extra)
