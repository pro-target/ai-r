"""Public UUID queries reuse verified sources and still see new history."""
from __future__ import annotations

import json
import pytest
from threading import Barrier
from collections import OrderedDict

from ai_r.events import _uuid_index, query
from ai_r.parsers import _common, claude


_NEEDLE = "2e85104e-d387-44b8-ad06-5a431baa79c1"


def test_changed_transcript_reuses_memberships_from_previous_process(
    fake_claude_session, monkeypatch,
):
    original = fake_claude_session.read_text()
    other = fake_claude_session.with_name("other.jsonl")
    other.write_text(original.replace("test-claude-1", "other"))
    assert query(agent="claude", text=_NEEDLE) == []

    # Keep the persistent index but lose parsed messages as on a restart.
    monkeypatch.setattr(_uuid_index, "_entries", OrderedDict())
    monkeypatch.setattr(_uuid_index, "_bytes", 0)
    monkeypatch.setattr(_common, "_msg_cache", OrderedDict())
    monkeypatch.setattr(_common, "_msg_cache_bytes", 0)
    read = claude.read_resolved_messages
    reads = []

    def record(session):
        reads.append(session.uuid)
        return read(session)

    monkeypatch.setattr(claude, "read_resolved_messages", record)
    other.write_text(original.replace("test-claude-1", "other").replace("Hi there!", _NEEDLE))
    assert [r["session_id"] for r in query(agent="claude", text=_NEEDLE)] == ["other"]
    assert reads == ["other"]


def test_antigravity_rebuilds_membership_after_parser_upgrade(
    fake_antigravity_brain_with_transcript,
):
    from ai_r._local_index import digest, save_index, uuid_index_dir
    from ai_r.parsers import antigravity
    from ai_r.parsers._history import sessions_scan_signature, try_source_stamp

    brain = fake_antigravity_brain_with_transcript
    transcript = brain / ".system_generated/logs/transcript_full.jsonl"
    notice = {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "status": "DONE",
              "content": "HTTP 429 Too Many Requests " + _NEEDLE}
    with transcript.open("a") as stream:
        stream.write(json.dumps(notice) + "\n")

    # Version 1 omitted HTTP 429 notices when building its membership list.
    roots = antigravity.source_roots()
    v1 = uuid_index_dir() / (digest(("ANTIGRAVITY", roots, 1)) + ".json")
    key = digest((str(brain), try_source_stamp(str(brain)), brain.name))
    save_index(v1, [digest(sessions_scan_signature(roots)), [[key, brain.name, []]]])

    expected = query(agent="antigravity", text=_NEEDLE, scanned_sessions_out={})
    assert [row["text"] for row in expected] == [notice["content"]]
    assert query(agent="antigravity", text=_NEEDLE) == expected


def test_short_codex_rollouts_probe_before_decoding(fake_codex_session, monkeypatch):
    from ai_r.parsers import codex

    original = fake_codex_session.read_text()
    fake_codex_session.write_text(original.replace("Done.", "x" * 8192))
    other = fake_codex_session.with_name("rollout-other.jsonl")
    other.write_text(original.replace("test-codex-1", "other").replace("Done.", _NEEDLE))
    expected = query(agent="codex", text=_NEEDLE, scanned_sessions_out={})
    assert [row["session_id"] for row in expected] == ["other"]
    codex._cacheable_summary.cache_clear()
    scan = codex._scan_file
    scanned = []

    def trace(path):
        scanned.append(path)
        return scan(path)

    monkeypatch.setattr(codex, "_scan_file", trace)
    assert query(agent="codex", text=_NEEDLE) == expected
    assert scanned == [other]


def test_codex_parallel_probe_keeps_newest_copy_and_reports_failure(fake_codex_session, monkeypatch):
    from ai_r.parsers import codex
    from ai_r.parsers._history import read_checked

    original = fake_codex_session.read_text()
    older = fake_codex_session.with_name("rollout-older.jsonl")
    older.write_text(original.replace("Done.", _NEEDLE))
    fake_codex_session.write_text(original.replace("Done.", "x" * 8192))
    barrier = Barrier(2, timeout=3)
    header = codex._header_uuid

    def parallel(path, stamp, source):
        barrier.wait()
        return header(path, stamp, source)

    monkeypatch.setattr(codex, "_header_uuid", parallel)
    assert read_checked(query, agent="codex", text=_NEEDLE) == ([], False)
    monkeypatch.setattr(codex, "_header_uuid", lambda path, stamp, source: header(path, stamp, source)
                        if path == older else (_ for _ in ()).throw(OSError()))
    fake_codex_session.write_text(original + "\n")
    rows, interrupted = read_checked(query, agent="codex", text=_NEEDLE)
    assert interrupted and len(rows) == 1


