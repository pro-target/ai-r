"""Hermetic tests for the shared guarded JSONL reader (``iter_jsonl_records``).

Covers the caps that keep a single pathological file from exhausting memory:
per-line skip, recovery after an over-long line, and — the regression the
external audit flagged — a newline-free/long-tailed file must NOT let the
buffer regrow chunk-by-chunk up to ``max_total_bytes``.
"""

from __future__ import annotations

import json
import tracemalloc

import pytest

from ai_r.parsers import antigravity, claude, codex, pi, zcode
from ai_r.parsers._common import iter_jsonl_records


@pytest.mark.parametrize("parser,fixture", [
    (claude, "fake_claude_session"), (codex, "fake_codex_session"),
    (pi, "fake_pi_session"), (antigravity, "fake_antigravity_brain"),
])
def test_session_completeness_after_torn_tail(request, parser, fixture):
    path = request.getfixturevalue(fixture)
    if parser is antigravity:
        path = path / ".system_generated/logs/overview.txt"
        path = path.rename(path.with_name("transcript_full.jsonl"))
    session = parser.list_sessions()[0]
    assert session.completeness["status"] == "complete"
    before = parser.read_messages(session.uuid)
    with path.open("ab") as fh:
        fh.write(b'{"type":"private')
    listed = parser.list_sessions()[0]
    read = parser.read_session(session.uuid)
    assert read.completeness == listed.completeness
    assert read.completeness["status"] == "partial"
    assert read.completeness["issues"] == {"malformed": 1}
    assert parser.read_messages(session.uuid) == before


def _write(tmp_path, text: str):
    p = tmp_path / "s.jsonl"
    p.write_text(text, encoding="utf-8")
    return p


def test_empty_metadata_overview_and_compaction_are_distinct(
    fake_claude_session, fake_antigravity_brain, fake_codex_session,
):
    fake_claude_session.write_bytes(b"")
    assert claude.read_session(fake_claude_session.stem).completeness["status"] == "empty"
    assert antigravity.read_session(fake_antigravity_brain.name).completeness["status"] == "overview_only"
    header = fake_codex_session.read_text().splitlines()[0]
    fake_codex_session.write_text(header + "\n")
    assert codex.read_session("test-codex-1").completeness["status"] == "metadata_only"
    fake_codex_session.write_text(header + '\n{"type":"compacted","payload":{}}\n')
    status = codex.read_session("test-codex-1").completeness
    assert status["status"] == "compaction_only"
    assert status["compactions"] == 1


def test_reads_all_valid_records(tmp_path) -> None:
    p = _write(tmp_path, '{"a":1}\n{"b":2}\n{"c":3}\n')
    assert list(iter_jsonl_records(p)) == [{"a": 1}, {"b": 2}, {"c": 3}]


def test_invalid_encoding_does_not_look_complete(fake_claude_session):
    data = fake_claude_session.read_bytes()
    fake_claude_session.write_bytes(data + b'{"type":"user","message":{"content":"\xff"}}\n')
    status = claude.read_session(fake_claude_session.stem).completeness
    assert status["status"] == "partial"
    assert status["issues"] == {"invalid_encoding": 1}


def test_codex_event_only_and_isolated_diagnostics(fake_codex_session):
    header = fake_codex_session.read_text().splitlines()[0]
    fake_codex_session.write_text(header + '\n{"type":"event_msg","payload":{"type":"user_message","message":"hi"}}\n')
    item = codex.list_sessions()[0]
    assert item.completeness["status"] == "complete"
    item.completeness["issues"]["fake"] = 1
    assert not codex.read_session(item.uuid).completeness["issues"]


@pytest.mark.parametrize("content", [{"type": []}, [{"type": {}}]])
def test_antigravity_bad_part_type_preserves_neighbor(fake_antigravity_brain_with_transcript, content):
    brain = fake_antigravity_brain_with_transcript
    path = brain / ".system_generated/logs/transcript_full.jsonl"
    bad = {"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": content}
    path.write_text(json.dumps(bad) + "\n" + path.read_text())
    assert antigravity.read_session(brain.name).completeness["status"] == "partial"
    assert any(m.text == "Set up the lab" for m in antigravity.read_messages(brain.name))


def test_overview_fallback_after_system_only_transcript(fake_antigravity_brain):
    path = fake_antigravity_brain / ".system_generated/logs/transcript_full.jsonl"
    path.write_text('{"type":"SYSTEM_MESSAGE","source":"SYSTEM","content":"notice"}\n')
    assert antigravity.read_session(fake_antigravity_brain.name).completeness["status"] == "overview_only"


