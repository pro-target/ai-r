"""Tests for Antigravity ``run_workflow`` subagent parent and metadata resolution."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from ai_r.parsers import antigravity


def _pb_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_str(field_num: int, text: str) -> bytes:
    raw = text.encode("utf-8")
    return _pb_varint((field_num << 3) | 2) + _pb_varint(len(raw)) + raw


def _pb_bytes(field_num: int, raw: bytes) -> bytes:
    return _pb_varint((field_num << 3) | 2) + _pb_varint(len(raw)) + raw


def _build_meta_blob(
    *,
    project_uri: str | None = None,
    root_uuid: str | None = None,
) -> bytes:
    chunks: list[bytes] = []
    if project_uri is not None:
        chunks.append(_pb_bytes(1, _pb_str(1, project_uri)))
    if root_uuid is not None:
        chunks.append(_pb_str(6, root_uuid))
    return b"".join(chunks)


def _write_conv_db(db_path: Path, blob: bytes) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE trajectory_metadata_blob (id TEXT PRIMARY KEY, data BLOB)"
    )
    conn.execute(
        "INSERT INTO trajectory_metadata_blob (id, data) VALUES ('main', ?)",
        (blob,),
    )
    conn.commit()
    conn.close()


def _write_summaries_db(
    sdb_path: Path,
    *,
    conversation_id: str,
    agent_name: str,
    workspace_uri: str = "file:///repo/proj",
) -> None:
    sdb_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(sdb_path))
    conn.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id TEXT PRIMARY KEY,
            title TEXT NOT NULL DEFAULT "",
            preview TEXT NOT NULL DEFAULT "",
            last_modified_time TEXT NOT NULL,
            workspace_uris TEXT NOT NULL,
            agent_name TEXT NOT NULL DEFAULT "",
            parent_conversation_id TEXT NOT NULL DEFAULT "",
            nesting_depth INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            conversation_id,
            "",
            "",
            "2026-12-04T20:15:22Z",
            json.dumps([workspace_uri]),
            agent_name,
            "",
            0,
        ),
    )
    conn.commit()
    conn.close()


def _write_transcript(brain: Path, records: list[dict]) -> None:
    path = brain / ".system_generated" / "logs" / "transcript_full.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def test_workflow_subagent_f6_root_and_summaries_agent_name(
    tmp_sessions_dir: Path,
) -> None:
    ag_root = tmp_sessions_dir / ".gemini" / "antigravity"
    root_uuid = "1b8b9c59-4677-45f2-b3c0-75fedbeaf6ce"
    child_uuid = "32c17162-2c55-4ea5-8253-0b74eafc6463"
    child_brain = ag_root / "brain" / child_uuid

    _write_transcript(
        child_brain,
        [
            {
                "step_index": 0,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-04T20:15:00Z",
                "content": "Audit summary complete.",
            }
        ],
    )
    _write_conv_db(
        ag_root / "conversations" / f"{child_uuid}.db",
        _build_meta_blob(
            project_uri="file:///repo/proj",
            root_uuid=root_uuid,
        ),
    )
    _write_summaries_db(
        ag_root / "conversation_summaries.db",
        conversation_id=child_uuid,
        agent_name="audit-reader",
        workspace_uri="file:///repo/proj",
    )

    meta = antigravity._load_brain_meta(child_brain)
    assert meta.is_subagent is True
    assert meta.parent_uuid == root_uuid
    assert meta.subagent_type == "audit-reader"

    read_s = antigravity.read_session(child_uuid)
    listed = {s.uuid: s for s in antigravity.list_sessions()}
    assert child_uuid in listed

    for sess in (read_s, listed[child_uuid]):
        assert sess.parent_uuid == root_uuid
        assert sess.kind == "subagent"
        assert sess.extra.get("subagent_type") == "audit-reader"


def test_workflow_subagent_task_log_direct_spawner_beats_root_uuid(
    tmp_sessions_dir: Path,
) -> None:
    ag_root = tmp_sessions_dir / ".gemini" / "antigravity"
    root_uuid = "11111111-1111-4111-8111-111111111111"
    spawner_uuid = "22222222-2222-4222-8222-222222222222"
    child_uuid = "35fc4b41-5dd6-4554-ad30-5d0ffb078852"

    spawner_brain = ag_root / "brain" / spawner_uuid
    _write_transcript(
        spawner_brain,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-04T20:00:00Z",
                "content": "Run workflow readers",
            }
        ],
    )
    task_log = spawner_brain / ".system_generated" / "tasks" / "task-93.log"
    task_log.parent.mkdir(parents=True, exist_ok=True)
    task_log.write_text(
        "Workflow started\n"
        f'- [agent:audit-reader] Reader bd7e1672: done ({child_uuid}): "Report body"\n',
        encoding="utf-8",
    )

    child_brain = ag_root / "brain" / child_uuid
    _write_transcript(
        child_brain,
        [
            {
                "step_index": 0,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-04T20:09:36Z",
                "content": "Done.",
            }
        ],
    )
    _write_conv_db(
        ag_root / "conversations" / f"{child_uuid}.db",
        _build_meta_blob(
            project_uri="file:///repo/proj",
            root_uuid=root_uuid,
        ),
    )

    read_s = antigravity.read_session(child_uuid)
    listed = {s.uuid: s for s in antigravity.list_sessions()}
    assert child_uuid in listed

    for sess in (read_s, listed[child_uuid]):
        assert sess.parent_uuid == spawner_uuid
        assert sess.kind == "subagent"
        assert sess.extra.get("subagent_type") == "audit-reader"
        assert sess.title == "Reader bd7e1672"


def test_root_session_with_self_root_uuid_not_subagent(
    tmp_sessions_dir: Path,
) -> None:
    ag_root = tmp_sessions_dir / ".gemini" / "antigravity"
    session_uuid = "1b8b9c59-4677-45f2-b3c0-75fedbeaf6ce"
    brain = ag_root / "brain" / session_uuid

    _write_transcript(
        brain,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-04T19:00:00Z",
                "content": "Top level session",
            }
        ],
    )
    _write_conv_db(
        ag_root / "conversations" / f"{session_uuid}.db",
        _build_meta_blob(
            project_uri="file:///repo/proj",
            root_uuid=session_uuid,
        ),
    )

    meta = antigravity._load_brain_meta(brain)
    assert meta.is_subagent is False
    assert meta.parent_uuid is None

    read_s = antigravity.read_session(session_uuid)
    listed = {s.uuid: s for s in antigravity.list_sessions()}
    assert session_uuid in listed

    for sess in (read_s, listed[session_uuid]):
        assert sess.parent_uuid is None
        assert sess.kind == "agent"


def _metadata_session(tmp_sessions_dir: Path) -> tuple[Path, str]:
    root = tmp_sessions_dir / ".gemini" / "antigravity"
    uuid = "11111111-1111-4111-8111-111111111111"
    _write_transcript(root / "brain" / uuid, [{
        "step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
        "status": "DONE", "created_at": "2026-12-04T19:00:00Z", "content": "test",
    }])
    return root, uuid


@pytest.mark.parametrize("source", ["conversation", "summaries"])
@pytest.mark.parametrize("sidecar", [None, "-wal", "-journal", "-shm"])
def test_readonly_metadata_first_query(
    tmp_sessions_dir: Path, monkeypatch, source: str, sidecar: str | None
) -> None:
    """A read-only connection can open successfully and fail on its first query."""
    root, uuid = _metadata_session(tmp_sessions_dir)
    if source == "conversation":
        db = root / "conversations" / f"{uuid}.db"
        _write_conv_db(db, _build_meta_blob(project_uri="file:///repo/proj"))
    else:
        db = root / "conversation_summaries.db"
        _write_summaries_db(db, conversation_id=uuid, agent_name="")
    with closing(sqlite3.connect(db)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    if sidecar:
        Path(str(db) + sidecar).touch()
    original = db.read_bytes()
    connect = sqlite3.connect
    calls = []

    class CannotOpenSidecar(sqlite3.Connection):
        def execute(self, *args, **kwargs):
            calls.append(args[0])
            exc = sqlite3.OperationalError("unable to open database file")
            exc.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
            raise exc

    def readonly(path, **kwargs):
        if str(db) + "?mode=ro" in str(path) and "immutable" not in str(path):
            kwargs["factory"] = CannotOpenSidecar
        return connect(path, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", readonly)
    monkeypatch.setattr(shutil, "copyfile", lambda *args: pytest.fail("copied entire database"))
    expected = None if sidecar else "/repo/proj"
    assert antigravity.read_session(uuid).project_dir == expected
    assert next(s for s in antigravity.list_sessions() if s.uuid == uuid).project_dir == expected
    assert calls and db.read_bytes() == original


def test_live_metadata_in_wal(tmp_sessions_dir: Path) -> None:
    root, uuid = _metadata_session(tmp_sessions_dir)
    db = root / "conversations" / f"{uuid}.db"
    _write_conv_db(db, _build_meta_blob(project_uri="file:///old"))
    with closing(sqlite3.connect(db)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("UPDATE trajectory_metadata_blob SET data=?",
                       (_build_meta_blob(project_uri="file:///new"),))
        writer.commit()
        assert Path(str(db) + "-wal").stat().st_size > 0
        assert antigravity.read_session(uuid).project_dir == "/new"


@pytest.mark.parametrize("change", ["replace", "new_wal"])
def test_unstable_metadata_snapshot(tmp_sessions_dir: Path, monkeypatch, change: str) -> None:
    root, uuid = _metadata_session(tmp_sessions_dir)
    db = root / "conversations" / f"{uuid}.db"
    _write_conv_db(db, _build_meta_blob(project_uri="file:///old"))
    connect = sqlite3.connect
    queries = []

    class RacingConnection(sqlite3.Connection):
        def execute(self, statement, *args, **kwargs):
            cursor = super().execute(statement, *args, **kwargs)
            queries.append(statement)
            if change == "new_wal":
                Path(str(db) + "-wal").touch()
            else:
                replacement = db.with_suffix(".new")
                _write_conv_db(replacement, _build_meta_blob(project_uri="file:///new"))
                os.replace(replacement, db)
            return cursor

    def readonly(path, **kwargs):
        if "immutable=1" in str(path):
            kwargs["factory"] = RacingConnection
        elif str(db) + "?mode=ro" in str(path):
            exc = sqlite3.OperationalError("read-only directory")
            exc.sqlite_errorcode = sqlite3.SQLITE_READONLY_DIRECTORY
            raise exc
        return connect(path, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", readonly)
    assert antigravity.read_session(uuid).project_dir is None
    assert len(queries) == 1


def test_temporary_metadata_failure_is_not_cached(tmp_sessions_dir: Path, monkeypatch) -> None:
    from ai_r.parsers._common import cached_list_sessions
    from ai_r.parsers.models import AgentName

    root, uuid = _metadata_session(tmp_sessions_dir)
    db = root / "conversations" / f"{uuid}.db"
    _write_conv_db(db, _build_meta_blob(project_uri="file:///recovered"))
    with monkeypatch.context() as blocked:
        def fail(*args, **kwargs):
            error = sqlite3.OperationalError("database is locked")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
        blocked.setattr(sqlite3, "connect", fail)
        assert cached_list_sessions(AgentName.ANTIGRAVITY, antigravity)[0].project_dir is None
    assert cached_list_sessions(AgentName.ANTIGRAVITY, antigravity)[0].project_dir == "/recovered"
