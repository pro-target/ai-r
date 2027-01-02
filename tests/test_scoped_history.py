"""Explicit agent scope must cover child discovery and zero-hit diagnostics."""
import os
from uuid import UUID

from ai_r import mcp_server
from ai_r.events import get_bodies
from ai_r.parsers import claude, codex, zcode


def test_bulk_calls_use_inventory_paths(fake_codex_session_with_tools, fake_codex_subagent, monkeypatch):
    path = fake_codex_session_with_tools
    older = path.with_name("rollout-older.jsonl")
    older.write_text(path.read_text().replace("pytest", "obsolete"))
    os.utime(older, (100, 100))
    filters = dict(agent="codex", tool_name="shell", limit=0)
    expected = mcp_server.find_tool_calls(session="codex-tools-1", **filters)
    assert expected["count"] == 1

    def forbidden(*args, **kwargs):
        raise AssertionError("bulk search looked up an inventoried session again")

    monkeypatch.setattr(codex, "_find_session_file", forbidden)
    assert mcp_server.find_tool_calls(**filters) == expected
    with path.open("a") as stream:
        stream.write(path.read_text().splitlines(keepends=True)[2].replace("pytest", "ls"))
    assert mcp_server.find_tool_calls(**filters)["count"] == 2


def test_codex_rollup_stays_in_scope(fake_codex_session, fake_codex_subagent, monkeypatch):
    def forbidden():
        raise AssertionError("unrelated Claude inventory")
    monkeypatch.setattr(claude, "list_sessions", forbidden)
    result = mcp_server.read_session("test-codex-1", agent="codex", include_subagents=True)
    assert [c["uuid"] for c in result["subagent_rollup"]["children"]] == ["test-codex-sub-1"]


def test_empty_calls_reuse_inventory(fake_codex_session, fake_codex_subagent, monkeypatch):
    calls = []
    original = codex.list_sessions

    def counted():
        calls.append(1)
        return original()

    monkeypatch.setattr(codex, "list_sessions", counted)
    for tool in ("missing-one", "missing-two"):
        result = mcp_server.find_tool_calls(
            session="test-codex-1", agent="codex", tool_name_pattern=tool
        )
        assert result["count"] == 0
        assert result["diagnostics"]["scanned"][0]["sessions"] == 2
    assert len(calls) <= 1

    # A newly added session must invalidate the reused inventory.
    extra = fake_codex_session.with_name(fake_codex_session.name.replace("test-codex-1", "test-codex-3"))
    extra.write_text(fake_codex_session.read_text().replace("test-codex-1", "test-codex-3"))
    result = mcp_server.find_tool_calls(
        session="test-codex-1", agent="codex", tool_name_pattern="missing-three"
    )
    assert result["diagnostics"]["scanned"][0]["sessions"] == 3


def test_query_one_session_does_not_inventory(fake_codex_session, monkeypatch):
    def forbidden():
        raise AssertionError("exact session queries should not list all sessions")
    monkeypatch.setattr(codex, "list_sessions", forbidden)
    result = mcp_server.query(type="user_turn", session="test-codex-1", limit=0)
    assert result["count"] == 1
    assert result["events"][0]["session_id"] == "test-codex-1"


def test_codex_refresh_only_changed_rollouts(fake_codex_session, fake_codex_subagent, monkeypatch):
    import json

    original = codex.iter_jsonl_records
    reads = []

    def counted(path, **kwargs):
        reads.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(codex, "iter_jsonl_records", counted)
    before = {s.uuid: s for s in codex.list_sessions()}
    before["test-codex-sub-1"].extra["leak"] = True
    reads.clear()
    with fake_codex_session.open("a") as stream:
        stream.write(json.dumps({"type": "response_item", "payload": {
            "role": "user", "type": "message",
            "content": [{"type": "input_text", "text": "new turn"}],
        }}) + "\n")
    after = {s.uuid: s for s in codex.list_sessions()}
    assert after["test-codex-1"].message_count == before["test-codex-1"].message_count + 1
    assert "leak" not in after["test-codex-sub-1"].extra
    assert reads == [fake_codex_session]


