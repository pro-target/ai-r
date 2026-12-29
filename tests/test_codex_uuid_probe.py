"""The UUID probe reads a bounded header and keeps scanning the same stream."""
import json
import os

import pytest

from ai_r.events import query
from ai_r.parsers import codex
from ai_r.parsers import _codex_files, _uuid_probe


@pytest.mark.parametrize("during_retry", [False, True])
def test_live_search_sees_new_rollout_after_discovery(fake_codex_session, monkeypatch, during_retry):
    from ai_r.parsers._history import read_checked

    needle = "11111111-1111-4111-8111-111111111111"
    path = fake_codex_session
    original = path.read_text().replace("Done.", "x" * 8192 + needle)
    path.write_text(original)
    arrived = path.with_name("rollout-new.jsonl")
    check = _codex_files.changed
    passes = 0

    def add_rollout(stamps):
        nonlocal passes
        passes += 1
        if during_retry and passes == 1:
            path.write_text(original + "\n")
        elif passes == (2 if during_retry else 1):
            arrived.write_text(original.replace("test-codex-1", "new"))
        return check(stamps)

    with monkeypatch.context() as patch:
        patch.setattr(_codex_files, "changed", add_rollout)
        result = read_checked(query, agent="codex", text=needle)
    expected = query(agent="codex", text=needle, scanned_sessions_out={})
    assert len(expected) == 2
    assert result == (expected, True)
    assert read_checked(query, agent="codex", text=needle) == (expected, False)


@pytest.mark.parametrize("shadow", [False, True])
@pytest.mark.parametrize("damaged", [False, True])
def test_live_search_checks_generation_after_projection(fake_codex_session, monkeypatch, shadow, damaged):
    from ai_r.parsers._history import read_checked

    needle = "11111111-1111-4111-8111-111111111111"
    path = fake_codex_session
    original = path.read_text().replace("Done.", needle)
    path.write_text(original)
    if damaged:
        path.with_name("rollout-broken.jsonl").touch()
    arrived = path.with_name("rollout-new.jsonl")
    read = codex.read_resolved_messages

    def add_rollout(session):
        if not arrived.exists():
            arrived.write_text(original.replace(needle, "absent") if shadow else
                               original.replace("test-codex-1", "new"))
        return read(session)

    with monkeypatch.context() as patch:
        patch.setattr(codex, "read_resolved_messages", add_rollout)
        result = read_checked(query, agent="codex", text=needle)
    expected = query(agent="codex", text=needle, scanned_sessions_out={})
    assert len(expected) == (0 if shadow else 2)
    assert result == (expected, True)
    assert read_checked(query, agent="codex", text=needle) == (expected, damaged)


@pytest.mark.parametrize("initial", [False, True])
def test_live_search_rechecks_short_rollout_after_read(fake_codex_session, monkeypatch, initial):
    from ai_r.parsers._history import read_checked

    needle = "11111111-1111-4111-8111-111111111111"
    path = fake_codex_session
    before = path.read_text()
    after = before.replace("Done.", needle)
    path.write_text(after if initial else before)
    read = codex.read_resolved_messages

    def replace_once(session):
        messages = read(session)
        path.write_text(before if initial else after)
        monkeypatch.setattr(codex, "read_resolved_messages", read)
        return messages

    monkeypatch.setattr(codex, "read_resolved_messages", replace_once)
    result = read_checked(query, agent="codex", text=needle)
    expected = query(agent="codex", text=needle, scanned_sessions_out={})
    assert len(expected) == int(not initial)
    assert result == (expected, True)


