"""Hermetic tests for the core per-process read caches (F1, RCA RC-1).

Spec: every hot core call (``iter_events`` → ``get_body`` / ``query`` / the
plan projections / ``audit_brief``) used to re-run the parser's full corpus
scan AND a full message parse on every invocation.  The core now keeps two
shared caches in :mod:`ai_r.parsers._common`:

* the INVENTORY cache — ``list_sessions`` per agent, revalidated by a
  stat-only signature of the parser's ``source_roots()`` (moved verbatim
  from ``mcp_server``; the MCP ``list_sessions`` wrapper now shares it), and
* a bounded LRU ``read_messages`` cache keyed by
  ``(agent, uuid, path, mtime_ns, size)``.

Freshness contract (same as the haystack cache): a HIT must be
byte-identical to a MISS — any change (new/removed file, mtime bump, or a
same-mtime size change) alters the signature/key and forces a fresh
scan/parse.  Fail-open: a session the inventory cannot resolve, or a source
path that cannot be statted, bypasses the cache entirely (never a pinned
stale answer, never a crash).

The counting fake parser is mounted on the Claude slot over a per-test temp
root, so every case is hermetic and the seams observe ONLY this test's
scans/parses.
"""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ai_r.events.model import iter_events
from ai_r.parsers import AgentName, PARSERS, Session
from ai_r.parsers import _common


@pytest.fixture(autouse=True)
def _clear_core_caches():
    """Isolate every case from warm entries left by earlier tests."""

    def _clear() -> None:
        _common._agent_sessions_cache.clear()
        _common._msg_cache.clear()
        _common._msg_cache_bytes = 0

    _clear()
    yield
    _clear()


def _make_parser(root: Path, calls: dict) -> SimpleNamespace:
    """A counting fake parser over a real (temp) source root.

    ``list_sessions`` stamps the scan ordinal into the session title and
    ``read_messages`` stamps the parse ordinal into the message text, so a
    served-from-cache result is distinguishable by CONTENT, not just by
    call count.  Two sessions share the root so LRU interactions are
    observable.
    """
    root.mkdir(parents=True, exist_ok=True)
    s1 = root / "s1.jsonl"
    s2 = root / "s2.jsonl"
    s1.write_text('{"n": 1}\n', encoding="utf-8")
    s2.write_text('{"n": 2}\n', encoding="utf-8")

    def fake_list_sessions(base_dir=None):
        calls["scan"] += 1
        return [
            Session(
                uuid="cache-probe-1",
                agent=AgentName.CLAUDE,
                title=f"probe scan {calls['scan']}",
                date=datetime(2026, 6, 14, 10, 0, tzinfo=timezone.utc),
                path=str(s1),
                message_count=1,
            ),
            Session(
                uuid="cache-probe-2",
                agent=AgentName.CLAUDE,
                title=f"probe scan {calls['scan']}",
                date=datetime(2026, 6, 14, 10, 1, tzinfo=timezone.utc),
                path=str(s2),
                message_count=1,
            ),
        ]

    def fake_read_messages(uuid, base_dir=None):
        calls["parse"] += 1
        name = "s1.jsonl" if uuid == "cache-probe-1" else "s2.jsonl"
        return [
            SimpleNamespace(role="user", text=f"parse {calls['parse']} of {name}")
        ]

    return SimpleNamespace(
        list_sessions=fake_list_sessions,
        read_messages=fake_read_messages,
        source_roots=lambda base_dir=None: [str(root)],
    )


# --- (a) inventory cache: iter_events must not rescan a warm corpus ----------