def test_codex_header_lookup_revalidates_files(fake_codex_session, fake_codex_subagent, monkeypatch):
    original = codex.iter_jsonl_records
    reads = []

    def counted(path, **kwargs):
        reads.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(codex, "iter_jsonl_records", counted)
    assert not codex.session_exists("new-codex-id")
    reads.clear()
    assert not codex.session_exists("new-codex-id")
    assert reads == []
    fake_codex_session.write_text(fake_codex_session.read_text().replace("test-codex-1", "new-codex-id"))
    assert codex.session_exists("new-codex-id")
    assert not codex.session_exists("test-codex-1")


def test_zcode_batch_and_tool_search_resolve_session_once(fake_zcode_db, monkeypatch):
    lookups = []
    original = zcode._read_session_by_uuid

    def counted(uid, *args, **kwargs):
        lookups.append(uid)
        return original(uid, *args, **kwargs)

    monkeypatch.setattr(zcode, "_read_session_by_uuid", counted)
    uid = "sess_test-zc-1"
    ids = [f"{uid}:0", f"{uid}:1", f"{uid}:0"]
    rows = get_bodies(ids, agent="zcode")
    assert [row["id"] for row in rows] == ids
    assert rows[0]["text"] == "Add zcode support"
    assert lookups == [uid]
    lookups.clear()
    result = mcp_server.find_tool_calls(agent="zcode", session=uid, limit=0)
    assert "records" in result
    assert lookups == [uid]


def test_large_codex_archive_refreshes_only_changed_files(fake_codex_session, monkeypatch):
    # A sequential pass over one more file than the old LRU capacity used
    # to evict every entry just before the next pass needed it.
    directory = fake_codex_session.parent
    template = fake_codex_session.read_text().splitlines()[0] + "\n"
    for i in range(4096):
        (directory / f"rollout-{i}.jsonl").write_text(
            template.replace("test-codex-1", str(UUID(int=i)))
        )

    reads = []
    original = codex.iter_jsonl_records

    def counted(path, **kwargs):
        reads.append((path, "diagnostics" in kwargs))
        return original(path, **kwargs)

    monkeypatch.setattr(codex, "iter_jsonl_records", counted)

    def empty_query():
        result = mcp_server.query(
            agent="codex", session="test-codex-1", type="tool_call", tool_kind="edit"
        )
        assert result["count"] == 0
        return result["diagnostics"]["corpus"]["sessions"]

    assert empty_query() == 4097
    assert not codex.session_exists("missing-codex-id")
    reads.clear()
    assert not codex.session_exists("missing-codex-id")
    assert not reads

    changed = directory / "rollout-100.jsonl"
    changed.write_text(template.replace("test-codex-1", "changed-id"))
    assert empty_query() == 4097
    # The direct ID lookup can probe the updated header before the
    # diagnostic inventory requests its single full summary.
    assert {path for path, _ in reads} == {changed}
    assert [path for path, full in reads if full] == [changed]
    assert codex.session_exists("changed-id")
    assert not codex.session_exists(str(UUID(int=100)))
    changed.unlink()
    reads.clear()
    assert empty_query() == 4096
    assert not codex.session_exists("changed-id")
    assert not reads


def test_linked_claude_inventory_refreshes_only_changed_files(fake_claude_session, monkeypatch):
    path = fake_claude_session
    root = path.parent.parent
    target = root.parent / "other-project"
    target.mkdir()
    (root / "linked").symlink_to(target)
    other = target / "second.jsonl"
    other.write_bytes(path.read_bytes())
    original = claude.iter_jsonl_records
    reads = []

    def counted(source, **kwargs):
        reads.append(source)
        return original(source, **kwargs)

    monkeypatch.setattr(claude, "iter_jsonl_records", counted)
    before = {s.uuid: s for s in claude.list_sessions()}
    reads.clear()
    other.write_bytes(other.read_bytes() * 2)
    after = {s.uuid: s for s in claude.list_sessions()}
    assert after["second"].message_count == 2 * before["second"].message_count
    assert reads == [root / "linked" / other.name]


