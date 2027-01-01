"""Public filtering and audit surfaces use the same normalized rows."""
import json

import pytest

from ai_r import mcp_server
from ai_r.cli import main
from ai_r.events import aggregate, query


@pytest.fixture
def audit_session(tmp_sessions_dir):
    sid = "audit-origin-demo"
    path = tmp_sessions_dir / ".claude" / "projects" / "repo" / (sid + ".jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    tools = [{"type": "tool_use", "id": str(i), "name": name,
              "input": {"file_path": "/repo/demo.py", "content": "x"}}
             for i, name in enumerate(("Write", "Edit"))]
    rows = [("user", "Check this file"), ("user", "<task-notification>done</task-notification>"),
            ("assistant", tools)]
    path.write_text("".join(json.dumps({
        "type": role, "sessionId": sid, "timestamp": f"2026-07-19T12:00:0{i}Z",
        "message": {"role": role, "content": content},
    }) + "\n" for i, (role, content) in enumerate(rows)))
    return sid


def test_file_grouping(audit_session):
    rows = query(agent="claude", session=audit_session, type="tool_call")
    assert [r["file"] for r in rows] == ["/repo/demo.py"] * 2
    assert aggregate(rows, group_by="file")["groups"] == [{"group": "/repo/demo.py", "count": 2}]


