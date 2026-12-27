"""Inventory reuse and edit attribution through the public statistics preset."""
import os
from collections import Counter

from ai_r.parsers import claude
from ai_r.session_stats import session_stats
from tests._parity_helpers import session_rows
from tests.claude_read_fixtures import write_claude_edit_session


def write_edit(home, sid, file="/src/example.py", proj="project"):
    write_claude_edit_session(home, sid, turns=[("edit file", "Edit", file)], proj=proj)
    return home / ".claude" / "projects" / proj / f"{sid}.jsonl"


def test_regroup_same_archive_reads_each_session_once(tmp_sessions_dir, monkeypatch):
    counts = Counter()
    for name in ("list_sessions", "read_resolved_messages", "read_session"):
        original = getattr(claude, name)

        def count(*args, _name=name, _original=original, **kwargs):
            counts[_name] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(claude, name, count)
    for i in range(12):  # More sessions than the default parsed-message LRU holds.
        write_edit(tmp_sessions_dir, f"rollup-{i}")
    for group in ("agent", "dir", "date", "kind"):
        for top in (0, 8):
            result = session_stats(agent="claude", group_by=group, top=top)
            assert result["totals"]["sessions"] == result["totals"]["edits"] == 12
    assert (counts["list_sessions"], counts["read_resolved_messages"], counts["read_session"]) == (1, 12, 0)


def test_stats_observes_edits_new_file_replacement_and_deletion(tmp_sessions_dir, monkeypatch):
    path = write_edit(tmp_sessions_dir, "first")

    def totals(**filters):
        result = session_stats(agent="claude", group_by="kind", **filters)
        # Compare the complete result with an uncached read of the same bytes.
        with monkeypatch.context() as cold:
            cold.setattr("ai_r.parsers._common._sessions_scan_signature", lambda roots: None)
            assert result == session_stats(agent="claude", group_by="kind", **filters)
        return result["totals"]["sessions"], result["totals"]["edits"]

    assert totals() == (1, 1)
    assert totals(edit_path="/elsewhere") == (1, 0)
    assert totals(since="2030-01-01") == (0, 0)
    assert totals(until="2020-01-01") == (0, 0)
    assert totals() == (1, 1)
    second = write_edit(tmp_sessions_dir, "second")
    assert totals() == (2, 2)
    data = path.read_bytes()
    path.write_bytes(data + data + b"{malformed\n")
    assert totals() == (2, 3)
    old = path.stat()
    replacement = path.with_suffix(".new")
    replacement.write_bytes(path.read_bytes().replace(b'"Edit"', b'"Read"'))
    os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns))
    replacement.replace(path)
    assert totals() == (2, 1)
    second.unlink()
    assert totals() == (1, 0)


def test_temporary_read_error_is_retried_without_source_change(tmp_sessions_dir, monkeypatch):
    write_edit(tmp_sessions_dir, "retry")
    read = claude.read_resolved_messages
    failures = [True]

    def transient(session):
        if failures:
            failures.pop()
            raise OSError("temporary read failure")
        return read(session)

    monkeypatch.setattr(claude, "read_resolved_messages", transient)
    assert session_stats(agent="claude")["totals"]["edits"] == 0
    assert session_stats(agent="claude")["totals"]["edits"] == 1


def test_stats_sees_new_sessions_under_linked_project(tmp_sessions_dir, tmp_path):
    target = tmp_path / "external"
    target.mkdir()
    link = tmp_sessions_dir / ".claude" / "projects" / "linked"
    link.symlink_to(target, target_is_directory=True)
    write_edit(tmp_sessions_dir, "linked-first", proj="linked")
    assert session_stats(agent="claude")["totals"]["edits"] == 1
    write_edit(tmp_sessions_dir, "linked-second", proj="linked")
    result = session_stats(agent="claude", group_by="dir")
    assert result["totals"]["edits"] == result["totals"]["sessions"] == 2


def test_rollup_attributes_same_uuid_to_its_source(tmp_sessions_dir, fake_codex_session):
    write_edit(tmp_sessions_dir, "test-codex-1")
    result = session_stats(group_by="agent")
    assert result["totals"]["sessions"] == 2
    assert result["totals"]["edits"] == 1
    assert {g["group"]: g["edits"] for g in result["groups"]} == {"claude": 1, "codex": 0}
    rows = session_rows()
    assert len({r["session_uuid"] for r in rows}) == 2
    assert {r["agent"]: r["edits"] for r in rows} == {"claude": 1, "codex": 0}


def test_copied_session_does_not_duplicate_its_edits(tmp_sessions_dir):
    source = write_edit(tmp_sessions_dir, "copied", proj="a")
    duplicate = write_edit(tmp_sessions_dir, "copied", proj="b")
    duplicate.write_bytes(duplicate.read_bytes() * 3)
    assert claude.read_session("copied").path == str(source)
    result = session_stats(agent="claude", group_by="dir")
    assert result["totals"]["sessions"] == result["totals"]["edits"] == 1
    assert result["groups"][0]["messages"] == 2
    rows = session_rows("claude")
    assert [(r["edits"], r["messages"]) for r in rows] == [(1, 2)]


