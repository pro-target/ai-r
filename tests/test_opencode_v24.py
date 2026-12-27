"""Hermetic tests for OpenCode v2.4.3 schema (``session_v2``/``session_message``/``session_part``)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from ai_r.events import query
from ai_r.parsers import AgentName, opencode
from ai_r.parsers import _common as _parsers_common


def _create_mixed_v24_db(db_path: Path) -> None:
    """Create a tmp SQLite DB containing both legacy v1 and v2.4.3 tables."""
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE session (
            id TEXT PRIMARY KEY,
            parent_id TEXT,
            title TEXT,
            directory TEXT,
            time_created INTEGER,
            time_updated INTEGER
        );
        CREATE TABLE message (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        CREATE TABLE part (
            id TEXT PRIMARY KEY,
            message_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        CREATE TABLE session_v2 (
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            parent_id TEXT,
            slug TEXT NOT NULL,
            directory TEXT NOT NULL,
            title TEXT,
            version TEXT NOT NULL,
            tokens_input INTEGER DEFAULT 0 NOT NULL,
            tokens_output INTEGER DEFAULT 0 NOT NULL,
            tokens_reasoning INTEGER DEFAULT 0 NOT NULL,
            tokens_cache_read INTEGER DEFAULT 0 NOT NULL,
            tokens_cache_write INTEGER DEFAULT 0 NOT NULL,
            agent TEXT,
            model TEXT,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            idle_outcome TEXT
        );
        CREATE TABLE session_message (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            type TEXT NOT NULL,
            seq INTEGER NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL
        );
        CREATE TABLE session_part (
            message_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            type TEXT NOT NULL,
            call_id TEXT,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data TEXT NOT NULL,
            PRIMARY KEY (message_id, ordinal)
        );
        """
    )

    # 1. Legacy-only session (present only in v1 tables).
    conn.execute(
        "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?)",
        ("ses_v1_only", None, "Legacy v1 title", "/proj/v1", 1000, 2000),
    )
    conn.execute(
        "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
        ("v1-m0", "ses_v1_only", 1100, 1100, json.dumps({"role": "user"})),
    )
    conn.execute(
        "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
        (
            "v1-p0",
            "v1-m0",
            "ses_v1_only",
            1100,
            1100,
            json.dumps({"type": "text", "text": "v1 hello"}),
        ),
    )

    # 2. Overlapping session (in BOTH v1 and session_v2) -> session_v2 wins.
    conn.execute(
        "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?)",
        ("ses_overlap", None, "Stale v1 title", "/proj/stale", 3000, 3100),
    )
    conn.execute(
        "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
        ("ov-v1-m0", "ses_overlap", 3050, 3050, json.dumps({"role": "user"})),
    )
    conn.execute(
        "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
        (
            "ov-v1-p0",
            "ov-v1-m0",
            "ses_overlap",
            3050,
            3050,
            json.dumps({"type": "text", "text": "stale v1 body"}),
        ),
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_overlap",
            "proj-1",
            None,
            "overlap-slug",
            "/proj/v2-fresh",
            "Fresh v2 title",
            "2.4.3",
            10,
            20,
            0,
            0,
            0,
            "build",
            json.dumps({"id": "glm-5.4", "providerID": "zai"}),
            3000,
            4000,
            "succeeded",
        ),
    )
    conn.execute(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "ov-v2-m0",
            "ses_overlap",
            "user",
            0,
            3050,
            3050,
            json.dumps({"text": "fresh v2 body", "time": {"created": 3050}}),
        ),
    )

    # 3. Native v2.4.3 parent + child sessions with session_part, tokens, model, idle_outcome.
    conn.execute(
        "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_v2_parent",
            "proj-2",
            None,
            "parent-slug",
            "/proj/v2-app",
            "V2 parent session",
            "2.4.3",
            120,
            45,
            15,
            200,
            10,
            "build",
            json.dumps({"id": "glm-5.4", "providerID": "zai"}),
            5000,
            6000,
            "succeeded",
        ),
    )
    conn.execute(
        "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "ses_v2_child",
            "proj-2",
            "ses_v2_parent",
            "child-slug",
            "/proj/v2-app",
            "V2 child session",
            "2.4.3",
            30,
            10,
            0,
            0,
            0,
            "researcher",
            json.dumps({"id": "glm-5.3", "providerID": "zai"}),
            5500,
            5900,
            "failed",
        ),
    )

    # Messages for ses_v2_parent: system (ignored), user (with file), assistant (with session_part),
    # synthetic (ignored), idle (ignored).
    conn.executemany(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "m-sys",
                "ses_v2_parent",
                "system",
                0,
                5001,
                5001,
                json.dumps({"text": "system notice", "time": {"created": 5001}}),
            ),
            (
                "m-usr",
                "ses_v2_parent",
                "user",
                1,
                5010,
                5010,
                json.dumps(
                    {
                        "text": "check config.py",
                        "files": [
                            {
                                "name": "shot.png",
                                "mime": "image/png",
                                "data": "base64blob",
                            }
                        ],
                        "time": {"created": 5010},
                    }
                ),
            ),
            (
                "m-asst",
                "ses_v2_parent",
                "assistant",
                2,
                5020,
                5090,
                json.dumps(
                    {
                        "agent": "build",
                        "model": {"id": "glm-5.4", "providerID": "zai"},
                        "content": [],
                        "tokens": {
                            "input": 120,
                            "output": 45,
                            "reasoning": 15,
                            "cache": {"read": 200, "write": 10},
                        },
                        "time": {"created": 5020, "completed": 5090},
                    }
                ),
            ),
            (
                "m-syn",
                "ses_v2_parent",
                "synthetic",
                3,
                5095,
                5095,
                json.dumps({"text": "shell done", "time": {"created": 5095}}),
            ),
            (
                "m-idle",
                "ses_v2_parent",
                "idle",
                4,
                5100,
                5100,
                json.dumps({"outcome": "succeeded", "time": {"created": 5100}}),
            ),
        ],
    )
    conn.executemany(
        "INSERT INTO session_part VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "m-asst",
                "ses_v2_parent",
                0,
                "reasoning",
                None,
                5021,
                5030,
                json.dumps({"type": "reasoning", "text": "thinking step"}),
            ),
            (
                "m-asst",
                "ses_v2_parent",
                1,
                "tool",
                "call_ok_1",
                5031,
                5040,
                json.dumps(
                    {
                        "type": "tool",
                        "id": "call_ok_1",
                        "name": "Read",
                        "state": {
                            "status": "completed",
                            "input": {"filePath": "/proj/v2-app/config.py"},
                            "content": [{"type": "text", "text": "CFG = 1"}],
                        },
                    }
                ),
            ),
            (
                "m-asst",
                "ses_v2_parent",
                2,
                "tool",
                "call_err_2",
                5041,
                5050,
                json.dumps(
                    {
                        "type": "tool",
                        "id": "call_err_2",
                        "name": "Bash",
                        "state": {
                            "status": "error",
                            "input": {"command": "false"},
                            "error": {"type": "exec", "message": "exit code 1"},
                        },
                    }
                ),
            ),
            (
                "m-asst",
                "ses_v2_parent",
                3,
                "text",
                None,
                5051,
                5060,
                json.dumps({"type": "text", "text": "All checked."}),
            ),
        ],
    )

    # Child session with inline content (migrated shape, no session_part rows).
    conn.executemany(
        "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "mc-usr",
                "ses_v2_child",
                "user",
                0,
                5510,
                5510,
                json.dumps({"text": "scan subdir", "time": {"created": 5510}}),
            ),
            (
                "mc-asst",
                "ses_v2_child",
                "assistant",
                1,
                5520,
                5580,
                json.dumps(
                    {
                        "model": {"id": "glm-5.3", "providerID": "zai"},
                        "content": [
                            {"type": "reasoning", "text": "child thought"},
                            {"type": "text", "text": "child answer"},
                        ],
                        "tokens": {
                            "input": 30,
                            "output": 10,
                            "reasoning": 0,
                            "cache": {"read": 0, "write": 0},
                        },
                    }
                ),
            ),
        ],
    )

    conn.commit()
    conn.close()


