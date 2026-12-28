"""The same Codex transcript remains accessible after Zstandard archiving."""
import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager

import pytest

from ai_r.events.query import query
from ai_r.events._common import _sha256
from ai_r.locate import locate
from ai_r.parsers import codex
from ai_r.parsers._common import iter_jsonl_records
from ai_r.parsers._history import JsonlDiagnostics

try:
    from compression import zstd
except ImportError:
    zstd = None

requires_decoder = pytest.mark.skipif(
    zstd is None and not shutil.which("zstd"), reason="no Zstandard decoder available"
)
SID = "c39feac2-4a44-4abe-bbfa-70564b492f91"


def frame(data):
    """Encode a single raw block, without depending on any compression package."""
    assert len(data) <= 128 * 1024
    return (b"\x28\xb5\x2f\xfd\xa0" + len(data).to_bytes(4, "little")
            + ((len(data) << 3) | 1).to_bytes(3, "little") + data)


def rollout(text="from archive"):
    records = [
        {"type": "session_meta", "payload": {"id": SID, "cwd": "/test/project"}},
        {"type": "response_item", "payload": {"type": "message", "role": "user",
                                               "content": text}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10}}}},
    ]
    return ("\n".join(map(json.dumps, records)) + "\n").encode()


def archive(tmp_path, root="archived_sessions"):
    path = tmp_path / ".codex" / root / "2026" / "01" / f"rollout-{SID}.jsonl.zst"
    path.parent.mkdir(parents=True)
    path.write_bytes(frame(rollout()))
    return path


@requires_decoder
@pytest.mark.parametrize("root", ["sessions", "archived_sessions"])
def test_archived_rollout(root, tmp_path, monkeypatch):
    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    path = archive(tmp_path, root)
    assert [(s.uuid, s.project_dir, s.message_count) for s in codex.list_sessions()] == [
        (SID, "/test/project", 1)]
    assert locate(SID[:8], agent="codex")["matches"][0]["path"] == str(path)
    assert codex.session_exists(SID)
    assert codex.read_messages(SID)[0].text == "from archive"
    assert codex.read_token_usage(SID)["total"] == 10
    assert [r["text"] for r in query(agent="codex", session=SID, type="user_turn")] == [
        "from archive"]


