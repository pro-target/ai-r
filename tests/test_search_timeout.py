"""Bound the whole search, even if opening one source blocks indefinitely."""
import errno
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from ai_r import mcp_server


def _cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "ai_r.cli", "search", *args],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        capture_output=True, text=True, timeout=10,
    )


def test_timeout_cli(tmp_sessions_dir):
    result = _cli("needle", "--agent", "claude", "--json", "--timeout", "0.00001")
    assert result.returncode == 124
    assert not result.stdout
    assert json.loads(result.stderr)["error"] == "timeout"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires a FIFO")
def test_blocked_source_is_stopped(tmp_sessions_dir):
    # ZCode reads each subagent's metadata. With no writer this open blocks.
    path = tmp_sessions_dir / ".zcode/cli/agents/sess_test/agent_child/metadata.json"
    path.parent.mkdir(parents=True)
    os.mkfifo(path)
    result = mcp_server.search_sessions("needle", agent="zcode", timeout_seconds=2)
    assert result["error"] == "timeout"
    assert "results" not in result
    with pytest.raises(OSError) as exc:
        os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    assert exc.value.errno == errno.ENXIO
    path.unlink()
    assert mcp_server.search_sessions("needle", agent="zcode", timeout_seconds=5)["count"] == 0


@pytest.mark.parametrize("timeout", [0, -2, float("nan"), float("inf"), True, 86401])
def test_bad_timeout(timeout):
    assert mcp_server.search_sessions("x", timeout_seconds=timeout)["error"] == "invalid_argument"


def test_timed_search_preserves_results(fake_claude_session):
    args = dict(query="hello", agent="claude", scope="all", sort="date", limit=1)
    normal = mcp_server.search_sessions(**args)
    assert normal["count"] == 1
    assert mcp_server.search_sessions(**args, timeout_seconds=5) == normal


def test_cli_default_and_error_contract(fake_claude_session):
    result = _cli("hello", "--agent", "claude", "--scope", "all", "--json")
    assert result.returncode == 0
    assert len(json.loads(result.stdout)) == 1
    assert _cli("hello", "--timeout", "nan").returncode == 1


def test_mcp_dispatch_has_default_budget(monkeypatch):
    import asyncio
    seen = []

    def observe(*args, **kwargs):
        seen.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired("search", kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", observe)
    reply = asyncio.run(mcp_server.mcp.call_tool("search_sessions", {"query": "needle"}))
    assert json.loads(reply.content[0].text)["error"] == "timeout"
    assert seen == [120]


def test_worker_failure_never_retries_in_parent(monkeypatch):
    calls = []

    def fail(*args, **kwargs):
        calls.append(1)
        raise OSError("launch failed")

    monkeypatch.setattr(subprocess, "run", fail)
    result = mcp_server.search_sessions("needle", timeout_seconds=1)
    assert result["error"] == "search_failed"
    assert calls == [1]
