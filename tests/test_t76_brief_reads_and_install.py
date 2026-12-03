"""Hermetic tests for T76: audit_brief read files, subagent agent-scoping, and install/uninstall safety."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from ai_r.audit_brief import audit_brief

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _tool_use(tid: str, name: str, inp: dict) -> dict:
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def test_audit_brief_files_read_top20_and_budget_drop(
    tmp_sessions_dir: Path,
) -> None:
    """audit_brief reports files.read/read_count (top 20) and drops read on budget."""
    session_id = "t76-reads-1"
    proj = tmp_sessions_dir / ".claude" / "projects" / "proj-t76"
    content: list[dict] = []
    # 22 distinct read files; file_00 read 3 times, file_01 read 2 times, rest 1 time
    for i in range(22):
        repeats = 3 if i == 0 else (2 if i == 1 else 1)
        for r in range(repeats):
            content.append(
                _tool_use(
                    f"r-{i}-{r}",
                    "Read",
                    {"file_path": f"/repo/very/long/read/path/file_{i:02d}.py"},
                )
            )
    content.append(
        _tool_use(
            "e-1",
            "Edit",
            {"file_path": "/repo/src/edited.py", "old_string": "a", "new_string": "b"},
        )
    )
    _write_jsonl(
        proj / f"{session_id}.jsonl",
        [
            {
                "type": "user",
                "sessionId": session_id,
                "message": {"role": "user", "content": "Inspect the codebase."},
                "timestamp": "2026-10-01T10:00:00Z",
            },
            {
                "type": "assistant",
                "sessionId": session_id,
                "message": {"role": "assistant", "content": content},
                "timestamp": "2026-10-01T10:00:05Z",
            },
        ],
    )

    full = audit_brief(session_id, agent="claude", budget_chars=0)
    assert full["files"]["count"] == 1
    assert full["files"]["read_count"] == 22
    assert len(full["files"]["read"]) == 20
    assert full["files"]["read"][0] == {
        "file": "/repo/very/long/read/path/file_00.py",
        "reads": 3,
    }
    assert full["files"]["read"][1] == {
        "file": "/repo/very/long/read/path/file_01.py",
        "reads": 2,
    }

    tight = audit_brief(session_id, agent="claude", budget_chars=600)
    assert "file_details" in tight["budget"]["dropped"]
    assert tight["files"]["edited"] is None
    assert tight["files"]["edited_dropped"] is True
    assert tight["files"]["read"] is None
    assert tight["files"]["read_dropped"] is True
    assert tight["files"]["read_count"] == 22


def test_audit_brief_budget_drops_read_even_without_edits(
    tmp_sessions_dir: Path,
) -> None:
    """_drop_file_details drops files.read when only reads exist (no edits)."""
    session_id = "t76-reads-only"
    proj = tmp_sessions_dir / ".claude" / "projects" / "proj-t76-ro"
    reads = [
        _tool_use(
            f"ro-{i}",
            "Read",
            {"file_path": f"/repo/only/reads/module_{i:02d}.py"},
        )
        for i in range(10)
    ]
    _write_jsonl(
        proj / f"{session_id}.jsonl",
        [
            {
                "type": "user",
                "sessionId": session_id,
                "message": {"role": "user", "content": "Read files."},
                "timestamp": "2026-10-01T10:00:00Z",
            },
            {
                "type": "assistant",
                "sessionId": session_id,
                "message": {"role": "assistant", "content": reads},
                "timestamp": "2026-10-01T10:00:05Z",
            },
        ],
    )

    full = audit_brief(session_id, agent="claude", budget_chars=0)
    assert full["files"]["count"] == 0
    assert full["files"]["read_count"] == 10
    tight = audit_brief(
        session_id, agent="claude", budget_chars=full["budget"]["used_chars"] - 50
    )
    assert "file_details" in tight["budget"]["dropped"]
    assert tight["files"]["read"] is None
    assert tight["files"]["read_dropped"] is True
    assert "edited_dropped" not in tight["files"]
    assert tight["files"]["read_count"] == 10


def test_audit_brief_subagent_scopes_agent_and_counts_reads(
    tmp_sessions_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """include_subagents calls children_of(uuid, agent=agent_label) and reports files_read_count."""
    proj = tmp_sessions_dir / ".claude" / "projects" / "proj-t76-sub"
    parent_uid = "t76-parent-1"
    child_uid = "agent-t76-child-1"
    _write_jsonl(
        proj / f"{parent_uid}.jsonl",
        [
            {
                "type": "user",
                "sessionId": parent_uid,
                "message": {"role": "user", "content": "Spawn worker."},
                "timestamp": "2026-10-01T10:00:00Z",
            }
        ],
    )
    _write_jsonl(
        proj / parent_uid / "subagents" / f"{child_uid}.jsonl",
        [
            {
                "type": "user",
                "sessionId": parent_uid,
                "isSidechain": True,
                "message": {"role": "user", "content": "Inspect files."},
                "timestamp": "2026-10-01T10:00:05Z",
            },
            {
                "type": "assistant",
                "sessionId": parent_uid,
                "isSidechain": True,
                "message": {
                    "role": "assistant",
                    "content": [
                        _tool_use("sr1", "Read", {"file_path": "/repo/a.py"}),
                        _tool_use("sr2", "Read", {"file_path": "/repo/a.py"}),
                        _tool_use("sr3", "Read", {"file_path": "/repo/b.py"}),
                    ],
                },
                "timestamp": "2026-10-01T10:00:06Z",
            },
        ],
    )

    import ai_r.session_stats as ss

    seen_calls: list[tuple[str, str | None]] = []
    real_children_of = ss.children_of

    def spy_children_of(parent_uuid: str, *, agent: str | None = None):
        seen_calls.append((parent_uuid, agent))
        return real_children_of(parent_uuid, agent=agent)

    monkeypatch.setattr(ss, "children_of", spy_children_of)

    brief = audit_brief(parent_uid, agent="claude", include_subagents=True)
    assert seen_calls == [(parent_uid, "claude")]
    assert brief["subagents"]["count"] == 1
    assert brief["subagents"]["children"][0]["files_read_count"] == 2


def test_install_sh_aborts_safely_when_mktemp_fails(tmp_path: Path) -> None:
    """install.sh deletes nothing when mktemp fails (PATH stub + fake HOME)."""
    home = tmp_path / "home"
    sentinel = home / "keep_me.txt"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("untouched", encoding="utf-8")

    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir()
    fake_mktemp = stub_bin / "mktemp"
    fake_mktemp.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    fake_mktemp.chmod(0o755)

    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PATH"] = f"{stub_bin}:{env.get('PATH', '')}"
    env["DRY_RUN"] = "1"

    proc = subprocess.run(
        ["bash", str(REPO_ROOT / "install.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "mktemp" in proc.stderr
    assert sentinel.exists()
    assert sentinel.read_text(encoding="utf-8") == "untouched"


def test_uninstall_sh_dry_run_leaves_everything_intact(tmp_path: Path) -> None:
    """uninstall.sh --dry-run and DRY_RUN=1 print what would be removed without touching files."""
    home = tmp_path / "home"
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    target_bin = tmp_path / "real_bin"
    target_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    (bin_dir / "ai-r").symlink_to(target_bin)
    (bin_dir / "ai-r-mcp").symlink_to(target_bin)

    claude_cfg = home / ".claude.json"
    claude_cfg.write_text(
        json.dumps({"mcpServers": {"ai-r": {"command": "x"}, "keep": {"command": "y"}}}),
        encoding="utf-8",
    )
    codex_cfg = home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True)
    codex_cfg.write_text(
        "# Added by ai-r installer\n[mcp_servers.ai-r]\ncommand = \"ai-r-mcp\"\n",
        encoding="utf-8",
    )
    opencode_cfg = home / ".config" / "opencode" / "opencode.jsonc"
    opencode_cfg.parent.mkdir(parents=True)
    opencode_cfg.write_text(
        '{\n  "mcp": {\n    "ai-r": {"type": "local"}\n  }\n}\n',
        encoding="utf-8",
    )
    anti_cfg = home / ".gemini" / "antigravity" / "mcp_config.json"
    anti_cfg.parent.mkdir(parents=True)
    anti_cfg.write_text(
        json.dumps({"mcpServers": {"ai-r": {"command": "ai-r-mcp"}}}),
        encoding="utf-8",
    )

    skill_src = REPO_ROOT / "install" / "pi" / "skills" / "ai-r" / "SKILL.md"
    skill_dst = home / ".agents" / "skills" / "ai-r" / "SKILL.md"
    skill_dst.parent.mkdir(parents=True)
    shutil.copy2(skill_src, skill_dst)

    share_dir = home / ".local" / "share" / "ai-r"
    share_dir.mkdir(parents=True)
    share_marker = share_dir / "marker"
    share_marker.write_text("installed", encoding="utf-8")

    snapshots = {
        claude_cfg: claude_cfg.read_text(encoding="utf-8"),
        codex_cfg: codex_cfg.read_text(encoding="utf-8"),
        opencode_cfg: opencode_cfg.read_text(encoding="utf-8"),
        anti_cfg: anti_cfg.read_text(encoding="utf-8"),
        skill_dst: skill_dst.read_text(encoding="utf-8"),
        share_marker: share_marker.read_text(encoding="utf-8"),
    }

    for args, extra_env in (
        (["--dry-run", "--purge"], {}),
        (["--purge"], {"DRY_RUN": "1"}),
    ):
        env = dict(os.environ)
        env["HOME"] = str(home)
        env.update(extra_env)
        proc = subprocess.run(
            ["bash", str(REPO_ROOT / "uninstall.sh"), *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "[dry-run] would remove" in proc.stdout
        assert str(bin_dir / "ai-r") in proc.stdout
        assert str(share_dir) in proc.stdout

        assert (bin_dir / "ai-r").is_symlink()
        assert (bin_dir / "ai-r-mcp").is_symlink()
        for path, original in snapshots.items():
            assert path.exists(), f"{path} was removed in dry-run"
            assert path.read_text(encoding="utf-8") == original
        assert not list(home.rglob("*.bak.*"))