def test_uuid_cold_search_skips_large_rollout_but_preserves_other_queries(fake_codex_session, monkeypatch):
    from ai_r.events import query
    from ai_r.parsers import codex

    needle = "70429583-f557-45bf-b1bb-ac2699619e34"
    other = "21538092-3221-4c52-9924-983558899830"
    original = fake_codex_session.read_text()
    fake_codex_session.write_text(original.replace("Done.", "x" * 300_000 + other))
    escaped = fake_codex_session.with_name("rollout-escaped.jsonl")
    escaped.write_text(original.replace("test-codex-1", "escaped").replace(
        "Done.", "x" * 300_000 + r"\u0037" + needle[1:].upper()))
    reference = query(agent="codex", text=needle, limit=0, scanned_sessions_out={})
    assert [row["session_id"] for row in reference] == ["escaped"]
    _common._msg_cache.clear()
    _common._agent_sessions_cache.clear()
    codex._cacheable_summary.cache_clear()
    scan = codex._session_records
    scanned = []

    def trace(path, *args, **kwargs):
        scanned.append(path)
        return scan(path, *args, **kwargs)

    monkeypatch.setattr(codex, "_session_records", trace)
    assert query(agent="codex", text=needle, limit=0) == reference
    assert scanned == [escaped]
    assert [r["session_id"] for r in query(agent="codex", text=other)] == ["test-codex-1"]


def test_uuid_nested_tool_escape_in_large_rollout(fake_codex_session):
    import json
    from ai_r.events import query

    needle = "70429583-f557-45bf-b1bb-ac2699619e34"
    call = {"type": "response_item", "payload": {
        "type": "function_call", "name": "exec", "call_id": "t",
        "arguments": json.dumps({"command": "x" * 300_000 + needle})}}
    raw = json.dumps(call).replace(needle, needle.replace("-", r"\u005cu002d", 1))
    fake_codex_session.write_text(fake_codex_session.read_text() + raw + "\n")
    expected = query(agent="codex", text=needle, scanned_sessions_out={})
    assert len(expected) == 1
    assert query(agent="codex", text=needle) == expected


def test_uuid_unreadable_external_plan_without_mention(fake_antigravity_brain_with_transcript):
    from ai_r.events import query
    from ai_r.parsers._history import read_checked

    plan = fake_antigravity_brain_with_transcript / "implementation_plan.md"
    plan.write_bytes(b"\xff")
    needle = "70429583-f557-45bf-b1bb-ac2699619e34"
    assert read_checked(query, agent="antigravity", text=needle) == ([], True)


def test_uuid_index_survives_process_restart_without_transcript(fake_codex_session, monkeypatch, tmp_path):
    from ai_r.events import query, _uuid_index
    from ai_r.parsers import codex

    needle = "70429583-f557-45bf-b1bb-ac2699619e34"
    cache = tmp_path / "cache"
    monkeypatch.setenv("AI_R_UUID_INDEX_DIR", str(cache))
    path = fake_codex_session
    original = path.read_text()
    path.write_text(original.replace("Done.", "private text " + needle))
    first = query(text=needle, agent="codex")
    assert first
    files = list(cache.iterdir())
    assert files and all(b"private text" not in f.read_bytes() and b"/tmp/work" not in f.read_bytes() for f in files)
    _uuid_index._entries.clear()
    _common._agent_sessions_cache.clear()
    _common._msg_cache.clear()
    _common._msg_cache_bytes = 0
    monkeypatch.setattr(codex, "list_sessions", lambda: pytest.fail("unnecessary full inventory"))
    assert query(text=needle, agent="codex") == first
    path.write_text(original)
    assert query(text=needle, agent="codex") == []


