"""Sparse project roots must stay cheap without hiding nested sessions."""
import os
from pathlib import Path

from ai_r.parsers import claude


def test_sparse_inventory(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    for i in range(100):
        (root / str(i) / "memory").mkdir(parents=True)
    (root / "empty").mkdir()
    nested = root / "9" / "memory" / "parent" / "subagents"
    nested.mkdir(parents=True)
    record = '{"type":"user","message":{"role":"user","content":"hello"}}\n'
    (nested / "agent-nested.jsonl").write_text(record)
    (root / "8" / "main.jsonl").write_text(record)
    (root / "alias").symlink_to(root / "8")
    (root / "9" / "memory" / "loop").symlink_to(root)
    original = os.stat
    probes = []

    def count_stat(path, *args, **kwargs):
        if isinstance(path, (str, Path)) and str(path).startswith(str(root)):
            probes.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", count_stat)
    assert sorted(s.uuid for s in claude.list_sessions(str(root))) == ["agent-nested", "main"]
    # Only populated projects need inode checks. Budget includes overlay
    # checks, the root, aliases and metadata reads for the two sessions.
    assert len(probes) < 30

    # A formerly empty tree can become active between two calls.
    late = root / "7" / "memory" / "subagents"
    late.mkdir()
    (late / "agent-late.jsonl").write_text(record)
    assert sorted(s.uuid for s in claude.list_sessions(str(root))) == [
        "agent-late", "agent-nested", "main"
    ]


def test_sparse_lookup(tmp_path, monkeypatch):
    for i in range(100):
        (tmp_path / str(i) / "memory").mkdir(parents=True)
    nested = tmp_path / "9" / "memory" / "parent" / "subagents"
    nested.mkdir(parents=True)
    (nested / "agent-found.jsonl").write_text("{}\n")
    original = os.stat
    probes = []

    def count_stat(path, *args, **kwargs):
        if isinstance(path, (str, Path)) and str(path).startswith(str(tmp_path)):
            probes.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", count_stat)
    assert not claude.session_exists("missing", str(tmp_path))
    assert claude.session_exists("agent-found", str(tmp_path))
    assert len(probes) < 30


def test_empty_project_can_gain_and_lose_nested_sessions(tmp_path):
    root = tmp_path / "projects"
    memory = root / "empty" / "memory"
    memory.mkdir(parents=True)
    assert claude.list_sessions(str(root)) == []

    nested = memory / "parent" / "subagents"
    nested.mkdir(parents=True)
    new = nested / "agent-late.jsonl"
    new.write_text('{"type":"user","message":{"role":"user","content":"late"}}\n')
    assert [s.uuid for s in claude.list_sessions(str(root))] == ["agent-late"]

    new.unlink()
    assert claude.list_sessions(str(root)) == []
