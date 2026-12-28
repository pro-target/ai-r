"""Interactive question→answer extraction across agents.

Verifies that the user's reply to an interactive agent question
(Claude ``AskUserQuestion``, Codex ``request_user_input``, OpenCode
``question``) is recovered as a *pair* — the question text paired with
the chosen answer — on :attr:`ai_r.parsers.models.Message.qa`, and that
the pair survives the MCP ``read_session`` projection.

Agents whose session format carries no structured interactive-question
record (Pi, Antigravity) are asserted to never emit ``qa`` (explicit
"format does not support this" coverage), so a future regression that
silently starts/stops emitting is caught.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ai_r.parsers import claude, codex, opencode, antigravity, pi
from ai_r.mcp_server import _project_messages
from ai_r.dossier import dossier
from ai_r.proof import canonical_user_text


# ---------------------------------------------------------------------------
# Claude — AskUserQuestion (answer lives only in the tool_result string)
# ---------------------------------------------------------------------------


def test_claude_qa_pair(fake_claude_session_with_ask: Path, tmp_sessions_dir: Path) -> None:
    base = str(tmp_sessions_dir / ".claude" / "projects")
    msgs = claude.read_messages("claude-ask-1", base_dir=base)
    qa_msgs = [m for m in msgs if m.qa]
    assert len(qa_msgs) == 1
    entry = qa_msgs[0].qa[0]
    assert entry["question"] == "Which approach?"
    assert entry["answer"] == "Option B"
    # Options are recovered from the AskUserQuestion call and joined back
    # to the answer parsed from the result string.
    assert entry["options"] == ("Option A", "Option B")


def test_claude_qa_strips_internal_keys(
    fake_claude_session_with_ask: Path, tmp_sessions_dir: Path
) -> None:
    base = str(tmp_sessions_dir / ".claude" / "projects")
    msgs = claude.read_messages("claude-ask-1", base_dir=base)
    for m in msgs:
        for tu in m.tool_use:
            assert not any(k.startswith("_") for k in tu)
        for tr in m.tool_result:
            assert not any(k.startswith("_") for k in tr)


def test_claude_no_ask_no_qa(
    fake_claude_session_with_tools: Path, tmp_sessions_dir: Path
) -> None:
    base = str(tmp_sessions_dir / ".claude" / "projects")
    msgs = claude.read_messages("claude-tools-1", base_dir=base)
    assert all(m.qa == () for m in msgs)


# ---------------------------------------------------------------------------
# Codex — request_user_input (answers keyed by question id in the output)
# ---------------------------------------------------------------------------


def test_codex_qa_pair(fake_codex_session_with_ask: Path, tmp_sessions_dir: Path) -> None:
    base = str(tmp_sessions_dir / ".codex" / "sessions")
    msgs = codex.read_messages("codex-ask-1", base_dir=base)
    qa_msgs = [m for m in msgs if m.qa]
    assert len(qa_msgs) == 1
    entry = qa_msgs[0].qa[0]
    assert entry["question"] == "Which mode?"
    assert entry["answer"] == "Safe"
    assert entry["options"] == ("Fast", "Safe")


def _async_form(path: Path, *, ack=True, reply=True, changed=None, duplicate=False,
                early=False, partial=False, repeated_call=False, conflict=None):
    questions = [
        {"title": "Which mode?", "options": ["Fast", "Safe"]},
        {"title": "Publish?", "options": ["Yes", "No"]},
    ]
    items = [
        {"questionItemId": json.dumps(["request_user_input_async", "call_form", index]),
         "question": q["title"], "answer": answer}
        for index, (q, answer) in enumerate(zip(questions, ["Safe", "No"]))
    ]
    if changed:
        items[0].update(changed)
    if partial:
        items.pop()
    body = f"<send_user_message_question_reply>\n{json.dumps(items[::-1])}\n</send_user_message_question_reply>"
    records = [
        {"type": "function_call", "name": "request_user_input_async", "call_id": "call_form",
         "arguments": json.dumps({"questions": questions})},
        {"type": "function_call_output", "call_id": "call_form",
         "output": json.dumps(ack if isinstance(ack, dict) else {"accepted": ack})},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Waiting"}]},
    ]
    if repeated_call:
        records.insert(0, records[0])
    if conflict == "ack":
        records[1]["output"] = '{"accepted":false,"accepted":true}'
    if conflict == "answer":
        body = body.replace('"answer": "Safe"', '"answer": "Fast", "answer": "Safe"')
    if conflict == "input":
        records[0]["arguments"] = records[0]["arguments"].replace('"questions":', '"questions": [], "questions":')
    if conflict == "call":
        records.append({**records[0], "name": "request_user_input"})
    if conflict == "result_before":
        records.insert(0, records[1])
    if conflict == "sync_before":
        records[:0] = [
            {**records[0], "name": "request_user_input",
             "arguments": json.dumps({"questions": [{"id": "choice", "question": "First?"}]})},
            {**records[1], "output": json.dumps({"answers": {"choice": {"answers": ["Yes"]}}})},
        ]
    if reply:
        response = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": body}]}
        records.insert(1 if early else len(records), response)
        if duplicate:
            records.append(records[-1])
        if conflict == "reply_before":
            records.insert(0, response)
    with path.open("a") as f:
        for payload in records:
            print(json.dumps({"type": "response_item", "payload": payload}), file=f)
    return body


def test_codex_async_form_links_original_reply_without_changing_proof(fake_codex_session):
    body = _async_form(fake_codex_session)
    messages = codex.read_messages("test-codex-1")
    reply = messages[-1]
    assert reply.text == body
    assert reply.qa == (
        {"question": "Which mode?", "options": ("Fast", "Safe"), "answer": "Safe"},
        {"question": "Publish?", "options": ("Yes", "No"), "answer": "No"},
    )
    assert not messages[-3].qa
    projected = _project_messages(messages)[-1]
    assert projected["qa"][0]["answer"] == "Safe"
    assert projected["content"] == body
    canonical, parts = canonical_user_text(reply)
    assert canonical == body and parts["qa_count"] == 2
    block, = dossier("test-codex-1", agent="codex", chain_hops=0)["sessions"]
    pairs = block["ask_pairs"]
    assert [p["_answer_text"] for p in pairs] == ["Safe", "No"]
    assert all(p["tool_use_id"] == "call_form" and p["message_index"] == 2 for p in pairs)
    assert all(p["answer_message_index"] == len(messages) - 1 for p in pairs)


@pytest.mark.parametrize("case", [
    {"reply": False}, {"ack": False}, {"duplicate": True},
    {"early": True}, {"partial": True}, {"repeated_call": True},
    {"ack": {"accepted": True, "answers": ["No"]}},
    {"conflict": "ack"}, {"conflict": "input"}, {"conflict": "answer"},
    {"conflict": "call"},
    {"conflict": "reply_before"}, {"conflict": "result_before"},
    {"changed": {"question": "Different?"}}, {"changed": {"answer": " "}},
    {"changed": {"questionItemId": '["request_user_input_async","call_form",1]'}},
    {"changed": {"questionItemId": '["request_user_input_async","other",0]'}},
    {"changed": {"questionItemId": "malformed"}},
])
def test_codex_async_form_does_not_infer_an_answer(fake_codex_session, case):
    _async_form(fake_codex_session, **case)
    assert not any(m.qa for m in codex.read_messages("test-codex-1"))


@pytest.mark.parametrize("case", [{"repeated_call": True}, {"conflict": "call"}])
def test_codex_ambiguous_form_keeps_both_questions(fake_codex_session, case):
    _async_form(fake_codex_session, **case)
    block, = dossier("test-codex-1", agent="codex", chain_hops=0)["sessions"]
    assert len(block["ask_pairs"]) == 2
    assert all(pair["_answer_text"] is None for pair in block["ask_pairs"])


def test_codex_reused_id_keeps_prior_answer_only(fake_codex_session):
    _async_form(fake_codex_session, conflict="sync_before")
    block, = dossier("test-codex-1", agent="codex", chain_hops=0)["sessions"]
    assert [pair["_answer_text"] for pair in block["ask_pairs"]] == ["Yes", None]


def test_codex_no_ask_no_qa(
    fake_codex_session_with_tools: Path, tmp_sessions_dir: Path
) -> None:
    base = str(tmp_sessions_dir / ".codex" / "sessions")
    msgs = codex.read_messages("codex-tools-1", base_dir=base)
    assert all(m.qa == () for m in msgs)


# ---------------------------------------------------------------------------
# OpenCode — question tool (answers parallel to questions in metadata)
# ---------------------------------------------------------------------------


def test_opencode_qa_pair(fake_opencode_db_with_ask: Path) -> None:
    msgs = opencode.read_messages("oc-ask-1", override=str(fake_opencode_db_with_ask))
    qa_msgs = [m for m in msgs if m.qa]
    assert len(qa_msgs) == 1
    qa = qa_msgs[0].qa
    assert len(qa) == 2
    assert qa[0]["question"] == "Scope?"
    assert qa[0]["answer"] == "Small"
    assert qa[0]["options"] == ("Small", "Big")
    # Multi-select: both chosen labels are joined.
    assert qa[1]["question"] == "Extras?"
    assert qa[1]["answer"] == "Tests | Docs"


def test_opencode_no_ask_no_qa(fake_opencode_db_with_tools: Path) -> None:
    msgs = opencode.read_messages(
        "oc-tools-1", override=str(fake_opencode_db_with_tools)
    )
    assert all(m.qa == () for m in msgs)


# ---------------------------------------------------------------------------
# Pi / Antigravity — format does not carry structured interactive questions
# ---------------------------------------------------------------------------


def test_pi_format_has_no_qa(
    fake_pi_session_with_tools: Path, tmp_sessions_dir: Path
) -> None:
    base = str(tmp_sessions_dir / ".pi" / "agent" / "sessions")
    msgs = pi.read_messages("pi-tools-1", base_dir=base)
    assert all(m.qa == () for m in msgs)


def test_antigravity_format_has_no_qa(
    fake_antigravity_brain_with_transcript: Path, tmp_sessions_dir: Path
) -> None:
    brain = fake_antigravity_brain_with_transcript
    msgs = antigravity.read_messages("ag-tools-1", base_dir=str(brain.parent))
    assert all(m.qa == () for m in msgs)


# ---------------------------------------------------------------------------
# MCP projection — the pair survives read_session's {role, content} output
# ---------------------------------------------------------------------------


def test_mcp_projection_surfaces_claude_qa(
    fake_claude_session_with_ask: Path, tmp_sessions_dir: Path
) -> None:
    base = str(tmp_sessions_dir / ".claude" / "projects")
    projected = _project_messages(claude.read_messages("claude-ask-1", base_dir=base))
    qa_dicts = [p for p in projected if "qa" in p]
    assert len(qa_dicts) == 1
    # Structured pair attached to the message dict.
    assert qa_dicts[0]["qa"][0] == {
        "question": "Which approach?",
        "options": ["Option A", "Option B"],
        "answer": "Option B",
    }
    # And the readable rendering carries BOTH question and answer in content,
    # so a bare answer is never surfaced alone.
    assert "Which approach?" in qa_dicts[0]["content"]
    assert "Option B" in qa_dicts[0]["content"]


def test_mcp_projection_surfaces_codex_tool_role_qa(
    fake_codex_session_with_ask: Path, tmp_sessions_dir: Path
) -> None:
    """Codex records the answer on a tool-role record; it must still surface."""
    base = str(tmp_sessions_dir / ".codex" / "sessions")
    projected = _project_messages(codex.read_messages("codex-ask-1", base_dir=base))
    qa_dicts = [p for p in projected if "qa" in p]
    assert len(qa_dicts) == 1
    # The tool-role answer record is relabelled "user" (it is the user's reply).
    assert qa_dicts[0]["role"] == "user"
    assert qa_dicts[0]["qa"][0]["question"] == "Which mode?"
    assert qa_dicts[0]["qa"][0]["answer"] == "Safe"


def test_mcp_projection_surfaces_opencode_qa(fake_opencode_db_with_ask: Path) -> None:
    projected = _project_messages(
        opencode.read_messages("oc-ask-1", override=str(fake_opencode_db_with_ask))
    )
    qa_dicts = [p for p in projected if "qa" in p]
    assert len(qa_dicts) == 1
    answers = {e["question"]: e["answer"] for e in qa_dicts[0]["qa"]}
    assert answers == {"Scope?": "Small", "Extras?": "Tests | Docs"}
