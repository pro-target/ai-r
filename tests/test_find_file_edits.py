"""Hermetic tests for ``find_file_edits`` ZCode SQLite prefilter & fallback (B2).

Verifies that:
* Against a temporary ZCode SQLite store with multiple sessions where only one
  session edits the target file, ``zcode.read_session`` is called ONLY for the
  matching candidate session and the output matches the unfiltered baseline 1-for-1.
* ``since`` pushes down ``time_updated >= since_ms`` to skip older sessions.
* SQLite ``LIKE`` wildcards (``%``, ``_``, ``\\``) in ``path`` are escaped via
  ``ESCAPE '\\'``.
* Fail-soft fallback works cleanly when ``PARSERS[AgentName.ZCODE]`` is replaced
  by a mock parser or when SQLite cannot be opened.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_r.find_file_edits import find_file_edits
from ai_r.parsers import PARSERS, AgentName, Message, Session, zcode
from ai_r.parsers import _common as _parsers_common


@pytest.fixture(autouse=True)
def _clear_caches():
    _parsers_common._agent_sessions_cache.clear()
    _parsers_common._msg_cache.clear()
    yield
    _parsers_common._agent_sessions_cache.clear()
    _parsers_common._msg_cache.clear()


def _create_zcode_prefilter_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE session (
            id           TEXT PRIMARY KEY,
            parent_id    TEXT,
            title        TEXT,
            directory    TEXT,
            task_type    TEXT NOT NULL DEFAULT 'interactive',
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL
        );
        CREATE TABLE message (
            id           TEXT PRIMARY KEY,
            session_id   TEXT NOT NULL REFERENCES session(id),
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data         TEXT NOT NULL,
            sequence     INTEGER
        );
        CREATE TABLE part (
            id           TEXT PRIMARY KEY,
            message_id   TEXT NOT NULL REFERENCES message(id),
            session_id   TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data         TEXT NOT NULL,
            sequence     INTEGER
        );
        """
    )
    t_old = 1_700_000_000_000  # 2023-11-14
    t_new = 1_790_000_000_000  # 2026-09-20

    sessions = [
        ("sess_hit", None, "Edit target", "/repo", "interactive", t_new, t_new + 1000),
        ("sess_other_file", None, "Edit other", "/repo", "interactive", t_new, t_new + 2000),
        ("sess_text_only", None, "Discuss target", "/repo", "interactive", t_new, t_new + 3000),
        ("sess_old_hit", None, "Old edit target", "/repo", "interactive", t_old, t_old + 1000),
        ("sess_like_decoy", None, "Wildcard decoy", "/repo", "interactive", t_new, t_new + 4000),
        ("sess_like_exact", None, "Wildcard exact", "/repo", "interactive", t_new, t_new + 5000),
    ]
    conn.executemany("INSERT INTO session VALUES (?, ?, ?, ?, ?, ?, ?)", sessions)

    messages = [
        ("m_hit_u", "sess_hit", t_new + 100, t_new + 100, json.dumps({"role": "user"}), 0),
        ("m_hit_a", "sess_hit", t_new + 200, t_new + 200, json.dumps({"role": "assistant", "modelId": "GLM-5.3"}), 1),
        ("m_other_a", "sess_other_file", t_new + 200, t_new + 200, json.dumps({"role": "assistant"}), 0),
        ("m_text_a", "sess_text_only", t_new + 200, t_new + 200, json.dumps({"role": "assistant"}), 0),
        ("m_old_a", "sess_old_hit", t_old + 200, t_old + 200, json.dumps({"role": "assistant"}), 0),
        ("m_decoy_a", "sess_like_decoy", t_new + 200, t_new + 200, json.dumps({"role": "assistant"}), 0),
        ("m_exact_a", "sess_like_exact", t_new + 200, t_new + 200, json.dumps({"role": "assistant"}), 0),
    ]
    conn.executemany("INSERT INTO message VALUES (?, ?, ?, ?, ?, ?)", messages)

    parts = [
        ("p_hit_u", "m_hit_u", "sess_hit", t_new + 100, t_new + 100,
         json.dumps({"type": "text", "text": "Fix target_mod.py"}), 0),
        ("p_hit_a", "m_hit_a", "sess_hit", t_new + 200, t_new + 200,
         json.dumps({
             "type": "tool",
             "tool": "Edit",
             "callID": "c_hit",
             "state": {
                 "status": "completed",
                 "input": {
                     "file_path": "/repo/src/target_mod.py",
                     "old_string": "a",
                     "new_string": "b",
                 },
                 "output": "ok",
             },
         }), 0),
        ("p_other_a", "m_other_a", "sess_other_file", t_new + 200, t_new + 200,
         json.dumps({
             "type": "tool",
             "tool": "Edit",
             "callID": "c_other",
             "state": {
                 "status": "completed",
                 "input": {"file_path": "/repo/src/unrelated.py", "old_string": "x", "new_string": "y"},
                 "output": "ok",
             },
         }), 0),
        # Plain text part mentioning target_mod.py — must NOT be mistaken for an edit
        # and with tool prefilter won't even trigger read_session.
        ("p_text_a", "m_text_a", "sess_text_only", t_new + 200, t_new + 200,
         json.dumps({"type": "text", "text": "I reviewed /repo/src/target_mod.py"}), 0),
        ("p_old_a", "m_old_a", "sess_old_hit", t_old + 200, t_old + 200,
         json.dumps({
             "type": "tool",
             "tool": "Write",
             "callID": "c_old",
             "state": {
                 "status": "completed",
                 "input": {"file_path": "/repo/src/target_mod.py", "content": "v1"},
                 "output": "ok",
             },
         }), 0),
        ("p_decoy_a", "m_decoy_a", "sess_like_decoy", t_new + 200, t_new + 200,
         json.dumps({
             "type": "tool",
             "tool": "Edit",
             "callID": "c_decoy",
             "state": {
                 "status": "completed",
                 "input": {"file_path": "/repo/1000XrealXname.py", "old_string": "1", "new_string": "2"},
                 "output": "ok",
             },
         }), 0),
        ("p_exact_a", "m_exact_a", "sess_like_exact", t_new + 200, t_new + 200,
         json.dumps({
             "type": "tool",
             "tool": "Edit",
             "callID": "c_exact",
             "state": {
                 "status": "completed",
                 "input": {"file_path": "/repo/100%_real_name.py", "old_string": "1", "new_string": "2"},
                 "output": "ok",
             },
         }), 0),
    ]
    conn.executemany("INSERT INTO part VALUES (?, ?, ?, ?, ?, ?, ?)", parts)
    conn.commit()
    conn.close()


