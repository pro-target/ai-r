"""Persistent UUID membership follows individual ZCode sessions across DB writes."""
from collections import OrderedDict
from contextlib import closing
import json
import re
import sqlite3

import pytest

from ai_r.events import _uuid_index, query
from ai_r.parsers import _common, zcode

_NEEDLE = "d736a095-47e7-418f-a505-c05ea11d7123"


def _restart(monkeypatch):
    monkeypatch.setattr(_uuid_index, "_entries", OrderedDict())
    monkeypatch.setattr(_uuid_index, "_bytes", 0)
    monkeypatch.setattr(_common, "_msg_cache", OrderedDict())
    monkeypatch.setattr(_common, "_msg_cache_bytes", 0)


@pytest.mark.parametrize("agent", ["zcode", "opencode"])
def test_large_db_candidates_follow_owner_and_retry_damage(
    agent, fake_zcode_db, fake_opencode_db, monkeypatch
):
    from ai_r.parsers import _uuid_probe, opencode
    from ai_r.parsers._history import read_checked

    monkeypatch.setattr(_uuid_probe, "MIN_DB_BYTES", 0)
    monkeypatch.setenv("OPENCODE_DB", str(fake_opencode_db))
    path = fake_zcode_db if agent == "zcode" else fake_opencode_db
    parser = zcode if agent == "zcode" else opencode
    mid = "zc-m-0" if agent == "zcode" else "m-0"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        data = json.dumps({"type": "text", "text": _NEEDLE.upper()}).replace("D736", r"\u0044736")
        db.execute("UPDATE part SET data=?,session_id='other' WHERE message_id=?", (data, mid))
        db.commit()
        expected = query(agent=agent, text=_NEEDLE, limit=0, scanned_sessions_out={})
        assert len(expected) == 1
        read = parser.read_resolved_messages
        reads = []

        def trace(session):
            reads.append(session.uuid)
            return read(session)

        monkeypatch.setattr(parser, "read_resolved_messages", trace)
        _restart(monkeypatch)
        assert query(agent=agent, text=_NEEDLE, limit=0) == expected
        assert reads == [expected[0]["session_id"]]
        for damaged in ("{", '{"v":1}\x00', '{"n":' + "1" * 4500 + "}", b'{"text":"\xff"}'):
            db.execute("UPDATE part SET data=CAST(? AS TEXT) WHERE message_id=?", (damaged, mid))
            db.commit()
            for _ in range(2):
                _restart(monkeypatch)
                assert read_checked(query, agent=agent, text=_NEEDLE) == ([], True)


def test_range_probe_retains_message_owner_and_damaged_rows(fake_zcode_db, monkeypatch):
    from ai_r.parsers import _uuid_probe, _zcode_inventory as inventory

    monkeypatch.setattr(inventory, "_FINGERPRINT_ROWS", 1)
    monkeypatch.setattr(inventory, "WORKERS", 2)
    with closing(sqlite3.connect(fake_zcode_db)) as db, db:
        db.execute("UPDATE part SET session_id='wrong',data=? WHERE message_id='zc-m-0'",
                   (json.dumps({"type": "text", "text": _NEEDLE.upper()}),))
        db.execute("UPDATE message SET data='{' WHERE session_id='sess_test-zc-2-sub'")
        db.commit()
        ids = {row[0] for row in db.execute("SELECT id FROM session")}
        assert _uuid_probe.probe_ranges(db, str(fake_zcode_db), ids, _NEEDLE.encode()) == {
            "sess_test-zc-1", "sess_test-zc-2-sub",
        }


@pytest.mark.parametrize("mode", ["dense", "sparse", "freelist_count", "page_count"])
def test_range_probe_avoids_unhelpful_file_wide_hint(fake_zcode_db, monkeypatch, mode):
    from ai_r.parsers import _uuid_probe, _zcode_inventory as inventory

    monkeypatch.setattr(inventory, "_FINGERPRINT_ROWS", 1)
    monkeypatch.setattr(inventory, "WORKERS", 2)
    hints = []

    def track(path, size, parts):
        hints.append(size)
        yield

    monkeypatch.setattr(inventory, "_read_ahead", track)
    with closing(sqlite3.connect(fake_zcode_db)) as db, db:
        if mode == "sparse":
            db.execute("CREATE TABLE temporary_data(data BLOB)")
            db.execute("INSERT INTO temporary_data VALUES(zeroblob(1048576))")
            db.execute("DROP TABLE temporary_data")
        db.execute("UPDATE part SET data=? WHERE message_id='zc-m-0'",
                   (json.dumps({"type": "text", "text": _NEEDLE}),))
        db.commit()
        ids = {row[0] for row in db.execute("SELECT id FROM session")}
        def authorize(action, name, *args):
            if action == sqlite3.SQLITE_PRAGMA and name == mode:
                return sqlite3.SQLITE_IGNORE
            return sqlite3.SQLITE_OK

        db.set_authorizer(authorize)
        assert _uuid_probe.probe_ranges(db, str(fake_zcode_db), ids, _NEEDLE.encode()) == {"sess_test-zc-1"}
        assert hints == ([fake_zcode_db.stat().st_size] if mode == "dense" else [])


