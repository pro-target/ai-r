"""Parallel signature production must preserve source identity and fail closed."""
from threading import Barrier

from ai_r.parsers import _history, _uuid_probe


def test_brain_signature_overlaps_directory_reads(tmp_path, monkeypatch):
    root = tmp_path / "brain"
    for name in ("a", "b"):
        (root / name).mkdir(parents=True)
    expected = _uuid_probe.brain_signature([str(root)])
    barrier = Barrier(2, timeout=3)
    stamp = _history.file_stamp

    def check(path):
        if path.parent == root:
            barrier.wait()
        return stamp(path)

    monkeypatch.setattr(_history, "file_stamp", check)
    assert _uuid_probe.brain_signature([str(root)]) == expected


def test_claude_signature_tracks_nested_files_and_rejects_links(tmp_path):
    root = tmp_path / "projects"
    for i in range(130):
        (root / str(i)).mkdir(parents=True)
    signature = _uuid_probe.claude_signature([str(root)])
    assert signature is not None
    transcript = root / "4/id/subagents/agent-1.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("{}")
    changed = _uuid_probe.claude_signature([str(root)])
    assert changed is not None and changed != signature
    transcript.write_text('{"type":"user"}')
    assert _uuid_probe.claude_signature([str(root)]) != changed
    (root / "other").symlink_to(transcript.parent)
    assert _uuid_probe.claude_signature([str(root)]) is None
    (root / "other").unlink()
    (root / "4/tool-results").symlink_to(transcript.parent)
    assert _uuid_probe.claude_signature([str(root)]) is not None