def test_codex_replaced_nonmatch_cannot_hide_older_copy(fake_codex_session, monkeypatch):
    from ai_r.parsers import codex
    from ai_r.parsers._history import read_checked

    original = fake_codex_session.read_text()
    older = fake_codex_session.with_name("rollout-older.jsonl")
    older.write_text(original.replace("Done.", _NEEDLE))
    nonmatch = original.replace("Done.", "x" * 8192)
    fake_codex_session.write_text(nonmatch)
    header = codex._header_uuid

    def replace_after_header(path, stamp, source):
        sid = header(path, stamp, source)
        if path == fake_codex_session and sid == "test-codex-1":
            path.write_text(nonmatch.replace(sid, "replacement"))
        return sid

    monkeypatch.setattr(codex, "_header_uuid", replace_after_header)
    rows, interrupted = read_checked(query, agent="codex", text=_NEEDLE)
    expected = query(agent="codex", text=_NEEDLE, scanned_sessions_out={})
    assert [row["session_id"] for row in expected] == ["test-codex-1"]
    assert rows == expected
    assert interrupted
    assert read_checked(query, agent="codex", text=_NEEDLE) == (expected, False)


def test_codex_growing_rollout_keeps_match(fake_codex_session, monkeypatch):
    from ai_r.parsers import codex
    from ai_r.parsers._history import read_checked

    original = fake_codex_session.read_text().replace("Done.", _NEEDLE + "x" * 8192)
    fake_codex_session.write_text(original)
    header = codex._header_uuid

    def append_after_header(path, stamp, source):
        sid = header(path, stamp, source)
        with path.open("a") as stream:
            stream.write("\n")
        return sid

    monkeypatch.setattr(codex, "_header_uuid", append_after_header)
    rows, interrupted = read_checked(query, agent="codex", text=_NEEDLE)
    assert rows == query(agent="codex", text=_NEEDLE, scanned_sessions_out={})
    assert len(rows) == 1 and interrupted


def test_codex_uuid_query_matches_direct_read_through_archive_changes(fake_codex_session):
    path = fake_codex_session
    original = path.read_text()
    record = {"type": "response_item", "payload": {
        "type": "message", "role": "user", "content": _NEEDLE,
    }}
    added = json.dumps(record) + "\n"

    def compare(expected):
        direct = query(agent="codex", text=_NEEDLE, limit=0, scanned_sessions_out={})
        assert [row["session_id"] for row in direct] == expected
        assert query(agent="codex", text=_NEEDLE, limit=0) == direct

    compare([])
    with path.open("a") as stream:
        stream.write(added)
    compare(["test-codex-1"])
    path.write_text(original + added[:-8])
    compare([])
    path.write_text(original + added + "{")
    compare(["test-codex-1"])
    replacement = path.with_suffix(".new")
    replacement.write_text(original.replace("test-codex-1", "replacement") + added)
    replacement.replace(path)
    compare(["replacement"])
    path.unlink()
    compare([])


def test_brain_probe_overlaps_reads_and_propagates_errors(fake_antigravity_brain_with_transcript, monkeypatch):
    from ai_r.parsers import _uuid_probe
    from ai_r.parsers._history import mark_interrupted, read_checked

    brain = fake_antigravity_brain_with_transcript
    (brain.parent / "other").mkdir()
    barrier = Barrier(2, timeout=3)

    def check(path, needle, transcripts):
        barrier.wait()
        if path == brain:
            mark_interrupted()
        return False

    monkeypatch.setattr(_uuid_probe, "possible_brain", check)
    assert read_checked(query, agent="antigravity", text=_NEEDLE) == ([], True)