def test_stats_rechecks_inventory_when_journal_changes_during_scan(tmp_sessions_dir, monkeypatch):
    path = write_edit(tmp_sessions_dir, "changing")
    read = claude.read_resolved_messages
    modify = [True]

    def change_after_read(session):
        messages = read(session)
        if modify:
            modify.pop()
            path.write_bytes(path.read_bytes() * 2)
        return messages

    monkeypatch.setattr(claude, "read_resolved_messages", change_after_read)
    for group in ("agent", "dir"):
        result = session_stats(agent="claude", group_by=group)
        assert result["totals"]["edits"] == 2
        assert result["groups"][0]["messages"] == 4


def test_interleaved_readers_observe_replaced_journal(tmp_sessions_dir, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, current_thread, main_thread

    path = write_edit(tmp_sessions_dir, "interleaved")
    read = claude.read_resolved_messages
    reached, resume = Event(), Event()

    def pause_background_reader(session):
        messages = read(session)
        if current_thread() is not main_thread() and not reached.is_set():
            reached.set()
            assert resume.wait(5)
        return messages

    monkeypatch.setattr(claude, "read_resolved_messages", pause_background_reader)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(session_stats, agent="claude")
        try:
            assert reached.wait(5)
            replacement = path.with_suffix(".new")
            replacement.write_bytes(path.read_bytes() * 2)
            replacement.replace(path)
            second = session_stats(agent="claude")
        finally:
            resume.set()
        assert second["totals"]["edits"] == 2
        assert first.result() == second


def test_partial_transcript_keeps_its_diagnostics_on_regroup(tmp_sessions_dir, caplog):
    path = write_edit(tmp_sessions_dir, "malformed")
    with path.open("ab") as out:
        out.write(b"{incomplete\n")
    for group in ("agent", "dir"):
        caplog.clear()
        assert session_stats(agent="claude", group_by=group)["totals"]["edits"] == 1
        assert "JSONL read incomplete" in caplog.text


def test_legacy_project_bucket_follows_directory_existence(tmp_sessions_dir, tmp_path):
    project = tmp_path / "new-project"
    slug = str(project).replace("/", "-").replace(".", "-")
    write_edit(tmp_sessions_dir, "legacy-project", proj=slug)

    def group():
        return session_stats(agent="claude", group_by="dir")["groups"][0]["group"]

    assert group() == slug
    project.mkdir()
    assert group() == str(project)
    project.rmdir()
    assert group() == slug


def test_recovered_inventory_supplies_counts_and_sessions_together(tmp_sessions_dir, monkeypatch):
    from ai_r.parsers._history import mark_interrupted

    write_edit(tmp_sessions_dir, "new-after-interruption")
    read = claude.list_sessions
    transient = [True]

    def interrupted_once():
        if transient:
            transient.pop()
            mark_interrupted()
            return []
        return read()

    monkeypatch.setattr(claude, "list_sessions", interrupted_once)
    for group in ("agent", "dir"):
        totals = session_stats(agent="claude", group_by=group)["totals"]
        assert (totals["sessions"], totals["edits"]) == (1, 1)


def test_stats_inclusive_instant_with_equivalent_offsets(tmp_sessions_dir):
    write_edit(tmp_sessions_dir, "boundary")
    # Last turn and its edit both occurred at 10:00:05 UTC.
    for bound in ("2026-06-14T10:00:05Z", "2026-06-14T12:00:05+02:00",
                  "2026-06-14T04:00:05-06:00", "2026-06-14T10:00:05"):
        totals = session_stats(agent="claude", since=bound, until=bound)["totals"]
        assert (totals["sessions"], totals["edits"]) == (1, 1), bound
    for filters in ({"since": "2026-06-14T12:00:05.000001+02:00"},
                    {"until": "2026-06-14T12:00:04.999999+02:00"}):
        assert session_stats(agent="claude", **filters)["totals"]["sessions"] == 0
    # Date-only upper bound includes sessions active later that day.
    totals = session_stats(agent="claude", until="2026-06-14")["totals"]
    assert (totals["sessions"], totals["edits"]) == (1, 1)
    midnight = session_stats(agent="claude", until="2026-06-14T00:00:00Z")["totals"]
    assert (midnight["sessions"], midnight["edits"]) == (0, 0)
    assert session_stats(agent="claude", since="2026-06-15")["totals"]["sessions"] == 0


def test_explicit_offline_cwd_regroups_without_inventory_rescan(tmp_sessions_dir, monkeypatch):
    import json

    path = write_edit(tmp_sessions_dir, "offline", proj="-offline-repo")
    records = [json.loads(line) for line in path.read_text().splitlines()]
    records[0]["cwd"] = "/offline/repo"
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    calls = 0
    original = claude.list_sessions

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(claude, "list_sessions", counted)
    counts = []
    for group in ("agent", "dir", "kind", "dir"):
        result = session_stats(agent="claude", group_by=group)
        if group == "dir":
            assert result["groups"][0]["group"] == "/offline/repo"
        counts.append(calls)
    assert counts == [1, 1, 1, 1]