def test_retry_preserves_scope_of_reused_negative_probe(fake_codex_session, monkeypatch):
    from ai_r.parsers._history import read_checked

    first = "11111111-1111-4111-8111-111111111111"
    second = "22222222-2222-4222-8222-222222222222"
    original = fake_codex_session.read_text()
    large = fake_codex_session.with_name("rollout-large.jsonl")
    large.write_text(original.replace("test-codex-1", "large").replace("Done.", "x" * 8192 + second))
    new = fake_codex_session.with_name("rollout-new.jsonl")
    read = codex.read_resolved_messages

    def add_rollout(session):
        if not new.exists():
            new.write_text(original.replace("test-codex-1", "new"))
        return read(session)

    with monkeypatch.context() as patch:
        patch.setattr(codex, "read_resolved_messages", add_rollout)
        assert read_checked(query, agent="codex", text=first) == ([], True)
    assert [r["session_id"] for r in query(agent="codex", text=second)] == ["large"]


@pytest.mark.parametrize("interface", ["mcp", "cli"])
@pytest.mark.parametrize("matches", [True, False])
def test_public_query_reports_changed_rollout(fake_codex_session, monkeypatch, capsys, interface, matches):
    from ai_r import cli, mcp_server

    needle = "2e85104e-d387-44b8-ad06-5a431baa79c1"
    text = fake_codex_session.read_text().replace("Done.", "x" * 8192 + (needle if matches else ""))
    fake_codex_session.write_text(text)
    check = _codex_files.changed

    def append_once(stamps):
        monkeypatch.setattr(_codex_files, "changed", check)
        with fake_codex_session.open("a") as stream:
            stream.write("\n")
        return check(stamps)

    def search():
        if interface == "mcp":
            return mcp_server.query(agent="codex", text=needle, limit=0)
        assert cli.main(["query", "--agent", "codex", "--text", needle, "--limit", "0", "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    monkeypatch.setattr(_codex_files, "changed", append_once)
    changed = search()
    stable = search()
    assert changed["interrupted"] is True
    assert "interrupted" not in stable
    assert changed["events"] == stable["events"]
    assert changed["count"] == stable["count"] == int(matches)


def test_large_candidate_reads_summary_and_messages_once(fake_codex_session, monkeypatch):
    from ai_r.parsers import _common
    from ai_r.parsers._history import read_checked

    needle = "11111111-1111-4111-8111-111111111111"
    records = [json.loads(line) for line in fake_codex_session.read_text().splitlines()]
    records[-1].pop("timestamp")
    records[-1]["payload"]["content"][0]["text"] = "x" * 8192 + needle
    records.append({"type": "event_msg", "timestamp": "2026-06-14T12:10:00+02:00",
                    "payload": {"type": "token_count"}})
    fake_codex_session.write_text("\n".join(map(json.dumps, records)))
    expected = read_checked(query, agent="codex", text=needle, scanned_sessions_out={})
    assert expected[0] and not expected[1]
    _common._msg_cache.clear()
    codex._cacheable_summary.cache_clear()
    calls = []
    history = codex._session_records

    def trace(path, *args, **kwargs):
        calls.append(path)
        yield from history(path, *args, **kwargs)

    monkeypatch.setattr(codex, "_session_records", trace)
    assert read_checked(query, agent="codex", text=needle) == expected
    assert read_checked(query, agent="codex", text=needle) == expected
    assert calls == [fake_codex_session]


def test_large_candidate_replaced_during_projection_does_not_poison_index(fake_codex_session, monkeypatch):
    from ai_r.parsers._history import read_checked

    needle = "11111111-1111-4111-8111-111111111111"
    original = fake_codex_session.read_text().replace("Done.", "x" * 8192 + needle)
    fake_codex_session.write_text(original)
    reader = codex._extract_messages_from_rollout

    def replace(path, *args, **kwargs):
        result = reader(path, *args, **kwargs)
        path.write_text(original.replace(needle, "removed"))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(codex, "_extract_messages_from_rollout", replace)
        assert read_checked(query, agent="codex", text=needle) == ([], True)
    assert read_checked(query, agent="codex", text=needle) == ([], False)


def test_projection_failure_does_not_hide_other_sessions(fake_codex_session):
    from ai_r.parsers._history import read_checked

    needle = "11111111-1111-4111-8111-111111111111"
    original = fake_codex_session.read_text().replace("Done.", "x" * 8192 + needle)
    good = fake_codex_session.with_name("rollout-good.jsonl")
    good.write_text(original.replace("test-codex-1", "good"))
    raw = {"type": "response_item", "payload": {"type": "function_call", "name": "read_file",
           "arguments": r'{"file_path":"\ud800"}', "call_id": "tool1"}}
    fake_codex_session.write_text(original + json.dumps(raw) + "\n")
    expected = read_checked(query, agent="codex", text=needle, scanned_sessions_out={})
    assert expected[1] and [r["session_id"] for r in expected[0]] == ["good"]
    assert read_checked(query, agent="codex", text=needle) == expected


def test_projection_error_does_not_promote_older_copy(fake_codex_session, monkeypatch):
    from ai_r.events import model
    from ai_r.parsers._history import read_checked

    needle = "11111111-1111-4111-8111-111111111111"
    original = fake_codex_session.read_text().replace("Done.", "x" * 8192 + needle)
    older = fake_codex_session.with_name("rollout-older.jsonl")
    older.write_text(original)
    fake_codex_session.write_text(original)
    os.utime(older, (100, 100))

    def fail(*args, **kwargs):
        if kwargs["session_path"] == str(fake_codex_session):
            raise OSError("projection failed")
        return convert(*args, **kwargs)

    convert = model._messages_to_events
    monkeypatch.setattr(model, "_messages_to_events", fail)
    assert read_checked(query, agent="codex", text=needle) == ([], True)


@pytest.mark.parametrize("new_id", ["test-codex-1", "new-id"])
def test_replacement_during_event_projection_refreshes_summary(fake_codex_session, monkeypatch, new_id):
    from ai_r.events import model
    from ai_r.parsers._history import read_checked

    needle = "11111111-1111-4111-8111-111111111111"
    old = fake_codex_session.read_text().replace("Done.", "x" * 8192 + needle)
    old = old.replace('"timestamp": "2026-06-14T10:00:04Z", ', "")
    new = old.replace("test-codex-1", new_id).replace("2026-06-14", "2026-06-15").replace("x" * 8192, "new")
    fake_codex_session.write_text(old)
    convert = model._messages_to_events

    def replace(*args, **kwargs):
        fake_codex_session.write_text(new)
        return convert(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(model, "_messages_to_events", replace)
        actual = read_checked(query, agent="codex", text=needle)
    expected = query(agent="codex", text=needle, scanned_sessions_out={})
    assert actual == (expected, True)


@pytest.mark.parametrize("first_match", [True, False])
def test_late_replacement_refreshes_date_before_caching(fake_codex_session, monkeypatch, first_match):
    from ai_r.events import model
    from ai_r.parsers import _codex_files
    from ai_r.parsers._history import read_checked

    needle = "11111111-1111-4111-8111-111111111111"
    first = fake_codex_session
    second = first.with_name("rollout-second.jsonl")
    old = first.read_text().replace("Done.", "x" * 8192 + needle)
    old = old.replace('"timestamp": "2026-06-14T10:00:04Z", ', "")
    second.write_text(old.replace("test-codex-1", "second"))
    os.utime(second, (100, 100))
    first.write_text(old if first_match else old.replace(needle, "absent"))
    new = old.replace("2026-06-14", "2026-06-15").replace("x" * 8192, "new" * 2048)
    convert = model._messages_to_events

    def replace(*args, **kwargs):
        if kwargs["session_id"] == "second":
            first.write_text(new)
        return convert(*args, **kwargs)

    opened = []
    reader = _codex_files._reader

    def count(path, compressed):
        opened.append(path)
        return reader(path, compressed)

    with monkeypatch.context() as patch:
        patch.setattr(_codex_files, "_reader", count)
        patch.setattr(model, "_messages_to_events", replace)
        actual = read_checked(query, agent="codex", text=needle)
    assert opened.count(second) == 1
    assert opened.count(first) == 2
    expected = query(agent="codex", text=needle, scanned_sessions_out={})
    assert actual == (expected, True)
    assert read_checked(query, agent="codex", text=needle) == (expected, False)


@pytest.mark.parametrize("shadow", [True, False])
def test_second_change_does_not_mix_summary_and_text(fake_codex_session, monkeypatch, shadow):
    from ai_r.parsers import _codex_files
    from ai_r.parsers._history import read_checked

    needle = "11111111-1111-4111-8111-111111111111"
    first = fake_codex_session
    text = first.read_text().replace("Done.", "x" * 8192 + needle)
    text = text.replace('"timestamp": "2026-06-14T10:00:04Z", ', "")
    if shadow:
        older = first.with_name("rollout-older.jsonl")
        older.write_text(text)
        os.utime(older, (100, 100))
        other = first.with_name("rollout-other.jsonl")
        other.write_text(text.replace("test-codex-1", "other"))
        os.utime(other, (200, 200))
    first.write_text(text.replace(needle, "absent") if shadow else text)
    check = _codex_files.changed
    days = iter(["15", "16"])

    def change(stamps):
        day = next(days, None)
        if day:
            updated = text if shadow else text.replace("2026-06-14", "2026-06-" + day)
            if shadow:
                updated = updated.replace(needle, "absent") if day == "15" else updated.replace("test-codex-1", "new")
            first.write_text(updated if day == "15" else updated.replace("x" * 8192, day))
        return check(stamps)

    with monkeypatch.context() as patch:
        patch.setattr(_codex_files, "changed", change)
        actual = read_checked(query, agent="codex", text=needle)
    expected = query(agent="codex", text=needle, scanned_sessions_out={})
    assert actual == (expected, True)


@pytest.mark.parametrize("token", [b"2E85104E-D387-44B8-AD06-5A431BAA79C1", b"\\u0041"])
def test_probe_checks_boundaries_without_copying_whole_blocks(monkeypatch, token):
    needle = b"2e85104e-d387-44b8-ad06-5a431baa79c1"
    sizes = []
    check = _uuid_probe.possible

    def measure(data, key):
        sizes.append(len(data))
        return check(data, key)

    monkeypatch.setattr(_uuid_probe, "possible", measure)
    for split in range(1, len(token)):
        chunks = iter([b"x" * 4096 + token[:split], token[split:] + b"y" * 4096])
        assert _uuid_probe.Probe(lambda size: next(chunks, b""), needle).finish()
    assert max(sizes) <= 4096 + len(token)
    single_bytes = iter(bytes([byte]) for byte in token)
    assert _uuid_probe.Probe(lambda size: next(single_bytes, b""), needle).finish()


@pytest.mark.parametrize("length", [30_000, 53_446, 1_200_000])
def test_header_reader_limits_text_decoding_before_probing_rest(fake_codex_session, monkeypatch, length):
    path = fake_codex_session
    needle = "11111111-1111-4111-8111-111111111111"
    data = path.read_bytes().replace(b"/tmp/work", b"x" * length).replace(
        b"Done.", b"x" * 1_100_000 + needle.encode()
    )
    path.write_bytes(data)
    expected = query(agent="codex", text=needle, scanned_sessions_out={})
    assert expected
    header = codex._header_uuid
    totals = []

    def trace(path, stamp, source):
        total = 0

        def read(size):
            nonlocal total
            chunk = source(size)
            total += len(chunk)
            return chunk

        uid = header(path, stamp, read)
        totals.append(total)
        return uid

    monkeypatch.setattr(codex, "_header_uuid", trace)
    assert query(agent="codex", text=needle) == expected
    assert len(totals) == 1
    assert totals[0] >= length
    if length < 64 * 1024:
        assert totals[0] <= 72 * 1024