@pytest.fixture()
def mixed_v24_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    db_path = tmp_path / "opencode_v24.db"
    _create_mixed_v24_db(db_path)
    _parsers_common._agent_sessions_cache.clear()
    _parsers_common._msg_cache.clear()
    monkeypatch.setenv("OPENCODE_DB", str(db_path))
    monkeypatch.setattr(
        opencode,
        "_resolve_db_paths",
        lambda base_dir=None, override=None: [str(override or db_path)],
    )
    yield db_path
    _parsers_common._agent_sessions_cache.clear()
    _parsers_common._msg_cache.clear()


def test_uuid_search_follows_v2_part_changes(mixed_v24_db: Path) -> None:
    needle = "7029cd79-b891-46b1-b0a9-8246e985af99"
    assert not query(agent="opencode", text=needle)
    with closing(sqlite3.connect(mixed_v24_db)) as db, db:
        db.execute("UPDATE session_part SET data=? WHERE message_id='m-asst' AND ordinal=0",
                   (json.dumps({"type": "text", "text": needle}),))
    assert [r["session_id"] for r in query(agent="opencode", text=needle)] == ["ses_v2_parent"]
    with closing(sqlite3.connect(mixed_v24_db)) as db, db:
        db.execute("DELETE FROM session_part WHERE message_id='m-asst' AND ordinal=0")
    assert not query(agent="opencode", text=needle)


