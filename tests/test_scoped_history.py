"""Explicit agent scope must cover child discovery and zero-hit diagnostics."""
import os

from ai_r import mcp_server
from ai_r.parsers import claude, codex


def test_bulk_calls_use_inventory_paths(fake_codex_session_with_tools, fake_codex_subagent, monkeypatch):
    path = fake_codex_session_with_tools
    older = path.with_name("rollout-older.jsonl")
    older.write_text(path.read_text().replace("pytest", "obsolete"))
    os.utime(older, (100, 100))
    filters = dict(agent="codex", tool_name="shell", limit=0)
    expected = mcp_server.find_tool_calls(session="codex-tools-1", **filters)
    assert expected["count"] == 1

    def forbidden(*args, **kwargs):
        raise AssertionError("bulk search looked up an inventoried session again")

    monkeypatch.setattr(codex, "_find_session_file", forbidden)
    assert mcp_server.find_tool_calls(**filters) == expected
    with path.open("a") as stream:
        stream.write(path.read_text().splitlines(keepends=True)[2].replace("pytest", "ls"))
    assert mcp_server.find_tool_calls(**filters)["count"] == 2


def test_codex_rollup_stays_in_scope(fake_codex_session, fake_codex_subagent, monkeypatch):
    def forbidden():
        raise AssertionError("unrelated Claude inventory")
    monkeypatch.setattr(claude, "list_sessions", forbidden)
    result = mcp_server.read_session("test-codex-1", agent="codex", include_subagents=True)
    assert [c["uuid"] for c in result["subagent_rollup"]["children"]] == ["test-codex-sub-1"]


def test_empty_calls_reuse_inventory(fake_codex_session, fake_codex_subagent, monkeypatch):
    calls = []
    original = codex.list_sessions

    def counted():
        calls.append(1)
        return original()

    monkeypatch.setattr(codex, "list_sessions", counted)
    for tool in ("missing-one", "missing-two"):
        result = mcp_server.find_tool_calls(
            session="test-codex-1", agent="codex", tool_name_pattern=tool
        )
        assert result["count"] == 0
        assert result["diagnostics"]["scanned"][0]["sessions"] == 2
    assert len(calls) <= 1

    # A newly added session must invalidate the reused inventory.
    extra = fake_codex_session.with_name(fake_codex_session.name.replace("test-codex-1", "test-codex-3"))
    extra.write_text(fake_codex_session.read_text().replace("test-codex-1", "test-codex-3"))
    result = mcp_server.find_tool_calls(
        session="test-codex-1", agent="codex", tool_name_pattern="missing-three"
    )
    assert result["diagnostics"]["scanned"][0]["sessions"] == 3


def test_query_one_session_does_not_inventory(fake_codex_session, monkeypatch):
    def forbidden():
        raise AssertionError("exact session queries should not list all sessions")
    monkeypatch.setattr(codex, "list_sessions", forbidden)
    result = mcp_server.query(type="user_turn", session="test-codex-1", limit=0)
    assert result["count"] == 1
    assert result["events"][0]["session_id"] == "test-codex-1"


def test_codex_refresh_only_changed_rollouts(fake_codex_session, fake_codex_subagent, monkeypatch):
    import json

    original = codex.iter_jsonl_records
    reads = []

    def counted(path, **kwargs):
        reads.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(codex, "iter_jsonl_records", counted)
    before = {s.uuid: s for s in codex.list_sessions()}
    before["test-codex-sub-1"].extra["leak"] = True
    reads.clear()
    with fake_codex_session.open("a") as stream:
        stream.write(json.dumps({"type": "response_item", "payload": {
            "role": "user", "type": "message",
            "content": [{"type": "input_text", "text": "new turn"}],
        }}) + "\n")
    after = {s.uuid: s for s in codex.list_sessions()}
    assert after["test-codex-1"].message_count == before["test-codex-1"].message_count + 1
    assert "leak" not in after["test-codex-sub-1"].extra
    assert reads == [fake_codex_session]


def test_codex_header_lookup_revalidates_files(fake_codex_session, fake_codex_subagent, monkeypatch):
    original = codex.iter_jsonl_records
    reads = []

    def counted(path, **kwargs):
        reads.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(codex, "iter_jsonl_records", counted)
    assert not codex.session_exists("new-codex-id")
    reads.clear()
    assert not codex.session_exists("new-codex-id")
    assert reads == []
    fake_codex_session.write_text(fake_codex_session.read_text().replace("test-codex-1", "new-codex-id"))
    assert codex.session_exists("new-codex-id")
    assert not codex.session_exists("test-codex-1")