def test_opencode_changed_db_does_not_rescan_other_roots(fake_opencode_db, monkeypatch, tmp_path):
    import sqlite3
    from contextlib import closing
    from ai_r.events import query
    from ai_r.parsers import opencode

    needle = "06e65c32-8c6b-4027-a1db-81579297cffb"
    other = tmp_path / "other.db"
    with closing(sqlite3.connect(fake_opencode_db)) as db, closing(sqlite3.connect(other)) as clone:
        db.backup(clone)
        with clone:
            clone.execute("UPDATE session SET id=id||'-other'")
    monkeypatch.setattr(opencode, "_resolve_db_paths", lambda *args: [str(fake_opencode_db), str(other)])
    assert not query(agent="opencode", text=needle)
    with closing(sqlite3.connect(fake_opencode_db)) as db, db:
        db.execute("UPDATE part SET data=? WHERE message_id='m-0'", ('{"type":"text","text":"' + needle + '"}',))
    read = opencode._v1_sessions_from_conn

    def check(conn, path, *args, **kwargs):
        assert path != str(other)
        return read(conn, path, *args, **kwargs)

    monkeypatch.setattr(opencode, "_v1_sessions_from_conn", check)
    assert [row["session_id"] for row in query(agent="opencode", text=needle)] == ["test-oc-1"]


