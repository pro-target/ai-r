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


def test_read_ahead_advances_with_parts_and_never_repeats_pages(tmp_path, monkeypatch):
    import os

    path = tmp_path / "history.sqlite"
    path.touch()
    calls = []
    monkeypatch.setattr(os, "POSIX_FADV_WILLNEED", 3, raising=False)
    monkeypatch.setattr(os, "posix_fadvise", lambda fd, pos, n, advice: calls.append((pos, n)), raising=False)
    block = 128 * 1024
    monkeypatch.setattr(inventory, "_MMAP_BYTES", block)
    monkeypatch.setattr(inventory, "_READ_AHEAD_LIMIT", 2 * block)
    hints = inventory._read_ahead(str(path), 4 * block + 1, 4)
    next(hints)
    assert calls == [(0, block), (block, block)]
    list(hints)
    assert calls == [(0, block), (block, block), (2 * block, block), (3 * block, block), (4 * block, 1)]
    calls.clear()
    list(inventory._read_ahead(str(path), block, 1))
    assert calls == [(0, 0)]  # Small stores retain their single, best-effort hint.
    calls.clear()
    list(inventory._read_ahead(str(path), 2**40, 85))
    assert calls == [(0, 0)]


def test_read_ahead_unavailable_preserves_inventory(fake_zcode_db, monkeypatch, tmp_path):
    import os

    path = str(fake_zcode_db)
    monkeypatch.setenv("AI_R_HOME", str(tmp_path / "ref"))
    expected = zcode.list_sessions(override=path)
    monkeypatch.setattr(inventory, "MIN_BYTES", 0)
    monkeypatch.setattr(inventory, "WORKERS", 2)
    monkeypatch.setattr(inventory, "_MMAP_BYTES", 4096)
    monkeypatch.setattr(os, "POSIX_FADV_WILLNEED", 3, raising=False)
    calls = []

    def unavailable(fd, offset, length, advice):
        calls.append((offset, length))
        raise OSError("unsupported")

    def unexpected_rescan(*args):
        raise AssertionError("read-ahead failure restarted the scan")

    monkeypatch.setattr(zcode, "zcode_counts_and_models", unexpected_rescan)
    monkeypatch.setattr(os, "posix_fadvise", unavailable, raising=False)
    _history._inventory.clear()
    monkeypatch.setenv("AI_R_HOME", str(tmp_path / "parallel"))
    actual = zcode.list_sessions(override=path)
    assert calls == [(0, min(fake_zcode_db.stat().st_size, 128 * 1024))]
    assert actual == expected
    assert [s.completeness for s in actual] == [s.completeness for s in expected]
    monkeypatch.delattr(os, "posix_fadvise")
    assert list(inventory._read_ahead(path, 65536, 1)) == []


def test_large_hint_offset_is_optional_on_narrow_platforms(tmp_path, monkeypatch):
    import os

    path = tmp_path / "history.sqlite"
    path.touch()
    offsets = []

    def narrow(fd, offset, length, advice):
        if offset >= 2**31:
            offsets.append(offset)
            raise OverflowError("offset out of range")

    monkeypatch.setattr(os, "POSIX_FADV_WILLNEED", 3, raising=False)
    monkeypatch.setattr(os, "posix_fadvise", narrow, raising=False)
    list(inventory._read_ahead(str(path), 3 * 1024**3, 85))
    assert offsets == [2**31]
