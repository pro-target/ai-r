"""Public UUID queries reuse verified sources and still see new history."""
from __future__ import annotations

import json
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
