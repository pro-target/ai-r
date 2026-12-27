"""Order, limit and redact quote records at the output boundary."""
from typing import Any, Dict
from ai_r.redact import merge_redaction_counts, redact_text


# Emitted-string caps (chars) — the preset's token budget.
_QUOTE_CHARS_CAP = 500
_COMMENT_CHARS_CAP = 500

def quote_response(records: list[dict[str, Any]], limit: int, redact: bool) -> dict[str, Any]:
    # Chronological order (ts ascending, undated last) — deterministic.
    records.sort(key=lambda r: (r["ts"] is None, r["ts"] or "", r["session_id"], r["message_index"]))

    total = len(records)
    by_source_kind: Dict[str, int] = {}
    for r in records:
        k = r["source_kind"]
        by_source_kind[k] = by_source_kind.get(k, 0) + 1

    truncated = False
    if limit and total > limit:
        records = records[:limit]
        truncated = True

    # Emission-time redaction + cap (F2.1): redact the FULL string first, THEN
    # cap — a secret sliced by the cap edge can never leak partially.
    redactions: dict[str, int] = {}
    for r in records:
        fields = [
            ("quote", r.pop("_raw_quote"), _QUOTE_CHARS_CAP),
            ("comment", r.pop("_raw_comment"), _COMMENT_CHARS_CAP),
        ]
        if "request" in r:
            fields.append(("request", r["request"], _COMMENT_CHARS_CAP))
        for field, raw, cap in fields:
            emit = raw
            if redact:
                emit, counts = redact_text(raw)
                if counts:
                    merge_redaction_counts(redactions, counts)
            if len(emit) > cap:
                emit = emit[:cap] + "…"
            r[field] = emit
        if redact:
            new_val, counts = redact_text(r.get("session_title"))
            if counts:
                r["session_title"] = new_val
                merge_redaction_counts(redactions, counts)

    response: dict[str, Any] = {
        "quotes": records,
        "count": total,
        "by_source_kind": by_source_kind,
        "truncated": truncated,
    }
    if redactions:
        response["redactions"] = redactions
    return response