def test_empty_antigravity_transcript_preserves_id(fake_antigravity_brain):
    path = fake_antigravity_brain / ".system_generated/logs/overview.txt"
    path.rename(path.with_name("transcript_full.jsonl")).write_bytes(b"")
    assert antigravity.read_session(fake_antigravity_brain.name).completeness["status"] == "empty"


def test_zcode_rollout_gap(fake_zcode_rollout):
    record = json.loads(fake_zcode_rollout.read_text().splitlines()[0])
    record["request"].update(messagesKind="tail", messageOffset=8, messageCount=9)
    fake_zcode_rollout.write_text(json.dumps(record))
    assert zcode.read_session(record["sessionId"]).completeness["status"] == "partial"


def test_claude_malformed_payload(fake_claude_session):
    fake_claude_session.write_text('{"type":"assistant","message":"wrong"}\n')
    assert claude.read_session(fake_claude_session.stem).completeness["status"] == "partial"


def test_skips_blank_invalid_and_non_dict(tmp_path) -> None:
    p = _write(tmp_path, '{"a":1}\n\n  \nnot json\n[1,2,3]\n{"b":2}\n')
    assert list(iter_jsonl_records(p)) == [{"a": 1}, {"b": 2}]


def test_final_line_without_newline(tmp_path) -> None:
    p = _write(tmp_path, '{"a":1}\n{"b":2}')
    assert list(iter_jsonl_records(p)) == [{"a": 1}, {"b": 2}]


def test_over_long_line_skipped_then_recovers(tmp_path) -> None:
    """A line past the cap is skipped whole; the next valid line still parses."""
    huge = "x" * 5000
    p = _write(tmp_path, f'{{"huge":"{huge}"}}\n{{"ok":1}}\n')
    assert list(iter_jsonl_records(p, max_line_bytes=1024)) == [{"ok": 1}]


def test_multichunk_over_long_then_recovers(tmp_path) -> None:
    """An over-long line spanning MANY 1 MiB read-chunks is discarded, and a
    valid record after its newline still parses — exercises the over_long
    state persisting across chunks (where the buffer used to regrow)."""
    blob = "x" * (3 * 1024 * 1024)  # 3 MiB, no newline -> spans 3+ chunks
    p = _write(tmp_path, f'{blob}\n{{"ok":1}}\n')
    assert list(iter_jsonl_records(p, max_line_bytes=1024)) == [{"ok": 1}]


def test_pure_newline_free_blob_yields_nothing(tmp_path) -> None:
    p = _write(tmp_path, "y" * (3 * 1024 * 1024))
    assert list(iter_jsonl_records(p, max_line_bytes=1024)) == []


def test_total_cap_keeps_complete_lines_and_drops_partial_line(tmp_path, caplog) -> None:
    p = _write(tmp_path, '{"a":1}\n{} trailing-data')
    assert list(iter_jsonl_records(p, max_total_bytes=8)) == [{"a": 1}]
    assert list(iter_jsonl_records(p, max_total_bytes=10)) == [{"a": 1}]
    assert len(caplog.records) == 2
    assert all("total_limit=True" in record.message for record in caplog.records)


def test_exact_limit_at_eof_is_clean(tmp_path, caplog) -> None:
    p = _write(tmp_path, '{"a":1}')
    assert list(iter_jsonl_records(p, max_total_bytes=7)) == [{"a": 1}]
    assert not caplog.records


def test_skips_reported_once_without_content_or_filename(tmp_path, caplog) -> None:
    p = _write(tmp_path, "secret\n[]\n" + "x" * (2 * 1024 * 1024) + "\n{}\n")
    assert list(iter_jsonl_records(p, max_line_bytes=8)) == [{}]
    assert [r.message for r in caplog.records] == [
        "JSONL read incomplete: malformed=1 non_object=1 oversized=1 total_limit=False"
    ]


def test_newline_free_file_does_not_regrow_buffer(tmp_path) -> None:
    """Regression (audit): a 6 MiB newline-free file must stay bounded to a
    couple of read-chunks, not accumulate toward max_total_bytes (~1 GiB).
    Peak traced allocation is asserted well under the file size."""
    p = _write(tmp_path, "z" * (16 * 1024 * 1024))
    tracemalloc.start()
    tracemalloc.reset_peak()
    result = list(iter_jsonl_records(p, max_line_bytes=1024))
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert result == []
    # New behaviour: buffer bounded to ~1 read-chunk regardless of file size
    # (~4 MiB traced). Old (buggy) behaviour let pending grow to ~16 MiB. An
    # 8 MiB line cleanly separates the two and is non-flaky.
    assert peak < 8 * 1024 * 1024