def test_antigravity_uuid_skips_ranking_singletons(fake_antigravity_brain_with_transcript, monkeypatch):
    from ai_r.parsers import antigravity

    brain = fake_antigravity_brain_with_transcript
    transcript = brain / ".system_generated/logs/transcript_full.jsonl"
    transcript.write_text(transcript.read_text().replace("Set up the lab", _NEEDLE))
    for n in range(5):
        (brain.parent / f"unrelated-{n}").mkdir()
    expected = query(agent="antigravity", text=_NEEDLE, scanned_sessions_out={})
    assert len(expected) == 1
    ranked = []
    rank = antigravity._brain_rank

    def trace(path, root_idx):
        ranked.append(path)
        return rank(path, root_idx)

    monkeypatch.setattr(antigravity, "_brain_rank", trace)
    assert query(agent="antigravity", text=_NEEDLE) == expected
    assert not ranked


def test_antigravity_uuid_transcript_skips_parent_indexes(fake_antigravity_brain_with_transcript, monkeypatch):
    from ai_r.parsers import antigravity

    brain = fake_antigravity_brain_with_transcript
    transcript = brain / ".system_generated/logs/transcript_full.jsonl"
    transcript.write_text(transcript.read_text().replace("Set up the lab", _NEEDLE))
    expected = query(agent="antigravity", text=_NEEDLE, scanned_sessions_out={})
    assert expected

    def unexpected(root):
        pytest.fail("unscoped transcript search walked the parent directories")

    monkeypatch.setattr(antigravity, "_build_subagent_json_index", unexpected)
    monkeypatch.setattr(antigravity, "_build_workflow_task_index", unexpected)
    assert query(agent="antigravity", text=_NEEDLE) == expected


def test_unused_duplicate_plan_does_not_interrupt_search(fake_antigravity_brain_with_transcript):
    from ai_r.parsers._history import read_checked

    brain = fake_antigravity_brain_with_transcript
    transcript = brain / ".system_generated/logs/transcript_full.jsonl"
    transcript.write_text(transcript.read_text().replace("Set up the lab", _NEEDLE))
    copy = brain.parents[2] / "antigravity-backup" / "brain" / brain.name
    copy.mkdir(parents=True)
    (copy / "implementation_plan.md").write_bytes(b"\xff")
    expected = read_checked(query, agent="antigravity", text=_NEEDLE, scanned_sessions_out={})
    assert len(expected[0]) == 1 and not expected[1]
    assert read_checked(query, agent="antigravity", text=_NEEDLE) == expected


@pytest.mark.parametrize("directory", [False, True])
def test_antigravity_plan_eligibility_tracks_parent_title(tmp_sessions_dir, directory):
    root = tmp_sessions_dir / ".gemini/antigravity/brain"
    plan = root / "child/implementation_plan.md"
    parent = root / "parent/.system_generated/subagents/child.json"
    plan.parent.mkdir(parents=True)
    if directory:
        (plan.parent / ".system_generated/logs/transcript_full.jsonl").mkdir(parents=True)
    parent.parent.mkdir(parents=True)
    plan.write_text(" " * 405 + "\n# " + _NEEDLE)
    parent.write_text("{}")
    assert not query(agent="antigravity", text=_NEEDLE)
    parent.write_text('{"subagentDescriptor":{"role":"new title"}}')
    expected = query(agent="antigravity", text=_NEEDLE, scanned_sessions_out={})
    assert len(expected) == 1
    assert query(agent="antigravity", text=_NEEDLE) == expected


def test_antigravity_unused_sources_do_not_interrupt(fake_antigravity_brain_with_transcript, monkeypatch):
    from ai_r.parsers import _uuid_probe
    from ai_r.parsers._history import read_checked

    brain = fake_antigravity_brain_with_transcript
    plan = brain.parent / "other/implementation_plan.md"
    plan.parent.mkdir()
    plan.write_bytes(b"\xff")
    probe = _uuid_probe.possible_file

    def denied(path, needle):
        if path.name == "overview.txt":
            raise PermissionError(path)
        return probe(path, needle)

    monkeypatch.setattr(_uuid_probe, "possible_file", denied)
    expected = read_checked(query, agent="antigravity", text=_NEEDLE, scanned_sessions_out={})
    assert expected == ([], False)
    assert read_checked(query, agent="antigravity", text=_NEEDLE) == expected


def test_duplicate_brains_without_transcripts_follow_markdown_edits(tmp_sessions_dir):
    first = tmp_sessions_dir / ".gemini/antigravity-cli/brain/same/walkthrough.md"
    second = tmp_sessions_dir / ".gemini/antigravity/brain/same/implementation_plan.md"
    for path in (first, second):
        path.parent.mkdir(parents=True)
    first.write_text("# First")
    second.write_text("# " + _NEEDLE)
    assert not query(agent="antigravity", text=_NEEDLE)
    first.write_text("no heading")
    expected = query(agent="antigravity", text=_NEEDLE, scanned_sessions_out={})
    assert len(expected) == 1
    assert query(agent="antigravity", text=_NEEDLE) == expected


