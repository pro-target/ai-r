"""Hermetic TDD tests for ZCode compaction/semantics, outcome filtering, and MCP opt-out."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tomllib
from pathlib import Path

import pytest

from ai_r.outcome import session_outcome
from ai_r.parsers import AgentName, zcode
from ai_r.parsers.models import Message

REPO_ROOT = Path(__file__).resolve().parent.parent


def _init_zcode_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE session (
            id           TEXT PRIMARY KEY,
            parent_id    TEXT,
            title        TEXT,
            directory    TEXT,
            task_type    TEXT NOT NULL DEFAULT 'interactive',
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL
        );
        CREATE TABLE message (
            id           TEXT PRIMARY KEY,
            session_id   TEXT NOT NULL REFERENCES session(id),
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data         TEXT NOT NULL,
            sequence     INTEGER
        );
        CREATE TABLE part (
            id           TEXT PRIMARY KEY,
            message_id   TEXT NOT NULL REFERENCES message(id),
            session_id   TEXT NOT NULL,
            time_created INTEGER NOT NULL,
            time_updated INTEGER NOT NULL,
            data         TEXT NOT NULL,
            sequence     INTEGER
        );
        """
    )
    return conn


def _create_agent_configs(home: Path) -> dict[Path, str]:
    claude_cfg = home / ".claude.json"
    claude_cfg.write_text(
        json.dumps({"mcpServers": {"session-mailbox": {"command": "sm"}}}),
        encoding="utf-8",
    )

    codex_cfg = home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True, exist_ok=True)
    codex_cfg.write_text(
        '[mcp_servers.other]\ncommand = "x"\n',
        encoding="utf-8",
    )

    opencode_cfg = home / ".config" / "opencode" / "opencode.jsonc"
    opencode_cfg.parent.mkdir(parents=True, exist_ok=True)
    opencode_cfg.write_text(
        '{\n  // existing config\n  "mcp": {\n    "other": {"type": "local"}\n  }\n}\n',
        encoding="utf-8",
    )

    anti_cfg = home / ".gemini" / "antigravity" / "mcp_config.json"
    anti_cfg.parent.mkdir(parents=True, exist_ok=True)
    anti_cfg.write_text(
        json.dumps({"mcpServers": {"other": {"command": "y"}}}),
        encoding="utf-8",
    )

    return {
        p: p.read_text(encoding="utf-8")
        for p in (claude_cfg, codex_cfg, opencode_cfg, anti_cfg)
    }


def test_zcode_skips_compaction_part_and_preserves_semantics(
    tmp_sessions_dir: Path,
) -> None:
    """Test A: compaction boundary part is skipped; message semantics is kept without fabricating."""
    db_path = tmp_sessions_dir / ".zcode" / "cli" / "db" / "db.sqlite"
    conn = _init_zcode_db(db_path)
    sid = "sess_compaction-1"
    conn.execute(
        "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?, ?)",
        (sid, None, "Compaction test", "/repo", "interactive", 1_790_000_000_000, 1_790_000_400_000),
    )
    conn.executemany(
        "INSERT INTO message VALUES (?, ?, ?, ?, ?, ?)",
        [
            (
                "m-0",
                sid,
                1_790_000_100_000,
                1_790_000_100_000,
                json.dumps({"role": "user", "time": {"created": 1_790_000_100_000}}),
                0,
            ),
            (
                "m-1",
                sid,
                1_790_000_200_000,
                1_790_000_200_000,
                json.dumps({"role": "assistant", "time": {"created": 1_790_000_200_000}}),
                1,
            ),
            (
                "m-2",
                sid,
                1_790_000_300_000,
                1_790_000_300_000,
                json.dumps(
                    {
                        "role": "user",
                        "time": {"created": 1_790_000_300_000},
                        "semantics": {
                            "origin": "agent_runtime",
                            "kind": "compact_summary",
                            "uiVisibility": "hidden",
                            "transcriptVisibility": "hidden",
                            "isSynthetic": True,
                            "ignoredNum": 123,
                            "ignoredNested": {"k": "v"},
                        },
                    }
                ),
                2,
            ),
        ],
    )
    conn.executemany(
        "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "p-0",
                "m-0",
                sid,
                1_790_000_100_000,
                1_790_000_100_000,
                json.dumps({"type": "text", "text": "обычный запрос"}),
                0,
            ),
            (
                "p-1",
                "m-1",
                sid,
                1_790_000_200_000,
                1_790_000_200_000,
                json.dumps(
                    {
                        "type": "compaction",
                        "timelineDisplay": "separator",
                        "compactReason": "context_limit",
                    }
                ),
                0,
            ),
            (
                "p-2",
                "m-2",
                sid,
                1_790_000_300_000,
                1_790_000_300_000,
                json.dumps({"type": "text", "text": "Summary:\n1. step done"}),
                0,
            ),
        ],
    )
    conn.commit()
    conn.close()

    msgs = zcode.read_messages(sid, override=str(db_path))
    assert len(msgs) == 3

    # Ordinary user message must not have "semantics" fabricated.
    assert "semantics" not in msgs[0].extra

    # Compaction part must be skipped with no text/tool leakage.
    assert msgs[1].text == ""
    assert msgs[1].thinking == ""
    assert msgs[1].tool_use == ()
    assert msgs[1].tool_result == ()
    assert "compaction" not in msgs[1].text
    assert "context_limit" not in msgs[1].text

    # Synthetic compaction-summary user turn retains scalar str/bool semantics.
    assert msgs[2].extra["semantics"] == {
        "origin": "agent_runtime",
        "kind": "compact_summary",
        "uiVisibility": "hidden",
        "transcriptVisibility": "hidden",
        "isSynthetic": True,
    }


