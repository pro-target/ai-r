"""Codex Desktop selection envelopes shared by both user record formats."""
import json
import re


def _response_annotations(text: str) -> dict:
    """Read a leading Desktop envelope, keeping each annotation in array order."""
    header, marker, tail = text.partition("\n<response-annotations>\n")
    if not marker or not (header == "# Response annotations:" or header.startswith(
        "# Response annotations:\nEach item contains text selected from an earlier Codex response"
    )):
        return {}
    if "```" in header or "\n## " in header:
        return {}
    raw = tail.lstrip()
    try:
        items, end = json.JSONDecoder().raw_decode(raw)
    except (ValueError, RecursionError):
        return {}
    footer = raw[end:]
    match = re.match(r"^[ \t]*\n</response-annotations>\n+## My request:(?:\n|$)", footer)
    if not match or not isinstance(items, list):
        return {}
    quotes = []
    for item in items:
        if not isinstance(item, dict):
            return {}
        selection, comment = item.get("text", ""), item.get("annotation", "")
        if not isinstance(selection, str) or not isinstance(comment, str):
            return {}
        if selection or comment:
            quotes.append({"text": selection, "comment": comment})
    if not quotes:
        return {}
    return {
        "conversation_quotes": quotes,
        "conversation_quotes_inline": True,
        "annotation_request": footer[match.end():].strip(),
    }


def _selection_metadata(text: str) -> dict:
    """Project a Codex Desktop selection envelope without rewriting the turn."""
    if text.lstrip().startswith("# Response annotations:"):
        return _response_annotations(text.lstrip().replace("\r\n", "\n"))
    if not text.lstrip().startswith("# Selected text:"):
        return {}
    context, boundary, comment = text.strip().replace("\r\n", "\n").partition(
        "\n## My request for Codex:\n"
    )
    if not boundary or not comment.strip():
        return {}
    header, *parts = re.split(r"^## Selection ([0-9]+)\n", context, flags=re.MULTILINE)
    if header.strip() != "# Selected text:" or not parts:
        return {}
    quotes: list[dict[str, str]] = []
    for number, selection in zip(parts[::2], parts[1::2]):
        if number != str(len(quotes) + 1) or not selection.strip():
            return {}
        quotes.append({"text": selection.strip(), "comment": comment.strip()})
    return {"conversation_quotes": quotes, "conversation_quotes_inline": True}