def test_list_sessions_dedups_with_v2_priority(mixed_v24_db: Path) -> None:
    sessions = opencode.list_sessions(override=str(mixed_v24_db))
    by_id = {s.uuid: s for s in sessions}
    assert set(by_id) == {
        "ses_v1_only",
        "ses_overlap",
        "ses_v2_parent",
        "ses_v2_child",
    }
    # session_v2 wins over session for overlapping id.
    ov = by_id["ses_overlap"]
    assert ov.title == "Fresh v2 title"
    assert ov.project_dir == "/proj/v2-fresh"
    assert ov.models == ("glm-5.4",)
    assert ov.extra.get("idle_outcome") == "succeeded"

    parent = by_id["ses_v2_parent"]
    assert parent.agent is AgentName.OPENCODE
    assert parent.parent_uuid is None
    assert parent.kind == "agent"
    assert parent.project_dir == "/proj/v2-app"
    assert parent.message_count == 2  # user + assistant (system/synthetic/idle ignored)
    assert parent.models == ("glm-5.4",)
    assert parent.extra.get("idle_outcome") == "succeeded"

    child = by_id["ses_v2_child"]
    assert child.parent_uuid == "ses_v2_parent"
    assert child.kind == "subagent"
    assert child.models == ("glm-5.3",)
    assert child.extra.get("idle_outcome") == "failed"


def test_read_session_exists_and_children_of(mixed_v24_db: Path) -> None:
    assert opencode.session_exists("ses_v2_parent", override=str(mixed_v24_db)) is True
    assert opencode.session_exists("ses_v1_only", override=str(mixed_v24_db)) is True
    assert opencode.session_exists("ses_missing", override=str(mixed_v24_db)) is False

    s = opencode.read_session("ses_overlap", override=str(mixed_v24_db))
    assert s.title == "Fresh v2 title"
    assert s.project_dir == "/proj/v2-fresh"

    children = opencode.children_of("ses_v2_parent", override=str(mixed_v24_db))
    assert [c.uuid for c in children] == ["ses_v2_child"]


def test_read_messages_v2_parts_roles_tools_and_tokens(
    mixed_v24_db: Path,
) -> None:
    # Overlapping session reads from session_message, not stale v1 message/part.
    ov_msgs = opencode.read_messages("ses_overlap", override=str(mixed_v24_db))
    assert [m.text for m in ov_msgs] == ["fresh v2 body"]

    # Legacy-only session still works.
    v1_msgs = opencode.read_messages("ses_v1_only", override=str(mixed_v24_db))
    assert [m.text for m in v1_msgs] == ["v1 hello"]

    # Native v2.4.3 session with session_part + files + tokens + model.
    msgs = opencode.read_messages("ses_v2_parent", override=str(mixed_v24_db))
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert msgs[0].text == "check config.py"
    assert msgs[0].user_refs and msgs[0].user_refs[0]["target"] == "shot.png"
    assert msgs[0].user_refs[0]["kind"] == "image"

    asst = msgs[1]
    assert asst.text == "All checked."
    assert asst.thinking == "thinking step"
    assert asst.model == "glm-5.4"
    assert asst.tokens == {
        "input": 120,
        "output": 45,
        "reasoning": 15,
        "cache_read": 200,
        "cache_write": 10,
        "total": 390,
    }
    assert [t["name"] for t in asst.tool_use] == ["Read", "Bash"]
    assert asst.tool_use[0]["tool_use_id"] == "call_ok_1"
    assert asst.tool_result[0]["content"] == "CFG = 1"
    assert asst.tool_result[0]["is_error"] is False
    assert asst.tool_result[1]["is_error"] is True
    assert "exit code 1" in asst.tool_result[1]["content"]

    assert opencode.read_token_usage("ses_v2_parent", override=str(mixed_v24_db)) == {
        "input": 120,
        "output": 45,
        "reasoning": 15,
        "cache_read": 200,
        "cache_write": 10,
        "total": 390,
    }


