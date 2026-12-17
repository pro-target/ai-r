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