def test_opencode_uuid_search_rechecks_changed_parts_only(fake_opencode_db, monkeypatch, tmp_path):
    import sqlite3
    from contextlib import closing
    from ai_r.events import query, _uuid_index
    from ai_r.parsers import opencode

    needle = "6492b334-31ca-4740-accf-c80caa66bc86"
    monkeypatch.setenv("AI_R_UUID_INDEX_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("OPENCODE_DB", str(fake_opencode_db))
    with closing(sqlite3.connect(fake_opencode_db)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("UPDATE session SET time_updated=time_updated+1")
        db.commit()
        assert not query(agent="opencode", text=needle)
        db.execute("UPDATE part SET data=? WHERE message_id='m-0'",
                   ('{"type":"text","text":"' + needle + '"}',))
        db.commit()
    _uuid_index._entries.clear()
    _common._msg_cache.clear()
    read = opencode.read_resolved_messages
    scanned = []

    def trace(session):
        scanned.append(session.uuid)
        return read(session)

    monkeypatch.setattr(opencode, "read_resolved_messages", trace)
    hits = query(agent="opencode", text=needle, limit=0)
    assert [hit["session_id"] for hit in hits] == ["test-oc-1"]
    assert scanned == ["test-oc-1"]
    with closing(sqlite3.connect(fake_opencode_db)) as db, db:
        db.execute("DELETE FROM part WHERE message_id='m-0'")
    assert not query(agent="opencode", text=needle)
    assert scanned == ["test-oc-1", "test-oc-1"]


def test_opencode_reuses_unchanged_database_fingerprints(fake_opencode_db, monkeypatch, tmp_path):
    import sqlite3
    from contextlib import closing
    from shutil import copyfile

    from ai_r.events import query
    from ai_r.parsers import opencode

    archive = tmp_path / "archive.db"
    copyfile(fake_opencode_db, archive)
    with closing(sqlite3.connect(archive)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("UPDATE session SET id='archived' WHERE id='test-oc-2'")
        db.execute("UPDATE message SET session_id='archived' WHERE session_id='test-oc-2'")
    monkeypatch.setattr(opencode, "_resolve_db_paths", lambda *args: [str(fake_opencode_db), str(archive)])
    needle = "6492b334-31ca-4740-accf-c80caa66bc86"
    assert not query(agent="opencode", text=needle)
    scanned = []
    read = opencode.session_fingerprints

    def trace(conn, ids):
        scanned.append(ids)
        return read(conn, ids)

    monkeypatch.setattr(opencode, "session_fingerprints", trace)
    with closing(sqlite3.connect(fake_opencode_db)) as db, db:
        db.execute("UPDATE part SET data=? WHERE message_id='m-0'",
                   ('{"type":"text","text":"' + needle + '"}',))
    assert [hit["session_id"] for hit in query(agent="opencode", text=needle)] == ["test-oc-1"]
    assert scanned == [{"test-oc-1", "test-oc-2"}]


def test_damaged_index_is_rebuilt(fake_codex_session, monkeypatch, tmp_path):
    from ai_r.events import query
    from ai_r.events._uuid_store import Store, digest
    from ai_r.parsers import codex

    needle = "6492b334-31ca-4740-accf-c80caa66bc86"
    monkeypatch.setenv("AI_R_UUID_INDEX_DIR", str(tmp_path / "cache"))
    fake_codex_session.write_text(fake_codex_session.read_text().replace("Done.", needle))
    expected = query(agent="codex", text=needle)
    store = Store("CODEX", codex.source_roots())
    assert store.version == digest(store.signature)
    store.path.write_bytes(b"corrupted")
    assert query(agent="codex", text=needle) == expected
    assert Store("CODEX", codex.source_roots()).records == store.records


def test_interrupted_brain_walk_does_not_persist_a_false_miss(
    fake_antigravity_brain_with_transcript, monkeypatch
):
    from ai_r.events import query

    needle = "8420b709-35f4-4f67-8543-1550cf30ff09"
    transcript = fake_antigravity_brain_with_transcript / ".system_generated/logs/transcript_full.jsonl"
    transcript.write_text(transcript.read_text().replace("Set up the lab", needle))
    with monkeypatch.context() as patch:
        def fail(path):
            raise OSError("temporary failure")
        patch.setattr(Path, "iterdir", fail)
        assert query(agent="antigravity", text=needle) == []
    assert len(query(agent="antigravity", text=needle)) == 1


def test_codex_restart_skips_unchanged_headers_when_another_file_changes(
    fake_codex_session, monkeypatch, tmp_path
):
    from ai_r.events import query, _uuid_index
    from ai_r.parsers import codex

    needle = "b56f5089-009f-45eb-a9fc-cac33296f607"
    monkeypatch.setenv("AI_R_UUID_INDEX_DIR", str(tmp_path / "cache"))
    assert not query(agent="codex", text=needle)
    _uuid_index._entries.clear()
    _common._agent_sessions_cache.clear()
    _common._msg_cache.clear()
    other = fake_codex_session.with_name("rollout-new.jsonl")
    other.write_text(fake_codex_session.read_text().replace("test-codex-1", "new-session").replace("Done.", needle))
    read = codex._header_uuid

    def check(path, stamp, source):
        assert path != fake_codex_session
        return read(path, stamp, source)

    monkeypatch.setattr(codex, "_header_uuid", check)
    assert [row["session_id"] for row in query(agent="codex", text=needle)] == ["new-session"]


def test_transient_header_failure_does_not_persist_a_false_miss(fake_codex_session, monkeypatch):
    from ai_r.events import query, _uuid_index
    from ai_r.parsers import codex

    needle = "dae5d084-e676-4dc1-be32-380ee428f0cb"
    fake_codex_session.write_text(fake_codex_session.read_text().replace("Done.", needle))
    expected = query(agent="codex", text=needle)
    assert expected
    _uuid_index._entries.clear()
    _common._agent_sessions_cache.clear()
    _common._msg_cache.clear()
    _common._msg_cache_bytes = 0
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("temporary failure")
        patch.setattr(codex, "_header_uuid", fail)
        query(agent="codex", text=needle)
    assert query(agent="codex", text=needle) == expected
    scanned = {}
    assert query(agent="codex", text=needle, scanned_sessions_out=scanned) == expected
    assert [s.uuid for s in scanned["codex"]] == ["test-codex-1"]


def test_uuid_search_reuses_events_and_rechecks_changed_sources(fake_codex_session, monkeypatch):
    import json
    from ai_r.events import query
    from ai_r.parsers import codex

    needle = "9f8f04e2-faee-4657-81d2-feb3c458cf0c"
    original = fake_codex_session.read_text()
    overlap = "11111111-2222-3333-4444-555555555555"
    other = "55555555-6666-7777-8888-999999999999"
    call = {"type": "response_item", "payload": {
        "type": "function_call", "name": "exec", "call_id": "t",
        "arguments": json.dumps({"command": "x" * 300 + needle.upper() + overlap + other[8:]})}}
    fake_codex_session.write_text(original + json.dumps(call) + "\n")
    first = query(agent="codex", text=needle)
    assert len(first) == 1 and first[0]["text"] == "exec"
    _common._msg_cache.clear()
    _common._msg_cache_bytes = 0
    read = codex.read_resolved_messages
    calls = []

    def counted(session):
        calls.append(session.uuid)
        return read(session)

    monkeypatch.setattr(codex, "read_resolved_messages", counted)
    assert query(agent="codex", text=needle.upper()) == first
    assert not calls
    assert query(agent="codex", text=other) == first
    assert query(agent="codex", text=overlap) == first
    calls.clear()
    fake_codex_session.write_text(original)
    assert query(agent="codex", text=needle) == []
    assert calls == ["test-codex-1"]


def test_uuid_search_sees_in_place_antigravity_edits(fake_antigravity_brain_with_transcript):
    from ai_r.events import query

    brain = fake_antigravity_brain_with_transcript
    transcript = brain / ".system_generated/logs/transcript_full.jsonl"
    needle = "b397f58a-f49d-4898-9893-4f8f22969823"
    first = transcript.read_text().replace("Set up the lab", needle)
    transcript.write_text(first)
    assert query(agent="antigravity", text=needle)
    before = transcript.stat()
    transcript.write_text(first.replace(needle, "x" * len(needle)))
    os.utime(transcript, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert not query(agent="antigravity", text=needle)


def test_unreadable_plan_cannot_hide_messages_or_pin_a_miss(
    fake_antigravity_brain_with_transcript, monkeypatch
):
    from ai_r.events import query

    brain = fake_antigravity_brain_with_transcript
    transcript = brain / ".system_generated/logs/transcript_full.jsonl"
    needle = "d8984f6d-9eea-4cad-af3e-08d8bccb3f89"
    transcript.write_text(transcript.read_text().replace("Set up the lab", needle))
    plan = brain / "implementation_plan.md"
    plan.write_bytes(b"\xff")
    assert [row["type"] for row in query(agent="antigravity", text=needle)] == ["user_turn"]
    plan.write_text("# " + needle)
    read = Path.read_text

    def fail_plan(path, *args, **kwargs):
        if path == plan:
            raise OSError("transient read failure")
        return read(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", fail_plan)
        assert len(query(agent="antigravity", text=needle)) == 1
    assert {row["type"] for row in query(agent="antigravity", text=needle)} == {"user_turn", "plan_event"}


def test_escaped_surrogate_cannot_hide_adjacent_events(fake_codex_session):
    import json
    from ai_r.events import query
    from ai_r.parsers import codex

    needle = "666ee893-3909-410d-b419-1216b054d060"
    lines = fake_codex_session.read_text().splitlines()
    for i, text in enumerate((needle, "\ud800", needle + "😀"), 1):
        record = json.loads(lines[1])
        record["payload"]["content"][0]["text"] = text
        lines.insert(i, json.dumps(record))
    fake_codex_session.write_text("\n".join(lines) + "\n")
    status = codex.read_session("test-codex-1").completeness
    assert status["status"] == "partial" and status["issues"] == {"invalid_encoding": 1}
    rows = query(agent="codex", text=needle)
    assert [row["text"] for row in rows] == [needle, needle + "😀"]


def test_uuid_plan_result_masks_copied_refs_on_each_read(fake_antigravity_brain_with_transcript):
    from ai_r.events import query

    needle = "92d5bc9d-8fd8-49dd-847a-18a9883a5d92"
    secret = "gh" + "p_" + "x" * 36
    plan = fake_antigravity_brain_with_transcript / "implementation_plan.md"
    plan.write_text(f"# {needle} {secret}")
    params = dict(agent="antigravity", text=needle, type="plan_event")
    raw = query(**params, redact=False)
    assert secret in str(raw)
    assert secret not in str(query(**params))
    assert query(**params, redact=False) == raw


def test_uuid_search_overlaps_independent_inventory_reads(
    fake_codex_session, fake_opencode_db, monkeypatch
):
    from ai_r.events import query
    from ai_r.events._uuid_index import SearchIndex

    needle = "6815af1f-6190-4cd3-8c09-7618581fd596"
    fake_codex_session.write_text(fake_codex_session.read_text().replace("Done.", needle))
    monkeypatch.setenv("OPENCODE_DB", str(fake_opencode_db))
    barrier = threading.Barrier(2)
    read = SearchIndex.sessions

    def check(index):
        if index.agent in ("CODEX", "OPENCODE"):
            barrier.wait(timeout=2)
        return read(index)

    monkeypatch.setattr(SearchIndex, "sessions", check)
    assert [r["session_id"] for r in query(text=needle)] == ["test-codex-1"]


def test_uuid_query_matches_full_event_scan_across_six_agents(
    fake_claude_session, fake_codex_session, fake_pi_session,
    fake_antigravity_brain_with_transcript, fake_opencode_db, fake_zcode_db, monkeypatch
):
    import json
    import sqlite3
    from contextlib import closing
    from ai_r.events import query

    needle = "783aab0b-4372-4a23-ade6-c2638c2fc108"
    monkeypatch.setenv("OPENCODE_DB", str(fake_opencode_db))
    for path in (fake_claude_session, fake_codex_session, fake_pi_session):
        lines = path.read_text().splitlines()
        for index, line in enumerate(lines):
            row = json.loads(line)
            payload = row.get("payload", row.get("message", {}))
            if payload.get("role") == "user":
                if isinstance(payload["content"], list):
                    payload["content"][0]["text"] = needle
                else:
                    payload["content"] = needle
                lines[index] = json.dumps(row)
                break
        path.write_text("\n".join(lines) + "\n")
    transcript = fake_antigravity_brain_with_transcript / ".system_generated/logs/transcript_full.jsonl"
    transcript.write_text(transcript.read_text().replace("Set up the lab", needle))
    for path, mid in ((fake_opencode_db, "m-0"), (fake_zcode_db, "zc-m-0")):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE part SET data=? WHERE message_id=?", (json.dumps({"type": "text", "text": needle}), mid))
    full = [
        e.id for e in iter_events()
        if needle in (e.text or "").lower() or needle in (e.body or "").lower()
    ]
    first = query(text=needle)
    assert {row["agent"] for row in first} == {"claude", "codex", "pi", "antigravity", "opencode", "zcode"}
    assert sorted(row["id"] for row in first) == sorted(full)
    assert query(text=needle.upper()) == first
    assert query(text=needle, limit=2) == first[:2]


def test_inventory_session_is_reused_for_body_search(fake_codex_session, monkeypatch):
    from ai_r.parsers import codex
    from ai_r.events import query

    def forbidden(*args, **kwargs):
        pytest.fail("a resolved inventory entry should not be looked up again")

    monkeypatch.setattr(codex, "read_session", forbidden)
    result = query(agent="codex", type="user_turn", limit=0)
    assert [event["session_id"] for event in result] == ["test-codex-1"]


def test_stale_inventory_cannot_attribute_new_transcript_to_old_id(fake_codex_session, monkeypatch):
    from ai_r.parsers import codex

    original = codex.list_sessions()
    monkeypatch.setattr(codex, "list_sessions", lambda: original)
    fake_codex_session.write_text(fake_codex_session.read_text().replace("test-codex-1", "new-id"))
    assert list(iter_events(agent="codex")) == []


def test_duplicate_claude_id_does_not_mix_sources(fake_claude_session):
    from ai_r.events import get_body

    other = fake_claude_session.parent.parent / "other" / fake_claude_session.name
    other.parent.mkdir()
    other.write_text(fake_claude_session.read_text().replace("Hello", "Other"))
    events = [event for event in iter_events(agent="claude") if event.type == "user_turn"]
    assert len(events) == 1
    assert get_body(events[0].id, agent="claude")["text"] == events[0].text


def test_zcode_rollout_copy_cannot_shadow_original(fake_zcode_rollout):
    from ai_r.events import get_body

    copy = fake_zcode_rollout.with_name("model-io-sess_copy.jsonl")
    copy.write_text(fake_zcode_rollout.read_text().replace("Scan the fixture", "Copy the fixture"))
    events = [event for event in iter_events(agent="zcode") if event.type == "user_turn"]
    assert events
    for event in events:
        assert get_body(event.id, agent="zcode")["text"] == event.text
    fake_zcode_rollout.unlink()
    assert list(iter_events(agent="zcode")) == []


def test_iter_events_warm_repeat_skips_rescan_and_reparse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Second ``iter_events`` over an unchanged root: 0 extra scans, 0 parses."""
    calls = {"scan": 0, "parse": 0}
    parser = _make_parser(tmp_path / "root", calls)
    monkeypatch.setitem(PARSERS, AgentName.CLAUDE, parser)

    list(iter_events(agent="claude", session="cache-probe-1"))
    out2 = list(iter_events(agent="claude", session="cache-probe-1"))

    assert calls["scan"] == 1
    assert calls["parse"] == 1
    # Warm content is the FIRST parse's, byte-identical (served from cache).
    assert out2[0].text == "parse 1 of s1.jsonl"


def test_iter_events_mtime_bump_invalidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed file mtime is a changed signature → fresh scan + reparse."""
    calls = {"scan": 0, "parse": 0}
    root = tmp_path / "root"
    parser = _make_parser(root, calls)
    monkeypatch.setitem(PARSERS, AgentName.CLAUDE, parser)

    list(iter_events(agent="claude", session="cache-probe-1"))
    os.utime(root / "s1.jsonl", ns=(1, 1))
    list(iter_events(agent="claude", session="cache-probe-1"))

    assert calls["scan"] == 2
    assert calls["parse"] == 2


# --- (b) read_messages LRU cache ---------------------------------------------


def test_read_messages_warm_repeat_returns_same_object(
    tmp_path: Path,
) -> None:
    """Warm repeat: one parse, the SAME list object (shared, treat immutable)."""
    calls = {"scan": 0, "parse": 0}
    parser = _make_parser(tmp_path / "root", calls)

    first = _common.cached_read_messages("CLAUDE", parser, "cache-probe-1")
    second = _common.cached_read_messages("CLAUDE", parser, "cache-probe-1")

    assert calls["parse"] == 1
    assert first is second


def test_read_messages_same_mtime_size_change_invalidates(
    tmp_path: Path,
) -> None:
    """An append with a preserved mtime still invalidates (size is signed)."""
    calls = {"scan": 0, "parse": 0}
    root = tmp_path / "root"
    parser = _make_parser(root, calls)
    target = root / "s1.jsonl"

    _common.cached_read_messages("CLAUDE", parser, "cache-probe-1")
    st = target.stat()
    with target.open("a", encoding="utf-8") as fh:
        fh.write('{"n": 3}\n')
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
    _common.cached_read_messages("CLAUDE", parser, "cache-probe-1")

    assert calls["parse"] == 2


def test_read_messages_lru_evicts_by_entry_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cap of 1 entry: alternating sessions re-parse the evicted one."""
    monkeypatch.setattr(_common, "_MSG_CACHE_MAX", 1)
    calls = {"scan": 0, "parse": 0}
    parser = _make_parser(tmp_path / "root", calls)

    _common.cached_read_messages("CLAUDE", parser, "cache-probe-1")
    _common.cached_read_messages("CLAUDE", parser, "cache-probe-2")
    _common.cached_read_messages("CLAUDE", parser, "cache-probe-1")

    assert calls["parse"] == 3
    assert len(_common._msg_cache) == 1


def test_read_messages_lru_evicts_by_byte_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Summed source bytes over the cap evict the LRU entry (newest kept)."""
    monkeypatch.setattr(_common, "_MSG_CACHE_MAX", 64)
    # Each fixture file is 9 bytes; a 10-byte cap fits one entry, not two.
    monkeypatch.setattr(_common, "_MSG_CACHE_BYTES_MAX", 10)
    calls = {"scan": 0, "parse": 0}
    parser = _make_parser(tmp_path / "root", calls)

    _common.cached_read_messages("CLAUDE", parser, "cache-probe-1")
    _common.cached_read_messages("CLAUDE", parser, "cache-probe-2")
    _common.cached_read_messages("CLAUDE", parser, "cache-probe-1")

    assert calls["parse"] == 3
    assert len(_common._msg_cache) == 1


def test_read_messages_unknown_uuid_bypasses_cache(tmp_path: Path) -> None:
    """A uuid the inventory cannot resolve is read directly every time."""
    calls = {"scan": 0, "parse": 0}
    parser = _make_parser(tmp_path / "root", calls)

    _common.cached_read_messages("CLAUDE", parser, "cache-probe-42")
    _common.cached_read_messages("CLAUDE", parser, "cache-probe-42")

    assert calls["parse"] == 2
    assert not _common._msg_cache


def test_read_messages_unstattable_path_bypasses_cache(
    tmp_path: Path,
) -> None:
    """A session path that cannot be statted never pins stale content."""
    calls = {"scan": 0, "parse": 0}
    root = tmp_path / "root"
    parser = _make_parser(root, calls)
    gone = root / "gone.jsonl"

    def listing_with_ghost(base_dir=None):
        sessions = parser.list_sessions(base_dir)
        return sessions + [
            Session(
                uuid="cache-ghost",
                agent=AgentName.CLAUDE,
                title="ghost",
                date=datetime(2026, 6, 14, 10, 2, tzinfo=timezone.utc),
                path=str(gone),
                message_count=0,
            )
        ]

    ghost_parser = SimpleNamespace(
        list_sessions=listing_with_ghost,
        read_messages=parser.read_messages,
        source_roots=parser.source_roots,
    )

    _common.cached_read_messages("CLAUDE", ghost_parser, "cache-ghost")
    _common.cached_read_messages("CLAUDE", ghost_parser, "cache-ghost")

    assert calls["parse"] == 2


def test_read_messages_thread_safety_smoke(tmp_path: Path) -> None:
    """Concurrent readers: no crash, bounded parses, stable warm identity.

    The shared http server dispatches sync tools on up to 40 worker threads,
    so both caches must be safe under concurrent mixed-uuid access.  A tiny
    parse delay widens the race window on purpose; the assertions accept
    benign double-parses (last writer wins, both fresh) but require a
    consistent object identity once warm and a cache size within the cap.
    """
    calls = {"scan": 0, "parse": 0}
    parser = _make_parser(tmp_path / "root", calls)
    real_read = parser.read_messages

    def slow_read(uuid, base_dir=None):
        time.sleep(0.002)
        return real_read(uuid, base_dir)

    parser.read_messages = slow_read  # type: ignore[method-assign]

    uuids = ("cache-probe-1", "cache-probe-2")
    barrier = threading.Barrier(8)

    def worker(i: int) -> None:
        barrier.wait()
        for _ in range(25):
            msgs = _common.cached_read_messages("CLAUDE", parser, uuids[i % 2])
            assert msgs, "cache returned an empty message list"

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(8)))

    # Warm identity: after the dust settles, repeats serve the same object.
    a = _common.cached_read_messages("CLAUDE", parser, "cache-probe-1")
    b = _common.cached_read_messages("CLAUDE", parser, "cache-probe-1")
    assert a is b
    assert calls["parse"] >= 2  # at least the two cold misses
    assert calls["parse"] <= 2 + 8  # benign racing double-parses only
    assert len(_common._msg_cache) <= 2
