"""Build query rows and mask their emitted copies after filtering and sorting."""
from __future__ import annotations

from typing import Any, List, Optional, Sequence

from ai_r.events._common import Event
from ai_r.redact import merge_redaction_counts, redact_text, redact_value


def _ref_value(refs: Sequence[dict], key: str) -> Optional[Any]:
    """Return the first ``refs[*][key]`` value, or ``None``."""
    for r in refs:
        if key in r:
            return r[key]
    return None


def _copy_ref(ref: dict) -> dict:
    """Copy one ref, deep-copying a nested ``user_ref`` payload.

    ``dict(ref)`` is a shallow copy — fine for the flat ``tool``/``file``/
    ``tool_resolved`` refs, but a ``user_ref`` nests a mutable
    ``{kind,target,origin}`` payload that emission-time redaction rewrites in
    place; sharing it would leak the mask back into the source
    :class:`Event`.  Copy that one payload a level deeper so the raw stored
    ref stays untouched (redaction is emission-only, F2.1).
    """
    out = dict(ref)
    if isinstance(out.get("user_ref"), dict):
        out["user_ref"] = dict(out["user_ref"])
    return out


def _event_to_dict(event: Event) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": event.id,
        "session_id": event.session_id,
        "agent": event.agent,
        "ts": event.ts,
        "type": event.type,
        "text": event.text,
        "refs": [_copy_ref(r) for r in event.refs],
        "source": event.source,
        "sha256": event.sha256,
        "message_index": event.message_index,
    }
    # F3.1: hoist the wrapper classification out of refs so downstream
    # ``aggregate(group_by="tool_kind")`` works on query rows directly.
    # Only tool_call events carry these; other event types are unchanged.
    kind = _ref_value(event.refs, "tool_kind")
    if kind is not None:
        out["tool_kind"] = kind
    path = _ref_value(event.refs, "file")
    if path is not None and kind in ("edit", "write"):
        out["file"] = path
    resolved = _ref_value(event.refs, "tool_resolved")
    if resolved is not None:
        out["tool_resolved"] = resolved
    # Model dimension: emitted only when the format recorded one (mirrors
    # the tool_kind hoisting — no-signal events keep the base shape), so
    # ``aggregate(group_by="model")`` works on query rows directly and a
    # row without a signal folds into the honest "(unknown)" bucket.
    if event.model is not None:
        out["model"] = event.model
    # User references (F: user_ref dimension): hoist the payloads and their
    # kinds out of refs so ``aggregate(group_by="user_ref_kinds")`` works on
    # rows directly — mirrors the tool_kind hoist, emitted ONLY when the event
    # carries one so a no-signal row keeps the base shape.  The hoisted list
    # points at the SAME payload objects as the copied ``refs`` mirror above,
    # so emission-time redaction masks both in one pass (never the source).
    urefs = [r["user_ref"] for r in out["refs"] if "user_ref" in r]
    if urefs:
        out["user_refs"] = urefs
        out["user_ref_kinds"] = sorted(
            {u["kind"] for u in urefs if u.get("kind")}
        )
    # Thinking hint: a bare ``True`` marker (never ``False``) so a consumer can
    # tell "this assistant turn reasoned before answering" without re-reading
    # the session — no-signal turns keep the base shape.
    if event.has_thinking:
        out["has_thinking"] = True
    if event.agent_message is not None:
        out["agent_message"] = event.agent_message.copy()
    origin = _ref_value(event.refs, "origin")
    if origin is not None:
        out["origin"] = origin
    return out


def _redact_events(
    event_dicts: List[dict[str, Any]],
    redactions_out: Optional[dict[str, int]],
) -> None:
    """Mask emitted copies after filtering, sorting and limiting raw events."""
    for ev in event_dicts:
        if "agent_message" in ev:
            ev["agent_message"], counts = redact_value(ev["agent_message"])
            if counts and redactions_out is not None:
                merge_redaction_counts(redactions_out, counts)
        for field in ("text", "intent", "tool_resolved"):
            val = ev.get(field)
            if not isinstance(val, str) or not val:
                continue
            new_val, counts = redact_text(val)
            if counts:
                ev[field] = new_val
                if redactions_out is not None:
                    merge_redaction_counts(redactions_out, counts)
                # Keep the refs mirror consistent with the hoisted field.
                if field == "tool_resolved":
                    for ref in ev.get("refs") or ():
                        if isinstance(ref, dict) and field in ref:
                            ref[field] = new_val
        # A ``user_ref.target`` can carry a secret (a URL with a token), so
        # run it through the SAME ``redact_text``.  The ``refs`` mirror and the
        # hoisted ``user_refs`` list share ONE payload object (see
        # ``_event_to_dict``), so masking the refs entry masks both — no
        # double pass, no double count.  ``kind``/``origin`` are closed
        # vocabularies and never masked.
        for ref in ev.get("refs") or ():
            if not isinstance(ref, dict):
                continue
            for field in ("title", "path", "task_key"):
                if isinstance(ref.get(field), str):
                    ref[field], counts = redact_text(ref[field])
                    if counts and redactions_out is not None:
                        merge_redaction_counts(redactions_out, counts)
            if isinstance(ref.get("file"), str):
                safe, counts = redact_text(ref["file"])
                ref["file"] = safe
                if "file" in ev:
                    ev["file"] = safe
                if counts and redactions_out is not None:
                    merge_redaction_counts(redactions_out, counts)
            if "user_ref" in ref:
                _redact_user_ref_target(ref["user_ref"], redactions_out)


def _redact_user_ref_target(
    payload: Any,
    redactions_out: Optional[dict[str, int]],
) -> None:
    """Mask a secret in one ``user_ref`` payload's ``target``, in place."""
    if not isinstance(payload, dict):
        return
    target = payload.get("target")
    if not isinstance(target, str) or not target:
        return
    new_val, counts = redact_text(target)
    if counts:
        payload["target"] = new_val
        if redactions_out is not None:
            merge_redaction_counts(redactions_out, counts)