def test_outcome_ignores_agent_runtime_compaction_summary() -> None:
    """Test B: agent_runtime compaction summary does not override human tail or trigger tail-exchange."""
    # Case 1: negative markers inside compact_summary must not override human positive tail.
    msgs_verdict = [
        Message(role="user", text="почини баг"),
        Message(role="assistant", text="Готово."),
        Message(role="user", text="всё работает, спасибо"),
        Message(
            role="user",
            text="Summary:\n1. не работает, опять ошибка",
            extra={"semantics": {"origin": "agent_runtime", "kind": "compact_summary"}},
        ),
        Message(role="assistant", text="Продолжаю по сводке."),
    ]
    out_verdict = session_outcome(msgs_verdict, AgentName.ZCODE)
    assert out_verdict["status"] == "success"
    assert out_verdict["user_verdict"] == "positive"

    # Case 2: scope-question inside compact_summary must not trigger _detect_tail_exchange.
    msgs_exchange = [
        Message(role="user", text="сделай задачу"),
        Message(role="assistant", text="Сделано."),
        Message(role="user", text="всё работает, спасибо"),
        Message(
            role="user",
            text="Все ли задачи выполнены?",
            extra={"semantics": {"origin": "agent_runtime", "kind": "compact_summary"}},
        ),
        Message(role="assistant", text="Не все задачи выполнены, осталось исправить ошибку."),
    ]
    out_exchange = session_outcome(msgs_exchange, AgentName.ZCODE)
    assert out_exchange["status"] == "success"
    assert not any("tail-exchange" in s for s in out_exchange["signals"])


@pytest.mark.parametrize(
    "mode",
    ["cli_flag", "env_var", "marker_file"],
)
def test_agent_configs_mcp_optout_preserves_configs_and_installs_pi(
    tmp_path: Path, mode: str
) -> None:
    """Test C1: all 3 MCP opt-out methods skip 4 MCP configs and still install Pi skill."""
    home = tmp_path / f"home_{mode}"
    home.mkdir(parents=True)
    snapshots = _create_agent_configs(home)

    env = dict(os.environ)
    env["HOME"] = str(home)
    env.pop("AI_R_SKIP_MCP", None)
    args = ["bash", str(REPO_ROOT / "install" / "agent-configs.sh")]

    if mode == "cli_flag":
        args.append("--no-mcp")
    elif mode == "env_var":
        env["AI_R_SKIP_MCP"] = "1"
    elif mode == "marker_file":
        marker = home / ".config" / "ai-r" / "no-mcp"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("", encoding="utf-8")

    proc = subprocess.run(
        args,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    for cfg_path, original in snapshots.items():
        assert cfg_path.read_text(encoding="utf-8") == original
        assert "ai-r" not in cfg_path.read_text(encoding="utf-8")

    assert not list(home.rglob("*.bak.*"))

    pi_skill = home / ".agents" / "skills" / "ai-r" / "SKILL.md"
    assert pi_skill.is_file()


@pytest.mark.parametrize(
    "cli_args",
    [
        ["user", "--no-mcp"],
        ["--no-mcp"],
        ["--no-mcp", "user"],
    ],
)
def test_install_sh_dry_run_accepts_no_mcp_in_any_position(
    tmp_path: Path, cli_args: list[str]
) -> None:
    """Test C2: install.sh accepts --no-mcp standalone or with mode in DRY_RUN=1."""
    home = tmp_path / "home_install"
    home.mkdir(parents=True)
    snapshots = _create_agent_configs(home)

    env = dict(os.environ)
    env["HOME"] = str(home)
    env["DRY_RUN"] = "1"

    proc = subprocess.run(
        ["bash", str(REPO_ROOT / "install.sh"), *cli_args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "agent-configs.sh --no-mcp" in proc.stdout

    for cfg_path, original in snapshots.items():
        assert cfg_path.read_text(encoding="utf-8") == original
    assert not list(home.rglob("*.bak.*"))


@pytest.mark.parametrize("existing", [False, True])
def test_codex177_installer_config(tmp_path: Path, existing: bool) -> None:
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    original = 'model = "example"\n'
    if existing:
        original += '[mcp_servers.ai-r]\ncommand = "custom"\nenabled = false\n'
    config.write_text(original)
    env = dict(os.environ, HOME=str(tmp_path), AI_R_SKIP_MCP="0", AI_R_CMD="ai-r-mcp")
    subprocess.run(
        ["bash", str(REPO_ROOT / "install" / "agent-configs.sh")],
        env=env, capture_output=True, check=True,
    )
    installed = config.read_text()
    if existing:
        assert installed == original
    else:
        assert installed.startswith(original)
        assert tomllib.loads(installed)["mcp_servers"]["ai-r"] == {"command": "ai-r-mcp", "args": []}
