"""System-originated Antigravity notices must survive mailbox filtering."""

import json

from ai_r.parsers import antigravity


def test_subagent_error_envelopes(tmp_path):
    intro = (
        "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
        "It is provided by the system as important information to pay attention to."
    )

    def notice(sender, body):
        return {
            "type": "SYSTEM_MESSAGE",
            "source": "SYSTEM",
            "status": "DONE",
            "content": f"{intro}\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=now "
            f"sender={sender} priority=MESSAGE_PRIORITY_HIGH content={body}\n</SYSTEM_MESSAGE>",
        }

    records = [
        notice("system", "The subagent reviewer encountered an error: code 429"),
        notice("system", "The subagent reviewer has stalled."),
        notice("peer", "The subagent reviewer has stalled."),
        notice("system", "Task completed successfully."),
    ]
    path = tmp_path / "transcript_full.jsonl"
    path.write_text("\n".join(map(json.dumps, records)))
    messages = antigravity._extract_messages_from_transcript(path)
    assert [message.text for message in messages] == [r["content"] for r in records[:2]]


def test_terminal_system_error_is_not_reported_as_completed(tmp_sessions_dir):
    from ai_r.cli.shared import _session_to_dict
    from ai_r.mcp_server import read_session

    uid = "ag-terminal"
    path = (tmp_sessions_dir / ".gemini" / "antigravity" / "brain" / uid
            / ".system_generated" / "logs" / "transcript_full.jsonl")
    path.parent.mkdir(parents=True)
    for sender, reason in (("system", "error"), ("peer", "completed")):
        record = {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "status": "DONE",
                  "content": f"[Message] timestamp=now sender={sender} priority=MESSAGE_PRIORITY_HIGH "
                             "content=The subagent reviewer has stalled."}
        user = {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "check"}
        path.write_text(json.dumps(user) + "\n" + json.dumps(record) + "\n")
        session = antigravity.read_session(uid)
        assert session.extra["stop_reason"] == reason
        assert _session_to_dict(session)["stop_reason"] == reason
        assert read_session(uid, agent="antigravity")["stop_reason"] == reason


def test_terminal_http_quota_notice_has_priority_over_pending_calls(tmp_sessions_dir):
    from ai_r.cli.shared import _session_to_dict
    from ai_r.mcp_server import read_session

    uid = "ag-http-quota"
    path = (tmp_sessions_dir / ".gemini" / "antigravity" / "brain" / uid
            / ".system_generated" / "logs" / "transcript_full.jsonl")
    path.parent.mkdir(parents=True)
    planner = {"type": "PLANNER_RESPONSE", "source": "MODEL", "tool_calls": [{"name": "read"}]}
    for content, status, reason in (
        ("HTTP 429 Too Many Requests", "DONE", "quota_exhausted"),
        ("Processed 429 entries", "DONE", "running"),
        ("Failed to open item 429", "ERROR", "error"),
        ("[Message] timestamp=now sender=peer priority=HIGH content=HTTP 429 Too Many Requests", "DONE", "running"),
    ):
        tail = {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "status": status, "content": content}
        path.write_text(json.dumps(planner) + "\n" + json.dumps(tail) + "\n")
        assert _session_to_dict(antigravity.read_session(uid))["stop_reason"] == reason
        assert read_session(uid, agent="antigravity")["stop_reason"] == reason