def test_companion_changes_canonical_duplicate_without_changing_transcripts(tmp_sessions_dir):
    import sqlite3
    from contextlib import closing

    from ai_r.parsers import antigravity

    sid = "duplicate"
    install = tmp_sessions_dir / ".gemini"
    for surface, text in (("antigravity-cli", "no match"), ("antigravity", _NEEDLE)):
        path = install / surface / "brain" / sid / ".system_generated/logs/transcript_full.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": text}) + "\n")

    def verify(present):
        assert [_NEEDLE in m.text for m in antigravity.read_messages(sid)] == [present]
        rows = query(agent="antigravity", text=_NEEDLE)
        expected = query(agent="antigravity", text=_NEEDLE, scanned_sessions_out={})
        assert [r["text"] for r in expected] == ([_NEEDLE] if present else [])
        assert rows == expected

    verify(False)
    for suffix in (".db", ".pb"):
        marker = install / "antigravity" / "conversations" / (sid + suffix)
        marker.parent.mkdir(exist_ok=True)
        if suffix == ".db":
            with closing(sqlite3.connect(marker)) as db:
                db.execute("CREATE TABLE unused (id INTEGER)")
        else:
            marker.touch()
        verify(True)
        marker.unlink()
        verify(False)


def test_uuid_search_overlaps_event_reads_and_preserves_interruption(
    fake_codex_session, fake_opencode_db, monkeypatch,
):
    import sqlite3
    from contextlib import closing
    from ai_r.parsers import codex, opencode
    from ai_r.parsers._history import mark_interrupted, read_checked

    needle = "6815af1f-6190-4cd3-8c09-7618581fd596"
    fake_codex_session.write_text(fake_codex_session.read_text().replace("Done.", needle))
    monkeypatch.setenv("OPENCODE_DB", str(fake_opencode_db))
    with closing(sqlite3.connect(fake_opencode_db)) as db, db:
        db.execute("UPDATE part SET data=? WHERE message_id='m-0'",
                   ('{"type":"text","text":"' + needle + '"}',))
    expected = query(text=needle, limit=0, scanned_sessions_out={})
    assert {r["agent"] for r in expected} == {"codex", "opencode"}
    monkeypatch.setattr(_common, "_msg_cache", OrderedDict())
    monkeypatch.setattr(_common, "_msg_cache_bytes", 0)
    barrier = Barrier(2, timeout=3)
    for parser in (codex, opencode):
        read = parser.read_resolved_messages

        def together(session, read=read):
            if session.uuid in ("test-codex-1", "test-oc-1"):
                barrier.wait()
            if session.agent.value == "CODEX":
                mark_interrupted()
            return read(session)

        monkeypatch.setattr(parser, "read_resolved_messages", together)
    assert read_checked(query, text=needle, limit=0) == (expected, True)


@pytest.mark.parametrize("direct", [False, True])
def test_uuid_search_reports_replaced_header_after_inventory(fake_codex_session, monkeypatch, direct):
    from ai_r.parsers import codex
    from ai_r.parsers._history import read_checked

    needle = "6815af1f-6190-4cd3-8c09-7618581fd596"
    original = fake_codex_session.read_text().replace("Done.", needle)
    fake_codex_session.write_text(original)
    other = fake_codex_session.with_name("rollout-kept.jsonl")
    other.write_text(original.replace("test-codex-1", "kept"))
    reader = codex.read_resolved_messages

    def replace_header(session):
        if session.uuid == "test-codex-1":
            fake_codex_session.write_text(original.replace("test-codex-1", "new-id"))
        return reader(session)

    monkeypatch.setattr(codex, "read_resolved_messages", replace_header)
    rows, interrupted = read_checked(query, text=needle, limit=0, scanned_sessions_out={} if direct else None)
    assert interrupted
    # The indexed search rechecks the changed source before emitting events.
    expected = ["kept"] if direct else ["new-id", "kept"]
    assert [row["session_id"] for row in rows] == expected
    rows, interrupted = read_checked(query, text=needle, limit=0)
    assert not interrupted and {row["session_id"] for row in rows} == {"kept", "new-id"}