def test_read_messages_v2_inline_content_and_events_query(
    mixed_v24_db: Path,
) -> None:
    child_msgs = opencode.read_messages("ses_v2_child", override=str(mixed_v24_db))
    assert [m.role for m in child_msgs] == ["user", "assistant"]
    assert child_msgs[1].text == "child answer"
    assert child_msgs[1].thinking == "child thought"
    assert child_msgs[1].model == "glm-5.3"

    rows = query(session=["ses_v2_parent"], agent="opencode")
    assert [r["type"] for r in rows] == [
        "user_turn",
        "assistant_turn",
        "tool_call(read)",
        "tool_call(bash)",
    ]
    assert rows[1]["model"] == "glm-5.4"


def test_partial_migration_recovers_only_proven_tail(mixed_v24_db: Path) -> None:
    sid = "ses_overlap"
    with closing(sqlite3.connect(mixed_v24_db)) as db, db:
        db.execute("UPDATE session_message SET id='ov-v1-m0' WHERE id='ov-v2-m0'")
        db.execute("INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)", (
            "sys", sid, "system", -1, 3000, 3000, "{}",
        ))
        db.execute("INSERT INTO message VALUES (?, ?, ?, ?, ?)", (
            "tail", sid, 5000, 5000,
            json.dumps({"role": "assistant", "modelID": "tail-model", "tokens": {"output": 7}}),
        ))
        db.execute("INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)", (
            "tail-part", "tail", sid, 5000, 5000, json.dumps({"type": "text", "text": "tail body"}),
        ))
    path = str(mixed_v24_db)
    assert [m.text for m in opencode.read_messages(sid, override=path)] == ["fresh v2 body", "tail body"]
    item = opencode.read_session(sid, override=path)
    assert item.message_count == 2
    assert item.date.timestamp() == 5
    assert "tail-model" in item.models
    assert item.extra["history_warning"] == "legacy_tail_recovered"
    assert next(s for s in opencode.list_sessions(override=path) if s.uuid == sid) == item
    usage = opencode.read_token_usage(sid, override=path)
    assert usage and (usage["input"], usage["output"], usage["total"]) == (10, 27, 37)
    with closing(sqlite3.connect(mixed_v24_db)) as db, db:
        db.execute("UPDATE part SET data='{' WHERE id='tail-part'")
    assert opencode.read_session(sid, override=path).completeness["issues"] == {"parts": 1}
    listed = next(s for s in opencode.list_sessions(override=path) if s.uuid == sid)
    assert listed.completeness["status"] == "partial"

@pytest.mark.parametrize("legacy_id", ["ov-v1-m0", "ov-v2-m0"])
def test_incompatible_legacy_history_keeps_v2(mixed_v24_db: Path, legacy_id: str) -> None:
    sid = "ses_overlap"
    with closing(sqlite3.connect(mixed_v24_db)) as db, db:
        # Same ID with a different role is also an incompatible prefix.
        db.execute("UPDATE message SET id=?, data=? WHERE session_id=?",
                   (legacy_id, json.dumps({"role": "assistant"}), sid))
        db.execute("INSERT INTO message VALUES (?, ?, ?, ?, ?)",
                   ("extra", sid, 5000, 5000, json.dumps({"role": "user"})))
    path = str(mixed_v24_db)
    session = opencode.read_session(sid, override=path)
    assert session.extra["history_warning"] == "schemas_diverge"
    assert session.message_count == 1
    assert [m.text for m in opencode.read_messages(sid, override=path)] == ["fresh v2 body"]


