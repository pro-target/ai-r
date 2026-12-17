"""Isolation and provenance at the public history boundary."""
import json
import sqlite3
from pathlib import Path

import pytest

from ai_r.events import query
from ai_r.parsers import opencode, zcode


def test_opencode_isolates_default_and_snap_roots(tmp_path, tmp_sessions_dir, monkeypatch):
    host = tmp_path / "other-home"
    monkeypatch.setenv("HOME", str(host))
    paths = [Path(".local/share/opencode/opencode.db"),
             Path("snap/code/1/.local/share/opencode/opencode.db"),
             Path("snap/opencode/2/.local/share/opencode/opencode.db")]
    for path in paths:
        (host / path).parent.mkdir(parents=True)
        (host / path).touch()
    assert opencode.source_roots() == [str(tmp_sessions_dir / paths[0])]
    for path in paths:
        (tmp_sessions_dir / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_sessions_dir / path).touch()
    expected = [str(tmp_sessions_dir / path) for path in paths]
    assert opencode.source_roots() == expected
    monkeypatch.setenv("OPENCODE_DB", str(host / paths[0]))
    assert opencode.source_roots() == [str(host / paths[0]), *expected]


@pytest.mark.parametrize(("source", "expected"), [
    ("system", "harness"), ("agent_runtime", "harness"),
    ("real_user", "human"), ("unknown", "ambiguous"), (True, "ambiguous"),
])
def test_zcode_user_turn_origin(fake_zcode_db, source, expected):
    sid = "sess_test-zc-2-sub"
    data = {"role": "user", "semantics": {"origin": source}}
    text = "Ordinary looking instruction."
    conn = sqlite3.connect(fake_zcode_db)
    try:
        with conn:
            conn.execute("UPDATE message SET data=? WHERE session_id=?", (json.dumps(data), sid))
            conn.execute(
                "INSERT INTO part SELECT 'source', id, session_id, time_created, "
                "time_updated, ?, 1 FROM message WHERE session_id=?",
                (json.dumps({"type": "text", "text": text}), sid),
            )
    finally:
        conn.close()
    msg, = zcode.read_messages(sid)
    assert msg.extra["semantics"]["origin"] == source
    turn, = query(type="user_turn", session=sid, agent="zcode")
    assert turn["text"] == text
    assert turn.get("origin") == expected
    if expected:
        assert {"origin": expected} in turn["refs"]


def test_system_message_is_not_a_user_verdict():
    from ai_r.outcome import session_outcome
    from ai_r.parsers import AgentName, Message

    messages = [
        Message(role="user", text="почини баг"),
        Message(role="assistant", text="Готово."),
        Message(role="user", text="всё работает, спасибо"),
        Message(role="user", text="не работает, опять ошибка",
                extra={"semantics": {"origin": "system"}}),
    ]
    assert session_outcome(messages, AgentName.ZCODE)["user_verdict"] == "positive"