def _baseline_full_scan(path: str, since: str | None = None) -> dict:
    """Reference baseline via full list_sessions + read_messages scan (no prefilter)."""
    # Force fallback by wrapping zcode in a plain namespace with same functions.
    orig = PARSERS[AgentName.ZCODE]
    wrapper = SimpleNamespace(
        list_sessions=orig.list_sessions,
        read_session=orig.read_session,
        read_messages=orig.read_messages,
        search=orig.search,
        session_exists=orig.session_exists,
        source_roots=orig.source_roots,
    )
    PARSERS[AgentName.ZCODE] = wrapper  # type: ignore[assignment]
    try:
        return find_file_edits(path=path, agent="zcode", since=since)
    finally:
        PARSERS[AgentName.ZCODE] = orig


def test_zcode_sqlite_prefilter_calls_read_session_only_for_matched(
    tmp_sessions_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only matched candidate sessions invoke ``zcode.read_session``; matches baseline 1-for-1."""
    db_path = tmp_sessions_dir / ".zcode" / "cli" / "db" / "db.sqlite"
    _create_zcode_prefilter_db(db_path)

    expected = _baseline_full_scan("target_mod.py", since="2025-01-01T00:00:00Z")
    assert expected["count"] == 1
    assert expected["records"][0]["session_uuid"] == "sess_hit"

    read_calls: list[str] = []
    orig_read_session = zcode.read_session

    def spy_read_session(uuid: str, *a, **kw):
        read_calls.append(uuid)
        return orig_read_session(uuid, *a, **kw)

    monkeypatch.setattr(zcode, "read_session", spy_read_session)
    list_calls = {"n": 0}
    orig_list_sessions = zcode.list_sessions

    def spy_list_sessions(*a, **kw):
        list_calls["n"] += 1
        return orig_list_sessions(*a, **kw)

    monkeypatch.setattr(zcode, "list_sessions", spy_list_sessions)

    got = find_file_edits(
        path="target_mod.py", agent="zcode", since="2025-01-01T00:00:00Z"
    )
    assert got == expected
    assert read_calls == ["sess_hit"]
    assert list_calls["n"] == 0


def test_zcode_sqlite_prefilter_without_since_matches_baseline(
    tmp_sessions_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without ``since``, both old and new matching sessions are returned 1-for-1."""
    db_path = tmp_sessions_dir / ".zcode" / "cli" / "db" / "db.sqlite"
    _create_zcode_prefilter_db(db_path)

    expected = _baseline_full_scan("target_mod.py")
    assert {r["session_uuid"] for r in expected["records"]} == {"sess_hit", "sess_old_hit"}

    read_calls: list[str] = []
    orig_read_session = zcode.read_session

    def spy_read_session(uuid: str, *a, **kw):
        read_calls.append(uuid)
        return orig_read_session(uuid, *a, **kw)

    monkeypatch.setattr(zcode, "read_session", spy_read_session)

    got = find_file_edits(path="target_mod.py", agent="zcode")
    assert got == expected
    assert set(read_calls) == {"sess_hit", "sess_old_hit"}


def test_zcode_sqlite_prefilter_escapes_like_wildcards(
    tmp_sessions_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``%`` and ``_`` in ``path`` are escaped so decoy sessions are not read."""
    db_path = tmp_sessions_dir / ".zcode" / "cli" / "db" / "db.sqlite"
    _create_zcode_prefilter_db(db_path)

    read_calls: list[str] = []
    orig_read_session = zcode.read_session

    def spy_read_session(uuid: str, *a, **kw):
        read_calls.append(uuid)
        return orig_read_session(uuid, *a, **kw)

    monkeypatch.setattr(zcode, "read_session", spy_read_session)

    got = find_file_edits(path="100%_real_name.py", agent="zcode")
    assert got["count"] == 1
    assert got["records"][0]["session_uuid"] == "sess_like_exact"
    assert read_calls == ["sess_like_exact"]


def test_zcode_prefilter_falls_back_on_mock_parser(
    tmp_sessions_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``PARSERS[AgentName.ZCODE]`` is a mock parser, fallback uses ``list_sessions``."""
    mock_sess = Session(
        uuid="sess_mock-1",
        agent=AgentName.ZCODE,
        title="Mock",
        date=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
        path=str(tmp_sessions_dir / "mock.sqlite"),
        message_count=1,
    )
    mock_msgs = [
        Message(
            role="assistant",
            text="edited",
            tool_use=(
                {
                    "name": "Edit",
                    "input": {"file_path": "/repo/mock_target.py", "old_string": "a", "new_string": "b"},
                    "timestamp": datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
                },
            ),
            timestamp=datetime(2026, 6, 14, 12, 0, tzinfo=timezone.utc),
        )
    ]
    mock_parser = SimpleNamespace(
        list_sessions=lambda base_dir=None: [mock_sess],
        read_messages=lambda uuid, base_dir=None: mock_msgs,
        read_session=lambda uuid, base_dir=None: mock_sess,
        search=lambda q, base_dir=None: [],
        session_exists=lambda uuid, base_dir=None: uuid == "sess_mock-1",
        source_roots=lambda base_dir=None: [],
    )
    monkeypatch.setitem(PARSERS, AgentName.ZCODE, mock_parser)

    got = find_file_edits(path="mock_target.py", agent="zcode")
    assert got["count"] == 1
    assert got["records"][0]["session_uuid"] == "sess_mock-1"


def test_zcode_prefilter_falls_back_when_sqlite_unavailable(
    tmp_sessions_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If ``_open_db`` returns ``None``, fall back cleanly without crashing."""
    db_path = tmp_sessions_dir / ".zcode" / "cli" / "db" / "db.sqlite"
    _create_zcode_prefilter_db(db_path)

    # First call fails (prefilter), then allow fallback list_sessions to work or also return empty cleanly.
    monkeypatch.setattr(zcode, "_open_db", lambda _p: None)
    got = find_file_edits(path="target_mod.py", agent="zcode")
    assert got["count"] == 0
    assert "diagnostics" in got


def test_zcode_sqlite_prefilter_zero_match_diagnostics_skips_list_sessions(
    tmp_sessions_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clean 0-match fastpath records ``scanned_sessions['zcode'] = 0`` so diagnostics skips ``list_sessions``."""
    db_path = tmp_sessions_dir / ".zcode" / "cli" / "db" / "db.sqlite"
    _create_zcode_prefilter_db(db_path)

    list_calls = {"n": 0}
    orig_list = zcode.list_sessions

    def spy_list(*a, **kw):
        list_calls["n"] += 1
        return orig_list(*a, **kw)

    monkeypatch.setattr(zcode, "list_sessions", spy_list)

    got = find_file_edits(path="definitely_missing_xyz.py", agent="zcode")
    assert got["count"] == 0
    assert "diagnostics" in got
    assert got["diagnostics"]["scanned"][0]["agent"] == "zcode"
    assert got["diagnostics"]["scanned"][0]["sessions"] == 0
    assert list_calls["n"] == 0