def test_legacy_metadata_fallback(mixed_v24_db: Path) -> None:
    with closing(sqlite3.connect(mixed_v24_db)) as db, db:
        db.execute("ALTER TABLE message DROP COLUMN time_updated")
        db.execute("DROP TABLE session_message")
    path = str(mixed_v24_db)
    session = opencode.read_session("ses_overlap", override=path)
    assert session.message_count == 1
    assert session.extra["recovered_messages"] == 1
    assert [m.text for m in opencode.read_messages(session.uuid, override=path)] == ["stale v1 body"]


@pytest.mark.parametrize("tail_output", [0, 7])
def test_recovered_tail_keeps_session_token_fallback(
    mixed_v24_db: Path, tail_output: int
) -> None:
    sid = "ses_overlap"
    with closing(sqlite3.connect(mixed_v24_db)) as db, db:
        db.execute("UPDATE session_message SET id='ov-v1-m0' WHERE session_id=?", (sid,))
        db.execute("UPDATE session_v2 SET tokens_input=40, tokens_output=0 WHERE id=?", (sid,))
        tail = {"role": "assistant", "tokens": {"output": tail_output}} if tail_output else {"role": "user"}
        db.execute("INSERT INTO message VALUES (?,?,?,?,?)", ("tail", sid, 5000, 5000, json.dumps(tail)))
    usage = opencode.read_token_usage(sid, override=str(mixed_v24_db))
    assert usage and (usage["input"], usage["output"], usage["total"]) == (40, tail_output, 40 + tail_output)


def test_recovered_tail_with_mixed_case_shared_role(mixed_v24_db: Path) -> None:
    sid = "ses_overlap"
    with closing(sqlite3.connect(mixed_v24_db)) as db, db:
        db.execute("UPDATE session_message SET id='ov-v1-m0',type='Assistant' WHERE session_id=?", (sid,))
        db.execute("UPDATE message SET data=? WHERE session_id=?", ('{"role":"assistant"}', sid))
        db.execute("INSERT INTO message VALUES (?,?,?,?,?)", ("tail", sid, 5000, 5000, '{"role":"user"}'))
    path = str(mixed_v24_db)
    assert [m.role for m in opencode.read_messages(sid, override=path)] == ["assistant", "user"]
    assert opencode.read_session(sid, override=path).message_count == 2


def test_shared_ids_with_conflicting_roles_warn(mixed_v24_db: Path) -> None:
    sid = "ses_overlap"
    with closing(sqlite3.connect(mixed_v24_db)) as db, db:
        db.execute("UPDATE session_message SET id='ov-v1-m0',type='assistant' WHERE session_id=?", (sid,))
    session = opencode.read_session(sid, override=str(mixed_v24_db))
    assert session.extra.get("history_warning") == "schemas_diverge"


@pytest.mark.parametrize("v2_completed", [None, 3100])
def test_newer_completed_shared_assistant(mixed_v24_db: Path, v2_completed: int | None) -> None:
    sid = "ses_overlap"
    with closing(sqlite3.connect(mixed_v24_db)) as db, db:
        db.execute("UPDATE session_message SET id='ov-v1-m0',type='assistant',data=? WHERE session_id=?",
                   (json.dumps({"text": "v2", "time": {"completed": v2_completed}}), sid))
        db.execute("UPDATE message SET time_updated=4999, data=? WHERE session_id=?",
                   (json.dumps({"role": "assistant", "tokens": {"input": 77},
                                "time": {"completed": 4999}}), sid))
        db.execute("INSERT INTO part VALUES (?,?,?,?,?,?)", ("tool", "ov-v1-m0", sid, 4900, 4999,
                   json.dumps({"type": "tool", "tool": "Read", "state": {"status": "completed"}})))
        db.execute("INSERT INTO message VALUES (?,?,?,?,?)", ("tail", sid, 5000, 5000, '{"role":"user"}'))
    path = str(mixed_v24_db)
    first, last = opencode.read_messages(sid, override=path)
    assert last.role == "user"
    if v2_completed is None:
        assert first.text == "stale v1 body"
        assert [t["name"] for t in first.tool_use] == ["Read"]
        assert opencode.read_token_usage(sid, override=path)["input"] == 77
        with closing(sqlite3.connect(mixed_v24_db)) as db, db:
            db.execute("ALTER TABLE part RENAME COLUMN time_created TO unknown_time")
        # A failing legacy part query must leave the last readable v2 row intact.
        assert [m.text for m in opencode.read_messages(sid, override=path)] == ["v2"]
    else:
        assert first.text == "v2"
