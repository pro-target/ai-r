"""Hermetic tests for fast routing in ``ai_r.events.get_body`` (B1).

Verifies that:
* ``get_body("<antigravity-uuid>:0")`` resolves the Antigravity session
  without scanning ``zcode`` (neither ``list_sessions`` nor
  ``session_exists`` nor ``read_session``).
* ``ses_`` ids probe ``opencode`` first; ``sess_`` ids probe ``zcode`` first.
* Explicit ``agent="..."`` restricts lookup to that single parser and rejects
  unknown agents with ``{"error": "invalid_argument", ...}``.
* Plan events (including ``shallow=True``) respect the routed agent without
  falling back to a cross-agent ``iter_events(agent=None)`` scan.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from ai_r.events import get_body, query
from ai_r.parsers import PARSERS, AgentName, zcode
from ai_r.parsers import _common as _parsers_common


@pytest.fixture(autouse=True)
def _clear_parser_caches():
    _parsers_common._agent_sessions_cache.clear()
    _parsers_common._msg_cache.clear()
    yield
    _parsers_common._agent_sessions_cache.clear()
    _parsers_common._msg_cache.clear()


def _spy_zcode(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Wrap ZCode parser entry points to count any touch."""
    calls = {
        "list_sessions": 0,
        "session_exists": 0,
        "read_session": 0,
        "read_messages": 0,
    }
    orig_list = zcode.list_sessions
    orig_exists = zcode.session_exists
    orig_read_s = zcode.read_session
    orig_read_m = zcode.read_messages

    def wrap_list(*a, **kw):
        calls["list_sessions"] += 1
        return orig_list(*a, **kw)

    def wrap_exists(*a, **kw):
        calls["session_exists"] += 1
        return orig_exists(*a, **kw)

    def wrap_read_s(*a, **kw):
        calls["read_session"] += 1
        return orig_read_s(*a, **kw)

    def wrap_read_m(*a, **kw):
        calls["read_messages"] += 1
        return orig_read_m(*a, **kw)

    monkeypatch.setattr(zcode, "list_sessions", wrap_list)
    monkeypatch.setattr(zcode, "session_exists", wrap_exists)
    monkeypatch.setattr(zcode, "read_session", wrap_read_s)
    monkeypatch.setattr(zcode, "read_messages", wrap_read_m)
    return calls