def test_brain_inventory_reuses_transcript_but_refreshes_metadata(
    fake_antigravity_brain_with_transcript, monkeypatch,
):
    from ai_r.parsers import antigravity as ag

    brain = fake_antigravity_brain_with_transcript
    source = brain / ".system_generated/logs/transcript_full.jsonl"
    original = ag.iter_jsonl_records
    reads = []

    def counted(path, **kwargs):
        reads.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(ag, "iter_jsonl_records", counted)
    before, = ag.list_sessions()
    before.extra["record_counts"].clear()
    reads.clear()
    monkeypatch.setattr(ag, "_load_brain_meta", lambda *a, **kw: ag._BrainMeta(parent_uuid="new-parent"))
    after, = ag.list_sessions()
    assert after.parent_uuid == "new-parent"
    assert after.extra["record_counts"]["messages"] == 2
    assert reads == []
    source.write_bytes(source.read_bytes() * 2)
    refreshed, = ag.list_sessions()
    assert refreshed.message_count == 4
    assert reads == [source]


def test_codex_replacement_between_header_and_summary(fake_codex_session, monkeypatch):
    import pytest

    path = fake_codex_session
    old = path.read_text()
    inventory = codex._inventory_summary

    def replace_after_probe(source, stamp):
        path.write_text(old.replace("test-codex-1", "replacement"))
        return inventory(source, stamp)

    with monkeypatch.context() as patch:
        patch.setattr(codex, "_inventory_summary", replace_after_probe)
        with pytest.raises(FileNotFoundError):
            codex.read_session("test-codex-1")
    assert codex.read_session("replacement").uuid == "replacement"


def test_link_retarget_during_summary_cannot_poison_cache(fake_claude_session, monkeypatch):
    path = fake_claude_session
    root = path.parent.parent
    target = root.parent / "first"
    other = root.parent / "second"
    target.mkdir()
    other.mkdir()
    (target / "one.jsonl").write_bytes(path.read_bytes())
    (other / "one.jsonl").write_bytes(path.read_bytes() * 2)
    link = root / "linked"
    link.symlink_to(target)
    original = claude.iter_jsonl_records

    def redirected(source, **kwargs):
        if source.parent != link:
            yield from original(source, **kwargs)
            return
        link.unlink()
        link.symlink_to(other)
        try:
            yield from original(source, **kwargs)
        finally:
            link.unlink()
            link.symlink_to(target)

    with monkeypatch.context() as patch:
        patch.setattr(claude, "iter_jsonl_records", redirected)
        claude.list_sessions()
    assert claude.read_session("one").message_count == 2


def test_discarded_metadata_cannot_be_reinserted(tmp_path):
    from ai_r.parsers._history import MetadataCache, file_stamp

    path = tmp_path / "old"
    path.touch()
    stamp = file_stamp(path)

    def racing_load(source, version):
        source.unlink()
        cache.retain(set())
        return "old summary"

    cache = MetadataCache(racing_load)
    cache(path, stamp)
    assert cache.cached(path, stamp) is None