@requires_decoder
def test_agent_notice_keeps_delivery_metadata_without_revealing_encrypted_content(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    path = archive(tmp_path)
    text = "Message Type: MESSAGE\n"
    notice = {"type": "response_item", "payload": {
        "type": "agent_message", "author": "/root/worker", "recipient": "/root",
        "content": [{"type": "text", "text": text}, {"type": "encrypted_content", "text": "opaque"}],
    }}
    ordinary = {"type": "response_item", "payload": {
        "type": "message", "role": "assistant", "content": text,
    }}
    path.write_bytes(frame(rollout() + b"".join(json.dumps(r).encode() + b"\n" for r in (notice, ordinary))))
    rows = query(agent="codex", session=SID, type="assistant_turn", limit=0)
    assert [r["id"] for r in rows] == [f"{SID}:1", f"{SID}:2"]
    assert rows[0]["agent_message"] == {"author": "/root/worker", "recipient": "/root", "encrypted": True}
    assert "agent_message" not in rows[1]
    assert all(r["sha256"] == _sha256("assistant_turn", text, r["refs"]) for r in rows)
    assert "opaque" not in str(rows)


@requires_decoder
def test_duplicate_uses_newest_then_reloads(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    compressed = archive(tmp_path)
    plain = compressed.with_suffix("")
    plain.write_bytes(rollout("new plaintext"))
    os.utime(compressed, (100, 100))
    os.utime(plain, (101, 101))
    assert [s.title for s in codex.list_sessions()] == ["new plaintext"]
    assert locate(SID, agent="codex")["matches"][0]["path"] == str(plain)
    compressed.write_bytes(frame(rollout("new archive")))
    assert [s.title for s in codex.list_sessions()] == ["new archive"]
    assert codex.read_messages(SID)[0].text == "new archive"


@requires_decoder
def test_partial_and_limits(tmp_path):
    path = tmp_path / "rollout-capped.jsonl.zst"
    path.write_bytes(frame(b'{"n":1}\n') + frame(b'{"n":2}\n')[:-3])
    diagnostics = JsonlDiagnostics()
    assert list(iter_jsonl_records(path, diagnostics=diagnostics)) == [{"n": 1}]
    assert diagnostics.unavailable
    path.write_bytes(frame(b'{"n":"long line"}\n{"n":2}\n'))
    diagnostics = JsonlDiagnostics()
    assert list(iter_jsonl_records(path, diagnostics=diagnostics, max_line_bytes=9)) == [{"n": 2}]
    assert diagnostics.oversized == 1
    diagnostics = JsonlDiagnostics()
    assert list(iter_jsonl_records(path, diagnostics=diagnostics, max_total_bytes=18)) == [
        {"n": "long line"}]
    assert diagnostics.total_limit


def test_missing_decoder_does_not_cache_an_empty_index(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    path = archive(tmp_path)
    path.write_bytes(frame(rollout(SID)))
    with monkeypatch.context() as blocked:
        blocked.setitem(sys.modules, "compression.zstd", None)
        blocked.setenv("PATH", str(tmp_path))
        assert query(agent="codex", text=SID) == []
        assert "Zstandard decoding requires" in caplog.text
    if zstd is not None or shutil.which("zstd"):
        assert [r["session_id"] for r in query(agent="codex", text=SID)] == [SID]


@requires_decoder
def test_damaged_compressed_probe_keeps_readable_prefix(tmp_path, monkeypatch):
    from ai_r.parsers._history import read_checked

    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    packed = archive(tmp_path)
    needle = "11111111-1111-4111-8111-111111111111"
    packed.write_bytes(frame(rollout("x" * 8192)) + frame(b"truncated\n")[:-5])
    expected = read_checked(query, agent="codex", text=needle, scanned_sessions_out={})
    assert expected == ([], True)
    assert read_checked(query, agent="codex", text=needle) == expected


@requires_decoder
def test_older_damaged_archive_reports_interruption_without_winning(tmp_path, monkeypatch):
    from ai_r._local_index import digest, save_index, uuid_index_dir
    from ai_r.parsers._history import read_checked, sessions_scan_signature

    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    packed = archive(tmp_path)
    needle = "11111111-1111-4111-8111-111111111111"
    packed.write_bytes(frame(rollout(needle)) + frame(b"broken")[:-3])
    os.utime(packed, (100, 100))
    original = packed.with_suffix("")
    original.write_bytes(rollout("newer"))
    os.utime(original, (101, 101))
    expected = read_checked(query, agent="codex", text=needle, scanned_sessions_out={})
    assert expected == ([], True)
    roots = codex.source_roots()
    signature = sessions_scan_signature(roots)
    old = uuid_index_dir() / (digest(("CODEX", roots, 3)) + ".json")
    save_index(old, [digest((signature, needle)), []])
    for _ in range(2):
        assert read_checked(query, agent="codex", text=needle) == expected


@requires_decoder
def test_damaged_newer_archive_keeps_canonical_selection(tmp_path, monkeypatch):
    from ai_r.parsers._history import read_checked

    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    packed = archive(tmp_path)
    old = packed.with_suffix("")
    needle = "11111111-1111-4111-8111-111111111111"
    old.write_bytes(rollout(needle) + b"{")
    os.utime(old, (100, 100))
    newer = rollout("x" * 8200) + rollout("newer").splitlines(keepends=True)[1]
    packed.write_bytes(frame(newer) + frame(b"broken")[:-3])
    os.utime(packed, (101, 101))
    expected = read_checked(query, agent="codex", text=needle, scanned_sessions_out={})
    assert expected == ([], True)
    assert read_checked(query, agent="codex", text=needle) == expected


@pytest.mark.parametrize("payload", ["garbage", None, False, 0, [], "", {"id": ""}])
def test_uuid_search_obeys_canonical_header_rules(tmp_path, monkeypatch, payload):
    from ai_r.parsers._history import read_checked

    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    path = tmp_path / ".codex/sessions/rollout-test.jsonl"
    path.parent.mkdir(parents=True)
    needle = "11111111-1111-4111-8111-111111111111"
    header = json.dumps({"type": "session_meta", "payload": payload}).encode()
    text = "x" * 8192 + ("" if isinstance(payload, dict) else needle)
    path.write_bytes(header + b"\n" + rollout(text))
    expected = read_checked(query, agent="codex", text=needle, scanned_sessions_out={})
    assert read_checked(query, agent="codex", text=needle) == expected


@requires_decoder
def test_transient_probe_error_keeps_session_for_canonical_read(tmp_path, monkeypatch):
    from ai_r.parsers import _uuid_probe
    from ai_r.parsers._history import read_checked

    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    needle = "11111111-1111-4111-8111-111111111111"
    packed = archive(tmp_path)
    packed.write_bytes(frame(rollout("x" * 8192 + needle)))
    expected = query(agent="codex", text=needle, scanned_sessions_out={})
    assert expected
    finish = _uuid_probe.Probe.finish

    def fail(self):
        if not self.match:
            raise OSError("temporary read failure")
        return finish(self)

    monkeypatch.setattr(_uuid_probe.Probe, "finish", fail)
    assert read_checked(query, agent="codex", text=needle) == (expected, True)


@requires_decoder
def test_uuid_probe_opens_compressed_miss_once(tmp_path, monkeypatch):
    from ai_r.parsers import _jsonl_stream, _uuid_probe

    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    path = archive(tmp_path)
    path.write_bytes(frame(rollout("x" * 8192)))
    opens = []
    reader = _jsonl_stream._zstd_reader

    def trace(path):
        opens.append(path)
        return reader(path)

    monkeypatch.setattr(_jsonl_stream, "_zstd_reader", trace)
    monkeypatch.setattr(_uuid_probe, "_zstd_reader", trace)
    needle = "11111111-1111-4111-8111-111111111111"
    assert query(agent="codex", text=needle) == []
    assert opens == [path]
    assert query(agent="codex", text=needle) == []
    assert opens == [path]


@requires_decoder
def test_uuid_probe_carries_bytes_across_header_boundary(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    path = archive(tmp_path)
    needle = "11111111-1111-4111-8111-111111111111"
    data = rollout(needle)
    data = data.replace(needle.encode(), b"x" * (8192 - data.index(needle.encode()) - 7) + needle.encode())
    path.write_bytes(frame(data[:8192]) + frame(data[8192:]))
    expected = query(agent="codex", text=needle, scanned_sessions_out={})
    assert len(expected) == 1
    assert query(agent="codex", text=needle) == expected


@requires_decoder
def test_plaintext_only_index_cannot_hide_an_archive(tmp_path, monkeypatch):
    from ai_r._local_index import digest, save_index, uuid_index_dir
    from ai_r.parsers._history import sessions_scan_signature

    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    archive(tmp_path).write_bytes(frame(rollout(SID)))
    roots = codex.source_roots()
    old_path = uuid_index_dir() / (digest(("CODEX", roots, 1)) + ".json")
    save_index(old_path, [digest(sessions_scan_signature(roots)), []])
    assert [r["session_id"] for r in query(agent="codex", text=SID)] == [SID]


@pytest.mark.skipif(not shutil.which("zstd"), reason="needs zstd executable")
def test_external_decoder_reaped_on_early_exit_and_failure(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "compression.zstd", None)
    path = archive(tmp_path)
    path.write_bytes(frame(b'{"n":1}\n' * 16000) * 30)
    processes = []
    popen = subprocess.Popen

    def track(*args, **kwargs):
        process = popen(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", track)
    records = iter_jsonl_records(path)
    assert next(records) == {"n": 1}
    records.close()
    assert processes[0].poll() is not None
    path.write_bytes(b"broken input")
    diagnostics = JsonlDiagnostics()
    assert list(iter_jsonl_records(path, diagnostics=diagnostics)) == []
    assert diagnostics.unavailable and processes[1].poll() is not None


@pytest.mark.skipif(zstd is None, reason="needs stdlib Zstandard decoder")
def test_stdlib_without_external_process(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("stdlib decoder spawned an external process")

    monkeypatch.setattr(subprocess, "Popen", unexpected)
    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    archive(tmp_path)
    assert codex.read_messages(SID)[0].text == "from archive"


@requires_decoder
def test_interrupted_summary_retries_unchanged_archive(tmp_path, monkeypatch):
    from ai_r.parsers import _jsonl_stream

    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    archive(tmp_path)

    @contextmanager
    def interrupted(path):
        chunks = iter([rollout().splitlines(keepends=True)[0]])

        def read(size):
            try:
                return next(chunks)
            except StopIteration:
                raise OSError("transient read failure")
        yield read

    with monkeypatch.context() as blocked:
        blocked.setattr(_jsonl_stream, "_zstd_reader", interrupted)
        assert codex.list_sessions()[0].completeness["status"] == "partial"
    assert codex.list_sessions()[0].completeness["status"] == "complete"


@requires_decoder
def test_incomplete_archive_does_not_claim_exact_usage(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    path = archive(tmp_path)
    with path.open("ab") as file:
        file.write(frame(b'{"type":"event_msg"}\n')[:-2])
    assert codex.read_session(SID).completeness["status"] == "partial"
    assert codex.read_token_usage(SID) is None


@pytest.mark.skipif(zstd is None, reason="needs compressor for highly compressible fixture")
def test_message_cache_accounts_for_decoded_size(tmp_path, monkeypatch):
    from ai_r.parsers import _common

    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    path = archive(tmp_path)
    text = "x" * 262144
    path.write_bytes(zstd.compress(rollout(text)))
    session = codex.read_session(SID)
    messages = _common.cached_read_messages("CODEX", codex, SID, resolved=session)
    assert messages[0].text == text
    assert next(size for cached, size in _common._msg_cache.values() if cached is messages) >= len(text)


def test_archive_error_does_not_print_private_path(tmp_path, caplog):
    path = tmp_path / "private-client-name.jsonl.zst"
    diagnostics = JsonlDiagnostics()
    assert list(iter_jsonl_records(path, diagnostics=diagnostics)) == []
    assert diagnostics.unavailable and "Zstandard" in caplog.text
    assert str(tmp_path) not in caplog.text and path.name not in caplog.text


@requires_decoder
@pytest.mark.parametrize("readable_original", [True, False])
def test_damaged_newer_duplicate_uses_available_history(tmp_path, monkeypatch, readable_original):
    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    packed = archive(tmp_path)
    original = packed.with_suffix("")
    data = rollout(SID)
    header = data.splitlines(keepends=True)[0]
    original.write_bytes(data if readable_original else header)
    os.utime(original, (100, 100))
    packed.unlink()
    # Seed the persistent negative membership entry for the old empty file.
    query(agent="codex", text="11111111-1111-4111-8111-111111111111")
    packed.write_bytes(frame(header if readable_original else data) + frame(b"truncated\n")[:-5])
    os.utime(packed, (101, 101))
    selected = original if readable_original else packed
    assert [s.path for s in codex.list_sessions()] == [str(selected)]
    assert locate(SID[:8], agent="codex")["matches"][0]["path"] == str(selected)
    assert [m.text for m in codex.read_messages(SID)] == [SID]
    assert [r["session_id"] for r in query(agent="codex", text=SID)] == [SID]
    assert (codex.read_token_usage(SID) or {}).get("total") == (10 if readable_original else None)
