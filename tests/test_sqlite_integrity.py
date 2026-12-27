"""Damaged history rows must be observable without exposing their payloads."""
import sqlite3
from contextlib import closing

import pytest

from ai_r.parsers import opencode, zcode
from tests.test_opencode_v24 import _create_mixed_v24_db


@pytest.mark.parametrize("parser,fixture,sid,mid", [
    (opencode, "fake_opencode_db", "test-oc-1", "m-0"),
    (zcode, "fake_zcode_db", "sess_test-zc-1", "zc-m-0"),
])
@pytest.mark.parametrize("table,field,bad", [
    ("message", "id", "SECRET-bad-json"),
    ("part", "message_id", '["SECRET"]'),
    ("message", "id", b"\xff"),
    ("part", "message_id", b"\xff"),
    ("part", "message_id", b'{"type":"text","text":"\xff"}'),
])
def test_read_around_corrupt_row(request, caplog, parser, fixture, sid, mid, table, field, bad):
    path = request.getfixturevalue(fixture)
    original = parser.read_messages(sid, override=str(path))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"UPDATE {table} SET data=CAST(? AS TEXT) WHERE {field}=?", (bad, mid))
    listed = {s.uuid: s for s in parser.list_sessions(override=str(path))}
    status = parser.read_session(sid, override=str(path)).completeness
    assert status == listed[sid].completeness
    assert status["status"] == "partial"
    assert status["issues"] == {f"{table}s": 1}
    assert "SECRET" not in str(status)
    assert all(item.completeness["status"] != "partial" for key, item in listed.items() if key != sid)
    assert parser.read_messages(sid, override=str(path)) == original[1:]
    assert len(caplog.records) == 1
    assert f"{table}s=1" in caplog.text and "SECRET" not in caplog.text


@pytest.mark.parametrize("bad", ["SECRET", b"\xff"])
def test_v2_salvages_parts_and_reports_once(tmp_path, caplog, bad):
    path = tmp_path / "mixed.db"
    _create_mixed_v24_db(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE session_message SET data=CAST(? AS TEXT) WHERE id IN ('m-usr','m-asst')", (bad,))
        db.execute("UPDATE session_part SET data=CAST(? AS TEXT) WHERE message_id='m-asst' AND ordinal=0", (bad,))
    status = opencode.read_session("ses_v2_parent", override=str(path)).completeness
    assert next(s.completeness for s in opencode.list_sessions(override=str(path))
                if s.uuid == "ses_v2_parent") == status
    assert status["status"] == "partial"
    assert status["issues"] == {"messages": 2, "parts": 1}
    messages = opencode.read_messages("ses_v2_parent", override=str(path))
    assert [m.role for m in messages] == ["assistant"]
    assert messages[0].tool_use
    assert len(caplog.records) == 1
    assert "messages=2 parts=1" in caplog.text and "SECRET" not in caplog.text


def test_zcode_compaction_only(fake_zcode_db):
    sid = "sess_test-zc-1"
    with closing(sqlite3.connect(fake_zcode_db)) as db, db:
        db.execute("UPDATE part SET data=? WHERE session_id=?", ('{"type":"compaction"}', sid))
    status = zcode.read_session(sid, override=str(fake_zcode_db)).completeness
    assert status["status"] == "compaction_only"
    assert status["compactions"] > 0


def test_part_follows_owning_message(fake_opencode_db):
    with closing(sqlite3.connect(fake_opencode_db)) as db, db:
        db.execute("UPDATE part SET data='{', session_id='test-oc-2' WHERE message_id='m-0'")
    items = {s.uuid: s.completeness for s in opencode.list_sessions(override=str(fake_opencode_db))}
    assert items["test-oc-1"]["issues"] == {"parts": 1}
    assert items["test-oc-2"]["status"] == "metadata_only"
    assert not items["test-oc-2"]["issues"]


def test_valid_parts_survive_damage_in_same_message(fake_opencode_db, caplog):
    path = fake_opencode_db
    sid = "test-oc-1"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)", ("bad", "m-0", sid, 0, 0, "null"))
    assert [m.text for m in opencode.read_messages(sid, override=str(path))] == ["Hello", "Hi there"]
    assert len(caplog.records) == 1 and "messages=0 parts=1" in caplog.text
    caplog.clear()
    intact = opencode.read_messages("test-oc-2", override=str(path))
    assert [m.role for m in intact] == ["assistant"]
    assert not caplog.records


def test_v2_ignores_malformed_files_metadata(tmp_path):
    path = tmp_path / "mixed.db"
    _create_mixed_v24_db(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""UPDATE session_message SET data='{"text":"one","files":1}' WHERE id='m-usr'""")
    user, assistant = opencode.read_messages("ses_v2_parent", override=str(path))
    assert user.text == "one" and not user.user_refs
    assert assistant.tool_use