def test_concurrent_metadata_reads_share_one_parse(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from ai_r.parsers._history import MetadataCache, file_stamp

    path = tmp_path / "shared"
    path.touch()
    stamp = file_stamp(path)
    entered, resume = Event(), Event()
    reads = []

    def load(source, version):
        reads.append(source)
        entered.set()
        assert resume.wait(timeout=5)
        return "summary"

    cache = MetadataCache(load)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(cache, path, stamp)
        assert entered.wait(timeout=5)
        second = pool.submit(cache, path, stamp)
        resume.set()
        assert first.result() == second.result() == "summary"
    assert reads == [path]


def test_out_of_scope_late_read_does_not_repopulate_cache(tmp_path):
    from ai_r.parsers._history import MetadataCache, file_stamp

    path = tmp_path / "old"
    path.touch()
    stamp = file_stamp(path)
    cache = MetadataCache(lambda source, version: "summary")
    cache.retain({path})
    cache.retain({tmp_path / "new"})
    assert cache(path, stamp) == "summary"
    assert cache.cached(path, stamp) is None


def test_missing_resolved_file_never_falls_back_to_a_duplicate(fake_claude_session, monkeypatch):
    from ai_r.parsers._common import cached_read_messages

    session = claude.read_session(fake_claude_session.stem)
    fake_claude_session.unlink()

    def unexpected(*args):
        raise AssertionError("must not resolve a different file by ID")

    monkeypatch.setattr(claude, "read_messages", unexpected)
    assert cached_read_messages("claude", claude, session.uuid, resolved=session) == []


def test_retargeted_message_source_does_not_poison_cache(fake_claude_session, monkeypatch):
    from ai_r.parsers._common import cached_read_messages

    path = fake_claude_session
    original = path.rename(path.with_suffix(".first"))
    other = path.with_suffix(".other")
    other.write_text(original.read_text().replace("Hello, world", "wrong source"))
    path.symlink_to(original)
    session = claude.read_session(path.stem)
    read = claude.read_resolved_messages

    def redirected(selected):
        path.unlink()
        path.symlink_to(other)
        try:
            return read(selected)
        finally:
            path.unlink()
            path.symlink_to(original)

    with monkeypatch.context() as patch:
        patch.setattr(claude, "read_resolved_messages", redirected)
        cached_read_messages("claude", claude, session.uuid, resolved=session)
    rows = cached_read_messages("claude", claude, session.uuid, resolved=session)
    assert rows[0].text == "Hello, world"


def test_temporary_primary_loss_does_not_pin_fallback(fake_antigravity_brain_with_transcript, monkeypatch):
    from ai_r.parsers import antigravity as ag

    brain = fake_antigravity_brain_with_transcript
    path = brain / ag._TRANSCRIPT_CANDIDATES[0]
    actual = path.rename(path.with_suffix(".original"))
    path.symlink_to(actual)
    (brain / ag._TRANSCRIPT_CANDIDATES[1]).write_bytes(actual.read_bytes() * 2)
    select = ag._select_primary_transcript

    def hidden(*args):
        path.unlink()
        try:
            return select(*args)
        finally:
            path.symlink_to(actual)

    with monkeypatch.context() as patch:
        patch.setattr(ag, "_select_primary_transcript", hidden)
        ag.list_sessions()
    assert ag.list_sessions()[0].message_count == 2


def test_inventory_lookup_cannot_cache_a_duplicate_under_the_wrong_path(fake_claude_session):
    from ai_r.parsers._common import cached_read_messages

    path = fake_claude_session
    copy = path.parent.with_name("proj-b") / path.name
    copy.parent.mkdir()
    copy.write_text(path.read_text().replace("Hello, world", "different").replace("2026-", "2027-"))
    selected = claude.read_session(path.stem)
    assert selected.path == str(path)
    newest = claude.list_sessions()[0]
    assert newest.path == str(copy)
    first = cached_read_messages("claude", claude, path.stem)
    assert first == claude.read_resolved_messages(selected)
    assert cached_read_messages("claude", claude, path.stem, resolved=newest) == (
        claude.read_resolved_messages(newest)
    )


def test_missing_selected_file_with_uuid_only_reader_fails_closed(fake_claude_session):
    from types import SimpleNamespace

    import pytest

    from ai_r.parsers._common import cached_read_messages

    session = claude.read_session(fake_claude_session.stem)
    fake_claude_session.unlink()
    parser = SimpleNamespace(read_messages=lambda uid: ["unexpected duplicate"])
    with pytest.raises(OSError):
        cached_read_messages("claude", parser, session.uuid, resolved=session)