def test_invalid_message_id_preserves_damage_diagnostics(fake_zcode_db, monkeypatch):
    from ai_r.parsers import _uuid_probe, _zcode_inventory
    from ai_r.parsers._history import read_checked

    monkeypatch.setattr(_uuid_probe, "MIN_DB_BYTES", 0)
    monkeypatch.setattr(_zcode_inventory, "_FINGERPRINT_ROWS", 1)
    monkeypatch.setattr(_zcode_inventory, "WORKERS", 2)
    with closing(sqlite3.connect(fake_zcode_db)) as db, db:
        db.execute("UPDATE message SET id=CAST(x'FF' AS TEXT) WHERE id='zc-m-0'")
        db.execute("UPDATE part SET message_id=CAST(x'FF' AS TEXT),data='{' WHERE message_id='zc-m-0'")
    expected = read_checked(query, agent="zcode", text=_NEEDLE, scanned_sessions_out={})
    assert expected == ([], True)
    for _ in range(2):
        _restart(monkeypatch)
        assert read_checked(query, agent="zcode", text=_NEEDLE) == expected


def test_large_zcode_missing_part_column_reports_interruption(fake_zcode_db, monkeypatch):
    from ai_r.parsers import _uuid_probe
    from ai_r.parsers._history import read_checked

    monkeypatch.setattr(_uuid_probe, "MIN_DB_BYTES", 0)
    with closing(sqlite3.connect(fake_zcode_db)) as db, db:
        db.execute("ALTER TABLE part RENAME COLUMN sequence TO previous_sequence")
    assert read_checked(query, agent="zcode", text=_NEEDLE) == ([], True)


def test_uuid_search_skips_spawn_metadata_but_keeps_db_and_rollout(fake_zcode_db, fake_zcode_rollout, monkeypatch):
    from ai_r.parsers import _uuid_probe

    monkeypatch.setattr(_uuid_probe, "MIN_DB_BYTES", 0)
    with closing(sqlite3.connect(fake_zcode_db)) as db, db:
        db.execute("UPDATE part SET data=? WHERE message_id='zc-m-0'",
                   (json.dumps({"type": "text", "text": _NEEDLE}),))
    original = fake_zcode_rollout.read_text()
    fake_zcode_rollout.write_text(original.replace("Scan the fixture tree for jsonl files", _NEEDLE))
    expected = query(agent="zcode", text=_NEEDLE, limit=0, scanned_sessions_out={})
    assert len({r["session_id"] for r in expected}) == 2
    _restart(monkeypatch)
    reads = []
    load = zcode._subagent_meta_map

    def trace():
        reads.append(True)
        return load()

    monkeypatch.setattr(zcode, "_subagent_meta_map", trace)
    assert query(agent="zcode", text=_NEEDLE, limit=0) == expected
    assert not reads
    assert any(s.parent_uuid and s.path == str(fake_zcode_rollout) for s in zcode.list_sessions())
    assert len(reads) == 1


