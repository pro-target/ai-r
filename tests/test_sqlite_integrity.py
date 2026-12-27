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


@pytest.mark.parametrize("parser,fixture,sid", [
    (zcode, "fake_zcode_db", "sess_test-zc-1"),
    (opencode, "fake_opencode_db", "test-oc-1"),
])
@pytest.mark.parametrize("alias", [True, False])
def test_wal_updates_invalidate_inventory_and_bodies(request, parser, fixture, sid, monkeypatch, alias):
    from ai_r.events import query
    from ai_r.parsers._common import _cached_agent_sessions

    path = request.getfixturevalue(fixture)
    source = path
    if alias:
        source = path.with_name("alias.db")
        source.symlink_to(path)
    monkeypatch.setenv("OPENCODE_DB" if parser is opencode else "ZCODE_DB", str(source))
    agent = parser.__name__.split(".")[-1]
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        first = _cached_agent_sessions(agent.upper(), parser)
        assert next(s for s in first if s.uuid == sid).completeness["status"] == "complete"
        assert query(agent=agent, session=sid, type="user_turn")
        before = path.stat().st_mtime_ns
        with db:
            db.execute("UPDATE part SET data='{' WHERE session_id=?", (sid,))
        assert path.stat().st_mtime_ns == before
        second = _cached_agent_sessions(agent.upper(), parser)
        assert next(s for s in second if s.uuid == sid).completeness["status"] == "partial"
        assert not query(agent=agent, session=sid, type="user_turn")


def test_large_zcode_scan_preserves_owner_order_and_diagnostics(fake_zcode_db, monkeypatch, tmp_path):
    import os

    from ai_r.parsers import _history, _zcode_inventory

    path = str(fake_zcode_db)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE part SET session_id='wrong',data='{' WHERE message_id='zc-m-0'")
        db.execute("UPDATE message SET data=? WHERE id='zc-m-1'",
                   ('{"role":"assistant","modelId":"example-model"}',))
    monkeypatch.setenv("AI_R_HOME", str(tmp_path / "reference"))
    expected = zcode.list_sessions(override=path)
    _history._inventory.clear()
    monkeypatch.setenv("AI_R_HOME", str(tmp_path / "candidate"))
    monkeypatch.setattr(_zcode_inventory, "MIN_BYTES", 0)
    monkeypatch.setattr(_zcode_inventory, "WORKERS", 2)
    hints = []

    def unavailable(fd, offset, length, advice):
        hints.append(os.fstat(fd).st_ino)
        raise OSError("unsupported")

    monkeypatch.setattr(os, "posix_fadvise", unavailable, raising=False)
    monkeypatch.setattr(os, "POSIX_FADV_WILLNEED", 3, raising=False)
    monkeypatch.setattr(zcode, "zcode_counts_and_models", lambda *a: pytest.fail("unexpected full rescan"))
    assert zcode.list_sessions(override=path) == expected
    assert hints == [fake_zcode_db.stat().st_ino]
    assert next(s for s in expected if s.uuid == "sess_test-zc-1").completeness["issues"] == {"parts": 1}


def test_zcode_inventory_survives_restart_and_revalidates_wal(fake_zcode_db, monkeypatch, tmp_path):
    from ai_r.parsers import _history

    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    path = str(fake_zcode_db)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("UPDATE session SET title='private title'")
        db.commit()
        # A failed read of a different source must not invalidate this scan.
        monkeypatch.setattr(_history, "_read_interrupted", _history.ContextVar("prior_failure", default=True))
        expected = zcode.list_sessions(override=path)
        files = list((tmp_path / ".cache" / "ai-r" / "zcode-inventory").glob("*.json"))
        assert len(files) == 1
        assert not files[0].stat().st_mode & 0o077
        assert b"private title" not in files[0].read_bytes()
        assert path.encode() not in files[0].read_bytes()
        _history._inventory.clear()
        with monkeypatch.context() as patch:
            patch.setattr(zcode, "zcode_counts_and_models", lambda *args: pytest.fail("repeated full scan"))
            assert zcode.list_sessions(override=path) == expected
        _history._inventory.clear()
        files[0].write_bytes(b"damaged")
        assert zcode.list_sessions(override=path) == expected
        db.execute("UPDATE part SET data='{' WHERE session_id=?", (expected[0].uuid,))
        db.commit()
        _history._inventory.clear()
        changed = zcode.list_sessions(override=path)
        assert changed[0].completeness["status"] == "partial"
        assert changed[1].completeness == expected[1].completeness


def test_repeated_zcode_inventory_reuses_verified_diagnostics(fake_zcode_db, monkeypatch):
    from ai_r.parsers import _history

    original = _history._json_or_none
    calls = []

    def count(raw):
        calls.append(1)
        return original(raw)

    monkeypatch.setattr(_history, "_json_or_none", count)
    first = zcode.list_sessions(override=str(fake_zcode_db))
    assert calls
    expected = first[0].completeness.copy()
    first[0].completeness["status"] = "edited"
    calls.clear()
    second = zcode.list_sessions(override=str(fake_zcode_db))
    assert second[0].completeness == expected
    assert not calls
    with closing(sqlite3.connect(fake_zcode_db)) as db, db:
        db.execute("UPDATE part SET data='{' WHERE session_id=?", (first[0].uuid,))
    changed = zcode.list_sessions(override=str(fake_zcode_db))
    assert changed[0].completeness["status"] == "partial"
    assert calls


@pytest.mark.parametrize("parser,fixture,sid", [
    (zcode, "fake_zcode_db", "sess_test-zc-1"),
    (opencode, "fake_opencode_db", "test-oc-1"),
])
def test_database_replaced_during_inventory_does_not_poison_next_read(request, parser, fixture, sid, monkeypatch):
    path = request.getfixturevalue(fixture)
    replacement = path.with_name("replacement.db")
    with closing(sqlite3.connect(path)) as original, closing(sqlite3.connect(replacement)) as new:
        original.backup(new)
        with new:
            new.execute("UPDATE part SET data='{' WHERE session_id=?", (sid,))
    old = parser._open_db

    def replace(source):
        result = old(source)
        replacement.replace(path)
        monkeypatch.setattr(parser, "_open_db", old)
        return result

    monkeypatch.setattr(parser, "_open_db", replace)
    parser.list_sessions(override=str(path))
    sessions = parser.list_sessions(override=str(path))
    assert next(s for s in sessions if s.uuid == sid).completeness["status"] == "partial"


def test_locked_opencode_with_wal_cannot_cache_an_incomplete_copy(fake_opencode_db, monkeypatch):
    from ai_r.parsers._common import _cached_agent_sessions

    monkeypatch.setenv("OPENCODE_DB", str(fake_opencode_db))
    connect = sqlite3.connect
    with closing(connect(fake_opencode_db)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        with db:
            db.execute("UPDATE part SET data='{' WHERE session_id='test-oc-1'")

        def locked(*args, **kwargs):
            if kwargs.get("uri"):
                raise sqlite3.OperationalError("database is locked")
            return connect(*args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", locked)
        monkeypatch.setattr(opencode.time, "sleep", lambda _: None)
        assert not _cached_agent_sessions("OPENCODE", opencode)
        monkeypatch.setattr(sqlite3, "connect", connect)
        items = _cached_agent_sessions("OPENCODE", opencode)
        assert next(s for s in items if s.uuid == "test-oc-1").completeness["status"] == "partial"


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