def test_antigravity_get_body_never_scans_zcode(
    fake_antigravity_brain: Path,
    fake_zcode_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``get_body('<antigravity-uuid>:0')`` resolves without touching zcode."""
    calls = _spy_zcode(monkeypatch)
    body = get_body("test-ag-1:0")
    assert body["id"] == "test-ag-1:0"
    assert body["type"] == "user_turn"
    assert body["text"] == "<USER_REQUEST>Set up the lab</USER_REQUEST>"
    assert calls == {
        "list_sessions": 0,
        "session_exists": 0,
        "read_session": 0,
        "read_messages": 0,
    }


def test_antigravity_plan_shallow_never_scans_zcode(
    fake_antigravity_plan_brain: str,
    fake_zcode_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``get_body`` on a plan_event (including ``shallow=True``) avoids zcode."""
    plans = query(type="plan_event", session=fake_antigravity_plan_brain, agent="antigravity")
    assert plans
    calls = _spy_zcode(monkeypatch)
    body = get_body(plans[0]["id"], shallow=True)
    assert body["type"] == "plan_event"
    assert body["shallow"] is True
    assert calls == {
        "list_sessions": 0,
        "session_exists": 0,
        "read_session": 0,
        "read_messages": 0,
    }


def test_ses_prefix_routes_opencode_first(
    tmp_sessions_dir: Path,
    fake_zcode_db: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``ses_`` prefix probes ``opencode`` before any other parser."""
    db_path = tmp_sessions_dir / "opencode.db"
    monkeypatch.setenv("OPENCODE_DB", str(db_path))
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE session (
            id TEXT PRIMARY KEY, parent_id TEXT, title TEXT,
            time_created INTEGER, time_updated INTEGER
        );
        CREATE TABLE message (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT
        );
        CREATE TABLE part (
            id TEXT PRIMARY KEY, message_id TEXT NOT NULL, session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO session VALUES (?, ?, ?, ?, ?)",
        ("ses_oc_fast_1", None, "OC fast", 1_716_000_000_000, 1_716_000_100_000),
    )
    conn.execute(
        "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
        ("m0", "ses_oc_fast_1", 1_716_000_010_000, 1_716_000_010_000, json.dumps({"role": "user"})),
    )
    conn.execute(
        "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
        ("p0", "m0", "ses_oc_fast_1", 1_716_000_010_000, 1_716_000_010_000,
         json.dumps({"type": "text", "text": "OpenCode body"})),
    )
    conn.commit()
    conn.close()

    probe_order: list[str] = []
    for ag_name in (
        AgentName.ANTIGRAVITY,
        AgentName.CLAUDE,
        AgentName.CODEX,
        AgentName.PI,
        AgentName.OPENCODE,
        AgentName.ZCODE,
    ):
        parser = PARSERS[ag_name]
        orig = parser.session_exists

        def _make_probe(label: str, fn):
            def _probe(uuid: str, *a, **kw):
                probe_order.append(label)
                return fn(uuid, *a, **kw)
            return _probe

        monkeypatch.setattr(parser, "session_exists", _make_probe(ag_name.value.lower(), orig))

    body = get_body("ses_oc_fast_1:0")
    assert body["text"] == "OpenCode body"
    assert probe_order == ["opencode"]


def test_sess_prefix_routes_zcode_first(
    fake_zcode_db: Path,
    fake_antigravity_brain: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``sess_`` prefix probes ``zcode`` first without scanning other parsers."""
    probe_order: list[str] = []
    for ag_name in (
        AgentName.ANTIGRAVITY,
        AgentName.CLAUDE,
        AgentName.CODEX,
        AgentName.PI,
        AgentName.OPENCODE,
        AgentName.ZCODE,
    ):
        parser = PARSERS[ag_name]
        orig = parser.session_exists

        def _make_probe(label: str, fn):
            def _probe(uuid: str, *a, **kw):
                probe_order.append(label)
                return fn(uuid, *a, **kw)
            return _probe

        monkeypatch.setattr(parser, "session_exists", _make_probe(ag_name.value.lower(), orig))

    body = get_body("sess_test-zc-1:0")
    assert body["text"] == "Add zcode support"
    assert probe_order == ["zcode"]


def test_explicit_agent_isolates_lookup(
    fake_zcode_db: Path,
    fake_antigravity_brain: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit ``agent=...`` searches ONLY that parser."""
    calls = _spy_zcode(monkeypatch)
    # Wrong agent for sess_test-zc-1: must NOT touch zcode at all!
    miss = get_body("sess_test-zc-1:0", agent="claude")
    assert miss["error"] == "not_found"
    assert calls == {
        "list_sessions": 0,
        "session_exists": 0,
        "read_session": 0,
        "read_messages": 0,
    }

    hit = get_body("test-ag-1:0", agent="antigravity")
    assert hit["text"] == "<USER_REQUEST>Set up the lab</USER_REQUEST>"


def test_invalid_agent_returns_invalid_argument() -> None:
    res = get_body("test-ag-1:0", agent="mystery")
    assert res["error"] == "invalid_argument"


def test_mcp_get_body_accepts_agent_param(
    fake_zcode_db: Path,
    fake_antigravity_brain: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MCP ``get_body`` forwards optional ``agent`` without scanning zcode."""
    import asyncio
    from ai_r import mcp_server

    calls = _spy_zcode(monkeypatch)
    hit = mcp_server.get_body("test-ag-1:0", agent="antigravity")
    assert hit["text"] == "<USER_REQUEST>Set up the lab</USER_REQUEST>"

    miss = mcp_server.get_body("sess_test-zc-1:0", agent="claude")
    assert miss["error"] == "not_found"

    tool_res = asyncio.run(
        mcp_server.mcp.call_tool(
            "get_body", {"id": "test-ag-1:0", "agent": "antigravity"}
        )
    )
    payload = json.loads(tool_res.content[0].text)
    assert payload["text"] == "<USER_REQUEST>Set up the lab</USER_REQUEST>"
    assert calls == {
        "list_sessions": 0,
        "session_exists": 0,
        "read_session": 0,
        "read_messages": 0,
    }
