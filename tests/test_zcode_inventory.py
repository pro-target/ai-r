"""Cold inventory must agree with the serial reader, even on damaged rows."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing

from ai_r.parsers import _history, _zcode_inventory as inventory, zcode


def test_missing_message_ids_do_not_collapse_counts(fake_zcode_db, monkeypatch, tmp_path):
    path = str(fake_zcode_db)
    # SQLite permits several NULLs in a non-integer primary key.
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany(
            "INSERT INTO message VALUES (NULL, ?, 1, 1, '{}', 1)",
            [("sess_test-zc-1",), ("sess_test-zc-2-sub",)],
        )
    monkeypatch.setenv("AI_R_HOME", str(tmp_path / "serial"))
    reference = zcode.list_sessions(override=path)
    _history._inventory.clear()
    monkeypatch.setenv("AI_R_HOME", str(tmp_path / "parallel"))
    monkeypatch.setattr(inventory, "MIN_BYTES", 0)
    monkeypatch.setattr(inventory, "WORKERS", 2)
    actual = zcode.list_sessions(override=path)
    assert {s.uuid: s.message_count for s in actual}["sess_test-zc-1"] == 4
    assert actual == reference
    assert [s.completeness for s in actual] == [s.completeness for s in reference]


def test_worker_keeps_only_first_model_positions(fake_zcode_db):
    # Repeated model names should cross the process boundary only once per
    # session and range. Insertion order is deliberately not message order.
    path = str(fake_zcode_db)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM message")
        for i, (ts, model) in enumerate([(5, "B"), (2, "B"), (1, "A"), (1, "B")] * 100):
            db.execute(
                "INSERT INTO message VALUES (?, 'sess_test-zc-1', ?, 0, ?, 0)",
                (f"m{i:03d}", ts, json.dumps({"role": "assistant", "modelId": model})),
            )
    batch = inventory._scan((path, "message", 1, 400))
    assert len(batch.models) == 2
    sessions = zcode.list_sessions(override=path)
    result = inventory._combine([batch], sessions)
    assert result["sess_test-zc-1"].models == ("A", "B")
    assert result["sess_test-zc-1"].message_count == 400


def test_previous_count_cache_cannot_hide_missing_ids(fake_zcode_db):
    from ai_r._local_index import _zcode_cache_path, digest, save_index

    path = str(fake_zcode_db)
    stamp = _history.source_stamp(path)
    # Earlier inventories used only the file stamp and could undercount.
    with closing(sqlite3.connect(path)) as db:
        stale = [[sid, 0, [], "empty", {}, 0] for sid, in db.execute("SELECT id FROM session")]
    save_index(_zcode_cache_path(path), [digest(stamp), stale])
    result = {s.uuid: s for s in zcode.list_sessions(override=path)}
    assert result["sess_test-zc-1"].message_count == 3


def test_recovered_schema_with_duplicate_message_ids_uses_serial_reader(
    fake_zcode_db, monkeypatch, tmp_path,
):
    path = str(fake_zcode_db)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE restored AS SELECT * FROM message;
            DROP TABLE message;
            ALTER TABLE restored RENAME TO message;
            INSERT INTO message SELECT id, 'sess_test-zc-2-sub', time_created,
                time_updated, data, sequence FROM message WHERE id='zc-m-0';
        """)
    monkeypatch.setenv("AI_R_HOME", str(tmp_path / "serial"))
    reference = zcode.list_sessions(override=path)
    _history._inventory.clear()
    monkeypatch.setenv("AI_R_HOME", str(tmp_path / "parallel"))
    monkeypatch.setattr(inventory, "MIN_BYTES", 0)
    monkeypatch.setattr(inventory, "WORKERS", 2)
    actual = zcode.list_sessions(override=path)
    assert actual == reference
    assert [s.completeness for s in actual] == [s.completeness for s in reference]


def test_duplicate_json_keys_follow_the_message_reader(fake_zcode_db, monkeypatch, tmp_path):
    path = str(fake_zcode_db)
    sid = "sess_test-zc-1"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE message SET data=? WHERE id='zc-m-1'",
                   ('{"role":"assistant","modelId":"earlier","modelId":"last"}',))
    expected = zcode.read_session(sid, override=path)
    assert expected.models[0] == "last"
    for name, threshold in (("serial", 10**12), ("parallel", 0)):
        _history._inventory.clear()
        monkeypatch.setenv("AI_R_HOME", str(tmp_path / name))
        monkeypatch.setattr(inventory, "MIN_BYTES", threshold)
        monkeypatch.setattr(inventory, "WORKERS", 2)
        listed = {s.uuid: s for s in zcode.list_sessions(override=path)}
        assert listed[sid].models == expected.models


def test_recovered_equal_positions_keep_single_session_model_order(fake_zcode_db):
    path = str(fake_zcode_db)
    sid = "sess_test-zc-1"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE restored AS SELECT * FROM message WHERE 0;
            DROP TABLE message;
            ALTER TABLE restored RENAME TO message;
        """)
        for model in ("normal", "A"):
            payload = json.dumps({"role": "assistant", "modelId": model})
            db.execute("INSERT INTO message VALUES ('dup', ?, 0, 0, ?, 1)", (sid, payload))
    expected = zcode.read_session(sid, override=path)
    assert expected.models == ("normal", "A")
    assert {s.uuid: s.models for s in zcode.list_sessions(override=path)}[sid] == expected.models
