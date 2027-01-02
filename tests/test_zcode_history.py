"""Regression coverage for ZCode sliding snapshots and empty error turns."""
import json
import sqlite3
from contextlib import closing

import pytest

from ai_r.parsers import zcode


@pytest.mark.parametrize("output,expected", [("", "[1308] quota"), ("partial", "partial")])
def test_error_result_with_empty_output(fake_zcode_db, output, expected):
    from ai_r.events import get_body, query

    sid = "sess_test-zc-2-sub"
    part = {"type": "tool", "tool": "Bash", "callID": "quota-call",
            "state": {"status": "error", "input": {"command": "test"},
                      "output": output, "error": "[1308] quota"}}
    with closing(sqlite3.connect(fake_zcode_db)) as db, db:
        db.execute(
            "INSERT INTO part SELECT 'err-part',id,session_id,time_created,time_updated,?,1 "
            "FROM message WHERE session_id=?", (json.dumps(part), sid))
    event, = query(agent="zcode", session=sid, type="tool_call")
    result = get_body(event["id"], agent="zcode", tool_result=True)
    assert result["body"] == expected
    assert result["is_error"] is True
    assert result["tool_use_id"] == "quota-call"


@pytest.mark.parametrize(("windows", "expected"), [
    ([("tail", 163, "abc"), ("tail", 164, "bcd")], "abcd"),
    ([("tail", 111, "abc"), ("delta", 114, "d"), ("tail", 113, "cde"),
      ("delta", 116, ""), ("tail", 113, "cde")], "abcde"),
    ([("tail", 45, "abc"), ("delta", 48, "d"), ("tail", 47, "cde"),
      ("tail", 47, "cde"), ("delta", 49, "X")], "abcdX"),
    ([("full", 0, "abc"), ("tail", 1, "bcd"), ("tail", 2, "cdd")], "abcdd"),
    ([("tail", 50, "abc"), ("tail", 49, "zabc"), ("delta", 51, "d")], "zad"),
    ([("tail", 50, "abc"), ("full", 0, "x"), ("delta", 1, "y")], "xy"),
    ([("tail", 50, "abc"), ("tail", 10**9, "z"), ("delta", 10**9, "y")], "abcy"),
])
def test_zcode_history_windows(tmp_sessions_dir, windows, expected):
    path = tmp_sessions_dir / ".zcode/cli/rollout" / "model-io-sess_history.jsonl"
    rows = []
    for kind, offset, texts in windows:
        rows.append(json.dumps({"request": {
            "messagesKind": kind, "messageOffset": offset,
            "messageCount": offset + len(texts),
            "messages": [{"role": "user", "content": t} for t in texts],
        }}))
    path.write_text("\n".join(rows))
    assert [m.text for m in zcode.read_messages("sess_history")] == list(expected)


@pytest.mark.parametrize(("role", "text", "detail", "expected"), [
    ("assistant", "", "[1308] quota", "[1308] quota"),
    ("assistant", "partial", "[1308] quota", "partial"),
    ("assistant", "", {"unexpected": 1}, ""),
    ("assistant", "", "  ", ""),
    ("user", "", "[1308] quota", ""),
])
def test_zcode_error_text(fake_zcode_db, role, text, detail, expected):
    sid = "sess_test-zc-2-sub"
    error = {"name": "AiSdkModelAdapterError", "data": {"message": detail}}
    data = json.dumps({"role": role, "error": error})
    conn = sqlite3.connect(fake_zcode_db)
    try:
        with conn:
            conn.execute("UPDATE message SET data=? WHERE session_id=?", (data, sid))
            if text:
                conn.execute(
                    "INSERT INTO part SELECT 'test-error', id, session_id, "
                    "time_created, time_updated, ?, 1 FROM message WHERE session_id=?",
                    (json.dumps({"type": "text", "text": text}), sid),
                )
    finally:
        conn.close()
    msg, = zcode.read_messages(sid)
    assert msg.text == expected
    assert msg.extra["error"] == error