def test_zcode_changed_wal_reuses_other_sessions(fake_zcode_db, fake_zcode_rollout, monkeypatch):
    read = zcode.read_resolved_messages
    reads = []

    def trace(session):
        reads.append(session.uuid)
        return read(session)

    monkeypatch.setattr(zcode, "read_resolved_messages", trace)
    sid = "sess_test-zc-1"
    with closing(sqlite3.connect(fake_zcode_db)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        assert query(agent="zcode", text=_NEEDLE) == []
        assert len(reads) == 6
        writer.execute("UPDATE part SET data=?,session_id='wrong' WHERE message_id='zc-m-0'",
                       (json.dumps({"type": "text", "text": _NEEDLE}),))
        writer.commit()
        _restart(monkeypatch)
        reads.clear()
        matches = query(agent="zcode", text=_NEEDLE, limit=0)
        assert [row["session_id"] for row in matches] == [sid]
        assert reads == [sid]
        assert query(agent="zcode", text=_NEEDLE, limit=0, scanned_sessions_out={}) == matches
        for storage, expected in (("BLOB", []), ("TEXT", matches)):
            writer.execute(f"UPDATE part SET data=CAST(data AS {storage}) WHERE message_id='zc-m-0'")
            writer.commit()
            _restart(monkeypatch)
            assert query(agent="zcode", text=_NEEDLE, limit=0) == expected


def test_partial_session_returns_readable_events_and_retries_only_that_session(fake_zcode_db, monkeypatch):
    from ai_r.parsers._history import read_checked

    with closing(sqlite3.connect(fake_zcode_db)) as db, db:
        db.execute("UPDATE part SET data='{' WHERE id='zc-p-3'")
        db.execute("UPDATE part SET data=? WHERE id='zc-p-0'", (json.dumps({"type": "text", "text": _NEEDLE}),))
    matches, interrupted = read_checked(query, agent="zcode", text=_NEEDLE, scanned_sessions_out={})
    assert interrupted and len(matches) == 1
    _restart(monkeypatch)
    read = zcode.read_resolved_messages
    reads = []

    def trace(session):
        reads.append(session.uuid)
        return read(session)

    monkeypatch.setattr(zcode, "read_resolved_messages", trace)
    for expected_reads in (5, 1):
        reads.clear()
        rows, interrupted = read_checked(query, agent="zcode", text=_NEEDLE)
        assert rows == matches and interrupted
        assert len(reads) == expected_reads
        _restart(monkeypatch)
    assert reads == ["sess_test-zc-1"]


def test_old_sqlite_index_cannot_hide_damage(fake_zcode_db, fake_opencode_db, monkeypatch):
    from ai_r._local_index import digest, save_index, uuid_index_dir
    from ai_r.parsers import opencode
    from ai_r.parsers._history import read_checked, sessions_scan_signature

    monkeypatch.setenv("OPENCODE_DB", str(fake_opencode_db))
    for name, parser, path, mid in [
        ("ZCODE", zcode, fake_zcode_db, "zc-m-0"), ("OPENCODE", opencode, fake_opencode_db, "m-0")
    ]:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE part SET data='{' WHERE message_id=?", (mid,))
        roots = parser.source_roots()
        v1 = uuid_index_dir() / (digest((name, roots, 1)) + ".json")
        save_index(v1, [digest(sessions_scan_signature(roots)), []])
        rows, interrupted = read_checked(query, agent=name.lower(), text=_NEEDLE)
        assert not rows and interrupted


def test_part_sequence_changes_session_fingerprint(fake_zcode_db):
    from ai_r.parsers._zcode_inventory import session_fingerprints

    ids = {"sess_test-zc-1", "sess_test-zc-2-sub"}
    with closing(sqlite3.connect(fake_zcode_db)) as db, db:
        before = session_fingerprints(db, ids)
        db.execute("UPDATE part SET sequence=sequence+1 WHERE id='zc-p-3'")
        after = session_fingerprints(db, ids)
    assert [sid for sid in ids if before[sid] != after[sid]] == ["sess_test-zc-1"]


@pytest.mark.parametrize(("table", "column", "decl", "value"), [
    ("message", "session_id", "TEXT COLLATE NOCASE", "SESS_TEST-ZC-1"),
    ("message", "session_id", "INTEGER", 1),
    ("part", "message_id", "TEXT COLLATE NOCASE", "ZC-M-0"),
])
def test_nonstandard_owner_comparisons_follow_sqlite(fake_zcode_db, table, column, decl, value):
    # Rebuild only the selected table with its original keys and data.
    with closing(sqlite3.connect(fake_zcode_db)) as db, db:
        definition = db.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
        restored = re.sub(rf"\b{column}\s+TEXT", f"{column} {decl}", definition, count=1)
        db.execute(f"ALTER TABLE {table} RENAME TO previous")
        db.execute(restored)
        db.execute(f"INSERT INTO {table} SELECT * FROM previous")
        db.execute("DROP TABLE previous")
        if decl == "INTEGER":
            db.execute("UPDATE session SET id='1' WHERE id='sess_test-zc-1'")
        db.execute(f"UPDATE {table} SET {column}=? WHERE id=?", (value, "zc-m-0" if table == "message" else "zc-p-0"))
        db.commit()
        assert query(agent="zcode", text=_NEEDLE) == []
        db.execute("UPDATE part SET data=? WHERE id='zc-p-0'", (json.dumps({"type": "text", "text": _NEEDLE}),))
        db.commit()
        from ai_r.parsers._history import read_checked
        expected = read_checked(query, agent="zcode", text=_NEEDLE, scanned_sessions_out={})
        assert len(expected[0]) == 1 and not expected[1]
        assert read_checked(query, agent="zcode", text=_NEEDLE) == expected


def test_opencode_valid_text_becoming_blob_reopens_membership(fake_opencode_db, monkeypatch):
    from ai_r.parsers._history import read_checked

    monkeypatch.setenv("OPENCODE_DB", str(fake_opencode_db))
    assert read_checked(query, agent="opencode", text=_NEEDLE) == ([], False)
    with closing(sqlite3.connect(fake_opencode_db)) as db, db:
        db.execute("UPDATE part SET data=CAST(data AS BLOB) WHERE message_id='m-0'")
    direct = read_checked(query, agent="opencode", text=_NEEDLE, scanned_sessions_out={})
    assert direct == ([], True)
    assert read_checked(query, agent="opencode", text=_NEEDLE) == direct


def test_parallel_zcode_fingerprints_stable_across_workers_and_growth(fake_zcode_db, monkeypatch):
    from ai_r.parsers import _zcode_inventory as inventory

    monkeypatch.setattr(inventory, "_FINGERPRINT_ROWS", 4)
    monkeypatch.setattr(inventory, "MIN_BYTES", 0)
    with closing(sqlite3.connect(fake_zcode_db)) as db:
        ids = {sid for (sid,) in db.execute("SELECT id FROM session")}
        monkeypatch.setattr(inventory, "WORKERS", 1)
        serial = inventory.session_fingerprints(db, ids)
        monkeypatch.setattr(inventory, "WORKERS", 2)
        assert inventory.session_fingerprints(db, ids) == serial
        db.execute("UPDATE part SET rowid=9223372036854775807 WHERE id='zc-p-0'")
        db.commit()
        grown = inventory.session_fingerprints(db, ids)
        assert {sid for sid in ids if grown[sid] != serial[sid]} == {"sess_test-zc-1"}


def test_shadowed_rowid_keeps_zcode_events_visible(fake_zcode_db, monkeypatch):
    from ai_r.parsers import _zcode_inventory as inventory

    monkeypatch.setattr(inventory, "MIN_BYTES", 0)
    monkeypatch.setattr(inventory, "WORKERS", 2)
    with closing(sqlite3.connect(fake_zcode_db)) as db, db:
        db.execute("ALTER TABLE part ADD COLUMN ROWID INTEGER")
        db.commit()
        assert query(agent="zcode", text=_NEEDLE) == []
        db.execute("UPDATE part SET data=? WHERE id='zc-p-0'", (json.dumps({"type": "text", "text": _NEEDLE}),))
        db.commit()
        assert len(query(agent="zcode", text=_NEEDLE)) == 1


def test_zcode_hashes_read_view_and_recover_after_worker_failure(fake_zcode_db, monkeypatch):
    from ai_r.parsers import _uuid_probe, _zcode_inventory as inventory

    with closing(sqlite3.connect(fake_zcode_db)) as db:
        ids = {sid for (sid,) in db.execute("SELECT id FROM session")}
        monkeypatch.setattr(inventory, "MIN_BYTES", 0)
        monkeypatch.setattr(inventory, "WORKERS", 1)
        expected = inventory.session_fingerprints(db, ids)

        def fail(*args, **kwargs):
            raise RuntimeError("worker unavailable")

        monkeypatch.setattr(inventory, "WORKERS", 2)
        monkeypatch.setattr(inventory, "ProcessPoolExecutor", fail)
        assert inventory.session_fingerprints(db, ids) == expected

        db.executescript("ALTER TABLE part RENAME TO restored; CREATE VIEW part AS SELECT * FROM restored;")
        monkeypatch.setattr(_uuid_probe, "MIN_DB_BYTES", 0)
        assert query(agent="zcode", text=_NEEDLE) == []
        db.execute("UPDATE restored SET data=? WHERE id='zc-p-0'", (json.dumps({"type": "text", "text": _NEEDLE}),))
        db.commit()
        expected_rows = query(agent="zcode", text=_NEEDLE, scanned_sessions_out={})
        assert len(expected_rows) == 1
        assert query(agent="zcode", text=_NEEDLE) == expected_rows