def test_claude_queued_notifications(audit_session, tmp_sessions_dir, capsys):
    from ai_r.parsers import claude

    path = next(tmp_sessions_dir.rglob("*.jsonl"))
    scope = dict(agent="claude", session=audit_session)
    before = query(**scope)
    rows = path.read_text().splitlines()
    prompt = "<task-notification><task-id>worker</task-id>finished</task-notification>"
    entry = {"type": "queued_command", "commandMode": "task-notification", "prompt": prompt}
    extra = [
        {"type": "queue-operation", "operation": "enqueue", "content": prompt},
        {"type": "queue-operation", "operation": "dequeue", "content": prompt},
        {"type": "attachment", "attachment": dict(entry, commandMode="prompt")},
        {"type": "attachment", "attachment": dict(entry, prompt=[])},
        {"type": "attachment", "attachment": dict(entry, prompt=" ")},
        {"type": "attachment", "attachment": entry},
    ]
    rows[2:2] = [json.dumps(dict(row, timestamp="2026-07-19T12:00:01.5Z")) for row in extra]
    path.write_text("\n".join(rows) + "\n")
    session = claude.read_session(audit_session)
    messages = claude.read_messages(audit_session)
    assert session.message_count == len(messages) == 4
    assert [m.text for m in messages if m.text][-1] == prompt
    assert [m.text for m in claude.read_session_incremental(audit_session)[0]] == [
        m.text for m in messages
    ]
    assert [r["text"] for r in query(**scope, origin="human")] == ["Check this file"]
    notices = query(**scope, origin="harness")
    assert [r["text"] for r in notices] == [messages[1].text, prompt]
    assert notices[-1]["id"].startswith(f"{audit_session}:tn")
    assert [(r["id"], r["sha256"]) for r in query(**scope) if r != notices[-1]] == [
        (r["id"], r["sha256"]) for r in before
    ]
    assert query(**scope, relative_to=before[-1]["id"], direction="prev", n=2) == notices
    assert query(**scope, relative_to=notices[-1]["id"], direction="prev", n=1) == notices[:1]
    assert mcp_server.get_body(notices[-1]["id"], agent="claude")["text"] == prompt
    assert main(["get-body", notices[-1]["id"], "--agent", "claude", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["text"] == prompt
    notice = mcp_server.read_session(audit_session, agent="claude")["messages"][2]
    assert notice["content"] == prompt and notice["origin"] == "harness"
    tools = query(**scope, type="tool_call", with_intent=True)
    assert [row["id"] for row in tools] == [r["id"] for r in before[-2:]]
    assert all(row["intent"] == "Check this file" for row in tools)
    # A second delivery before the first one must not hijack its saved link.
    second = json.dumps(dict(extra[-1], attachment=dict(entry, prompt="Second result")))
    rows.insert(-2, second)
    path.write_text("\n".join(rows) + "\n")
    updated = query(**scope, origin="harness")
    assert len(updated) == 3 and len({r["id"] for r in updated}) == 3
    assert mcp_server.get_body(notices[-1]["id"], agent="claude")["text"] == prompt
    rows.insert(-2, rows[-2])
    path.write_text("\n".join(rows) + "\n")
    assert len({r["id"] for r in query(**scope, origin="harness")}) == 4


def test_invalid_notification_refs():
    from ai_r.cli.commands.get_body_cmd import _validate_event_id

    for tail in ("tn²", "tn00", "tn", "tn0", "tn" + "a" * 64 + "-0"):
        with pytest.raises(ValueError):
            _validate_event_id("session:" + tail)


def test_file_redaction_is_consistent(audit_session, tmp_sessions_dir):
    path = next(tmp_sessions_dir.rglob("*.jsonl"))
    secret = "sk-" + "a1" * 18
    path.write_text(path.read_text().replace("demo.py", secret))
    opts = dict(agent="claude", session=audit_session, type="tool_call", file=secret)
    rows = query(**opts)
    assert len(rows) == 2 and secret not in json.dumps(rows)
    assert all({"file": row["file"]} in row["refs"] for row in rows)
    assert query(**opts, redact=False)[0]["file"] == "/repo/" + secret


def test_origin_filter_and_walk(audit_session, capsys):
    scope = dict(agent="claude", session=audit_session)
    users = query(**scope, origin="human")
    assert [u["text"] for u in users] == ["Check this file"]
    assert not query(**scope, origin="human", type="tool_call")
    anchor = query(**scope, type="tool_call")[0]["id"]
    assert query(**scope, relative_to=anchor, origin="human") == users
    assert mcp_server.query(**scope, origin="harness")["count"] == 1
    assert mcp_server.query(**scope, origin="bad")["error"] == "invalid_argument"
    assert main(["query", "--session", audit_session, "--agent", "claude",
                 "--origin", "human", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["events"] == users


def test_dossier_transport(audit_session, capsys):
    assert "dossier" in mcp_server.mcp._tool_manager._tools
    assert main(["dossier", audit_session, "--agent", "claude", "--chain-hops", "0",
                 "--json"]) == 0
    cli = json.loads(capsys.readouterr().out)
    assert cli == mcp_server.dossier(audit_session, agent="claude", chain_hops=0)
    assert cli["sessions"][0]["uuid"] == audit_session
    assert mcp_server.dossier([], chain_hops=-1)["error"] == "invalid_argument"


def test_missing_dossier_session(tmp_sessions_dir, capsys):
    sid = "absent-session-id"
    assert mcp_server.dossier(sid, agent="claude", chain_hops=0)["error"] == "not_found"
    assert main(["dossier", sid, "--agent", "claude", "--chain-hops", "0"]) == 3
    assert "not found" in capsys.readouterr().err


def test_unknown_provenance_is_not_proof_of_injection():
    from ai_r.origin import classify_origin
    from ai_r.parsers.models import Message

    for text in ("[Bug] Please help", "long " * 2100):
        assert classify_origin(Message(role="user", text=text)) == "ambiguous"


def test_read_path_is_masked_without_hoisting_it(audit_session, tmp_sessions_dir):
    path = next(tmp_sessions_dir.rglob("*.jsonl"))
    secret = "sk-" + "b2" * 16
    path.write_text(path.read_text().replace('"Write"', '"Read"').replace("demo.py", secret))
    rows = query(agent="claude", session=audit_session, tool_kind="read")
    assert len(rows) == 1 and "file" not in rows[0]
    assert secret not in json.dumps(rows)


def test_source_overrides_weak_heuristics_but_not_metadata_conflicts():
    from ai_r.origin import classify_origin
    from ai_r.parsers.models import Message

    for text in ("[Bug] please fix", "problem " * 1400):
        msg = Message(role="user", text=text, extra={"claude_origin_kind": "human"})
        assert classify_origin(msg) == "human"
    conflict = Message(role="user", text="hello",
                       extra={"origin": "human", "semantics": {"origin": "system"}})
    assert classify_origin(conflict) == "ambiguous"
