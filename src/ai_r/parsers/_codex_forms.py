"""Correlate asynchronous Codex forms without adding or rewriting turns."""
from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

from ._common import _qa_entry, _qa_options_from_question
from .models import Message

_TOOL = "request_user_input_async"
_OPEN = "<send_user_message_question_reply>"
_CLOSE = "</send_user_message_question_reply>"


def _unique_fields(items: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(items)
    if len(fields) != len(items):
        raise ValueError("Duplicate form field")
    return fields


def _decode(text: str) -> Any:
    return json.loads(text, object_pairs_hook=_unique_fields)


def _reply(text: str) -> tuple[str, dict[int, dict[str, Any]]] | None:
    body = text.strip()
    if not body.startswith(_OPEN) or not body.endswith(_CLOSE):
        return None
    try:
        items = _decode(body[len(_OPEN):-len(_CLOSE)])
        if not isinstance(items, list) or not items:
            return None
        answers: dict[int, dict[str, Any]] = {}
        call_id = ""
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("questionItemId"), str):
                return None
            key = _decode(item["questionItemId"])
            if not isinstance(key, list) or len(key) != 3 or key[0] != _TOOL:
                return None
            _, item_call_id, position = key
            if not isinstance(item_call_id, str) or not item_call_id or (call_id and item_call_id != call_id):
                return None
            if type(position) is not int or position < 0 or position in answers:
                return None
            call_id = item_call_id
            answers[position] = item
        return call_id, answers
    except (ValueError, RecursionError):
        return None


def _pairs(form: object, answers: dict[int, dict[str, Any]]) -> tuple[dict, ...]:
    questions = form.get("questions") if isinstance(form, dict) else None
    if not isinstance(questions, list) or set(answers) != set(range(len(questions))):
        return ()
    pairs = []
    for position, question in enumerate(questions):
        item = answers[position]
        title = question.get("title") if isinstance(question, dict) else None
        answer = item.get("answer")
        if not isinstance(title, str) or not title.strip() or title != item.get("question"):
            return ()
        if not isinstance(answer, str) or not answer.strip():
            return ()
        pairs.append(_qa_entry(title, _qa_options_from_question(question), answer))
    return tuple(pairs)


def link_async_forms(messages: list[Message]) -> None:
    """Only a unique reply after an acknowledged call may supply answers."""
    seen: set[str] = set()
    forms: dict[str, object] = {}
    acknowledged: set[str] = set()
    replies: dict[str, tuple[int, dict[int, dict[str, Any]]]] = {}
    for index, msg in enumerate(messages):
        for call in msg.tool_use:
            call_id = call.get("tool_use_id")
            if not isinstance(call_id, str) or not call_id:
                continue
            if call_id in seen:
                forms.pop(call_id, None)
                continue
            seen.add(call_id)
            if call.get("name") != _TOOL:
                continue
            try:
                forms[call_id] = _decode(call["input"])
            except (ValueError, RecursionError):
                continue
        for result in msg.tool_result:
            call_id = result.get("tool_use_id")
            if not isinstance(call_id, str):
                continue
            seen.add(call_id)
            if call_id not in forms:
                continue
            if call_id in acknowledged or result.get("is_error"):
                forms.pop(call_id)
                continue
            try:
                ack = _decode(result["content"])
            except (ValueError, RecursionError):
                ack = None
            if isinstance(ack, dict) and ack.get("accepted") is True and set(ack) == {"accepted"}:
                acknowledged.add(call_id)
            else:
                forms.pop(call_id)
        if msg.role != "user" or not msg.text.lstrip().startswith(_OPEN):
            continue
        reply = _reply(msg.text)
        if reply is None:
            continue
        call_id, answers = reply
        seen.add(call_id)
        if call_id in replies or call_id not in acknowledged:
            forms.pop(call_id, None)
        else:
            replies[call_id] = (index, answers)

    for call_id, (index, answers) in replies.items():
        form = forms.get(call_id)
        if form is None:
            continue
        pairs = _pairs(form, answers)
        if pairs:
            msg = messages[index]
            messages[index] = replace(msg, qa=pairs, extra={**msg.extra, "qa_tool_use_id": call_id})
