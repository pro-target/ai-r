"""Hermetic TDD tests for T-69b: PP session fixes, T-54 CLI parity & Antigravity D6."""

from __future__ import annotations

import contextlib
import io
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ai_r import cli as cli_module
from ai_r import mcp_server as m
from ai_r.events import detect_current, query as query_core
from ai_r.incidents import incidents as incidents_core
from ai_r.network import network as network_core
from ai_r.outcome import session_outcome
from ai_r.parsers import AgentName, Session
from ai_r.parsers import _common as _pc
from ai_r.parsers import antigravity
from ai_r.quotes import quotes as quotes_core
from ai_r.session import detect_session_candidates, detect_session_id


_SECRET = "ghp_" + "0abcdefghijklmnopqrstuvwxyz0123456789"
_REDACTED = "[REDACTED_GITHUB_TOKEN]"

_ENV_KEYS = (
    "AI_R_HOME",
    "AI_R_SESSION_IDENTITY_DIR",
    "AI_R_FLAG_STALE_SEC",
    "AI_SESSION_ID",
    "AI_SESSION_OUTPUT",
    "AGENT_NAME",
    "AI_AGENT",
    "CODING_AGENT",
    "CLAUDECODE",
    "OPENCODE",
    "CODEX_HOME",
    "ZCODE_APP_VERSION",
    "IS_SUBAGENT",
    "ZCODE_SUBAGENT",
    "CLAUDE_CODE_SUBAGENT",
    "CLAUDE_AGENT_TYPE",
    "CLAUDE_SUBAGENT",
    "OPENCODE_DB",
)


def _run_inproc(
    argv: list[str], env: dict[str, str] | None = None
) -> tuple[int, str, str]:
    """Run ``cli.main(argv)`` in-process; return ``(rc, stdout, stderr)``."""
    saved = {k: os.environ.get(k) for k in _ENV_KEYS}
    try:
        for k in _ENV_KEYS:
            os.environ.pop(k, None)
        if env:
            os.environ.update(env)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli_module.main(argv)
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
        return rc, out.getvalue(), err.getvalue()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records),
        encoding="utf-8",
    )


def _write_claude_proj_session(
    home: Path,
    uuid: str,
    *,
    cwd: str,
    ts: str,
    title: str = "task",
    records: list[dict[str, Any]] | None = None,
) -> Path:
    proj_slug = cwd.replace("/", "-")
    path = home / ".claude" / "projects" / proj_slug / f"{uuid}.jsonl"
    if records is None:
        records = [
            {
                "type": "user",
                "cwd": cwd,
                "message": {"role": "user", "content": title},
                "timestamp": ts,
                "sessionId": uuid,
            },
            {
                "type": "assistant",
                "cwd": cwd,
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "done"}],
                },
                "timestamp": ts,
                "sessionId": uuid,
            },
        ]
    _write_jsonl(path, records)
    return path


# ---------------------------------------------------------------------------
# 1. project_dir in `ai-r list --json` + `--project` filter
# ---------------------------------------------------------------------------


def test_list_json_includes_project_dir_and_filters_by_path_and_substr(
    tmp_sessions_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_sessions_dir
    monkeypatch.setenv("HOME", str(fake_home))
    _write_claude_proj_session(
        fake_home,
        "cl-pp-main",
        cwd="/dev/pp",
        ts="2026-08-01T10:00:00Z",
        title="pp main",
    )
    _write_claude_proj_session(
        fake_home,
        "cl-pp-sub",
        cwd="/dev/pp/sub",
        ts="2026-08-01T11:00:00Z",
        title="pp sub",
    )
    _write_claude_proj_session(
        fake_home,
        "cl-pp2",
        cwd="/dev/pp2",
        ts="2026-08-01T12:00:00Z",
        title="pp2 newer",
    )
    _write_claude_proj_session(
        fake_home,
        "cl-tilde",
        cwd=str(fake_home / "work" / "AlphaRepo"),
        ts="2026-08-01T09:00:00Z",
        title="tilde repo",
    )

    rc, out, err = _run_inproc(
        ["list", "--agent", "claude", "--json"],
        env={"AI_R_HOME": str(fake_home)},
    )
    assert rc == 0, err
    rows = json.loads(out)
    by_id = {r["uuid"]: r for r in rows}
    assert by_id["cl-pp-main"]["project_dir"] == "/dev/pp"
    assert by_id["cl-pp-sub"]["project_dir"] == "/dev/pp/sub"
    assert by_id["cl-pp2"]["project_dir"] == "/dev/pp2"

    # Path filter `/dev/pp` uses project_dir_matches (boundary-aware: != /dev/pp2)
    # and runs BEFORE --limit 1 (even though cl-pp2 is newest!).
    rc, out, err = _run_inproc(
        ["list", "--agent", "claude", "--project", "/dev/pp", "--limit", "1", "--json"],
        env={"AI_R_HOME": str(fake_home)},
    )
    assert rc == 0, err
    filtered = json.loads(out)
    assert [r["uuid"] for r in filtered] == ["cl-pp-sub"]

    # Tilde path filter ~/work/AlphaRepo expands ~ cleanly.
    rc, out, err = _run_inproc(
        ["list", "--agent", "claude", "--project", "~/work/AlphaRepo", "--json"],
        env={"AI_R_HOME": str(fake_home)},
    )
    assert rc == 0, err
    assert [r["uuid"] for r in json.loads(out)] == ["cl-tilde"]

    # Non-path filter uses case-insensitive substring.
    rc, out, err = _run_inproc(
        ["list", "--agent", "claude", "--project", "ALPHAREPO", "--json"],
        env={"AI_R_HOME": str(fake_home)},
    )
    assert rc == 0, err
    assert [r["uuid"] for r in json.loads(out)] == ["cl-tilde"]

    # Blank --project fails loud.
    rc, _out, err = _run_inproc(
        ["list", "--agent", "claude", "--project", "   "],
        env={"AI_R_HOME": str(fake_home)},
    )
    assert rc != 0
    assert "ai-r:" in err


# ---------------------------------------------------------------------------
# 2. Parallel multi-agent list_sessions + lazy claude_agents_pid_index
# ---------------------------------------------------------------------------


def test_mcp_list_sessions_parallel_and_skips_pid_index_when_no_claude_survives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = getattr(_pc, "_agent_sessions_cache", None)
    if cache is not None:
        cache.clear()

    pid_calls = {"n": 0}

    def fake_pid_index():
        pid_calls["n"] += 1
        return {}

    monkeypatch.setattr(m, "claude_agents_pid_index", fake_pid_index)

    # Barrier across 2 agents proves parser polling runs in parallel.
    barrier = threading.Barrier(2, timeout=5)
    t1 = datetime(2026, 8, 2, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 8, 2, 11, 0, tzinfo=timezone.utc)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (t2 + timedelta(minutes=1)).astimezone(tz)

    monkeypatch.setattr(m, "datetime", FixedClock)

    def _make_fake_parser(
        agent: AgentName,
        root: Path,
        sessions: list[Session],
        wait_barrier: bool = False,
    ) -> Any:
        root.mkdir(parents=True, exist_ok=True)
        (root / "dummy.jsonl").write_text("{}\n", encoding="utf-8")

        def list_fn(base_dir=None):
            if wait_barrier:
                barrier.wait()
            return list(sessions)

        return SimpleNamespace(
            list_sessions=list_fn,
            source_roots=lambda base_dir=None: [str(root)],
        )

    claude_sess = Session(
        uuid="cl-other",
        agent=AgentName.CLAUDE,
        title="claude other",
        date=t2,
        path=str(tmp_path / "cl" / "dummy.jsonl"),
        message_count=2,
        project_dir="/dev/other",
    )
    codex_sess = Session(
        uuid="cx-target",
        agent=AgentName.CODEX,
        title="codex target",
        date=t1,
        path=str(tmp_path / "cx" / "dummy.jsonl"),
        message_count=2,
        project_dir="/dev/pp",
    )
    zcode_sess = Session(
        uuid="zc-target",
        agent=AgentName.ZCODE,
        title="zcode target",
        date=t2,
        path=str(tmp_path / "zc" / "dummy.jsonl"),
        message_count=2,
        project_dir="/dev/pp",
    )

    monkeypatch.setitem(
        m._PARSERS,
        AgentName.CLAUDE,
        _make_fake_parser(AgentName.CLAUDE, tmp_path / "cl", [claude_sess], wait_barrier=True),
    )
    monkeypatch.setitem(
        m._PARSERS,
        AgentName.CODEX,
        _make_fake_parser(AgentName.CODEX, tmp_path / "cx", [codex_sess], wait_barrier=True),
    )
    monkeypatch.setitem(
        m._PARSERS,
        AgentName.ZCODE,
        _make_fake_parser(AgentName.ZCODE, tmp_path / "zc", [zcode_sess]),
    )
    for other_agent in (AgentName.OPENCODE, AgentName.ANTIGRAVITY, AgentName.PI):
        monkeypatch.setitem(
            m._PARSERS,
            other_agent,
            _make_fake_parser(other_agent, tmp_path / other_agent.value.lower(), []),
        )

    # First call: project_dir="/dev/pp" eliminates Claude → pid_index MUST NOT run.
    res = m.list_sessions(project_dir="/dev/pp")
    assert [s["uuid"] for s in res["sessions"]] == ["zc-target", "cx-target"]
    assert [s["age_sec"] for s in res["sessions"]] == [60, 3660]
    assert pid_calls["n"] == 0

    # Second call: warm cache returns identical result, still 0 pid calls.
    res2 = m.list_sessions(project_dir="/dev/pp")
    assert res2 == res
    assert pid_calls["n"] == 0

    # Third call: project_dir="/dev/other" keeps Claude → pid_index runs once.
    res3 = m.list_sessions(project_dir="/dev/other")
    assert [s["uuid"] for s in res3["sessions"]] == ["cl-other"]
    assert pid_calls["n"] == 1


# ---------------------------------------------------------------------------
# 3. ZCode subagent detect-session not shadowed by parent ts_file:zcode
# ---------------------------------------------------------------------------


def _write_zcode_rollout(
    home: Path,
    sid: str,
    ts: datetime,
    *,
    parent_sid: str | None = None,
) -> Path:
    rollout_dir = home / ".zcode" / "cli" / "rollout"
    rollout_dir.mkdir(parents=True, exist_ok=True)
    path = rollout_dir / f"model-io-{sid}.jsonl"
    iso_ts = ts.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    rec = {
        "type": "model_io",
        "querySource": "subagent" if parent_sid or "subagent_agent_" in sid else "main_turn",
        "sessionId": sid,
        "request": {
            "messages": [{"role": "user", "content": "hello"}],
            "messagesKind": "full",
            "messageCount": 1,
        },
        "completedAt": iso_ts,
        "response": {"text": "ok"},
    }
    path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    if parent_sid and sid.startswith("sess_subagent_agent_"):
        child_dir_name = sid[len("sess_subagent_"):]
        meta_path = (
            home / ".zcode" / "cli" / "agents" / parent_sid / child_dir_name / "metadata.json"
        )
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(
            json.dumps({"parentSessionId": parent_sid, "childSessionId": sid}),
            encoding="utf-8",
        )
    return path


def _clean_detect_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "AI_SESSION_ID",
        "CLAUDE_CODE_SESSION_ID",
        "CODEX_THREAD_ID",
        "OPENCODE_SESSION_ID",
        "AGENT_NAME",
        "AI_AGENT",
        "CODING_AGENT",
        "CODEX_HOME",
        "CLAUDECODE",
        "OPENCODE",
        "ZCODE_APP_VERSION",
        "IS_SUBAGENT",
        "ZCODE_SUBAGENT",
        "CLAUDE_AGENT_TYPE",
        "AI_SESSION_OUTPUT",
    ):
        monkeypatch.delenv(var, raising=False)


def test_zcode_subagent_not_shadowed_by_older_parent_flag(
    tmp_sessions_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_detect_env(monkeypatch)
    ident_dir = tmp_sessions_dir / "identity"
    zcode_ident = ident_dir / "zcode"
    zcode_ident.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AI_R_SESSION_IDENTITY_DIR", str(ident_dir))
    monkeypatch.setenv("ZCODE_APP_VERSION", "1.2.3")

    parent_sid = "sess_aaaa1111-2222-3333-4444-555555555555"
    child_sid = "sess_subagent_agent_bbbb1111-2222-3333-4444-555555555555"

    flag_path = zcode_ident / parent_sid
    flag_path.write_text(parent_sid, encoding="utf-8")
    now = datetime.now(timezone.utc)
    old_epoch = (now - timedelta(seconds=60)).timestamp()
    os.utime(flag_path, (old_epoch, old_epoch))

    _write_zcode_rollout(
        tmp_sessions_dir, parent_sid, now - timedelta(seconds=55)
    )
    _write_zcode_rollout(
        tmp_sessions_dir,
        child_sid,
        now - timedelta(seconds=5),
        parent_sid=parent_sid,
    )

    cands = detect_session_candidates()
    assert cands[0].session_id == child_sid
    assert detect_session_id() == child_sid
    assert detect_current()["session_id"] == child_sid


def test_zcode_subagent_env_marker_prefers_child_over_fresh_parent_flag(
    tmp_sessions_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_detect_env(monkeypatch)
    ident_dir = tmp_sessions_dir / "identity"
    zcode_ident = ident_dir / "zcode"
    zcode_ident.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AI_R_SESSION_IDENTITY_DIR", str(ident_dir))
    monkeypatch.setenv("ZCODE_APP_VERSION", "1.2.3")
    monkeypatch.setenv("IS_SUBAGENT", "1")

    parent_sid = "sess_cccc1111-2222-3333-4444-555555555555"
    child_sid = "sess_subagent_agent_dddd1111-2222-3333-4444-555555555555"

    flag_path = zcode_ident / parent_sid
    flag_path.write_text(parent_sid, encoding="utf-8")
    now = datetime.now(timezone.utc)
    _write_zcode_rollout(
        tmp_sessions_dir,
        child_sid,
        now,
        parent_sid=parent_sid,
    )

    cands = detect_session_candidates()
    assert cands[0].session_id == child_sid
    assert detect_session_id() == child_sid


def test_zcode_parent_fresher_than_old_child_stays_primary(
    tmp_sessions_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_detect_env(monkeypatch)
    ident_dir = tmp_sessions_dir / "identity"
    zcode_ident = ident_dir / "zcode"
    zcode_ident.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AI_R_SESSION_IDENTITY_DIR", str(ident_dir))
    monkeypatch.setenv("ZCODE_APP_VERSION", "1.2.3")

    parent_sid = "sess_eeee1111-2222-3333-4444-555555555555"
    child_sid = "sess_subagent_agent_ffff1111-2222-3333-4444-555555555555"

    flag_path = zcode_ident / parent_sid
    flag_path.write_text(parent_sid, encoding="utf-8")
    now = datetime.now(timezone.utc)
    _write_zcode_rollout(
        tmp_sessions_dir,
        child_sid,
        now - timedelta(seconds=120),
        parent_sid=parent_sid,
    )
    _write_zcode_rollout(tmp_sessions_dir, parent_sid, now - timedelta(seconds=5))

    cands = detect_session_candidates()
    assert cands[0].session_id == parent_sid
    assert cands[0].source == "ts_file:zcode"


# ---------------------------------------------------------------------------
# 4. `--tail N` in `ai-r read --messages`
# ---------------------------------------------------------------------------


def test_read_messages_tail_preserves_indices_and_full_tokens(
    tmp_sessions_dir: Path,
) -> None:
    uuid = "tail-claude-1"
    records = []
    for i in range(1, 7):
        role = "user" if i % 2 == 1 else "assistant"
        content: Any = f"msg-{i}" if role == "user" else [{"type": "text", "text": f"msg-{i}"}]
        records.append(
            {
                "type": role,
                "cwd": "/dev/pp",
                "message": {"role": role, "content": content},
                "timestamp": f"2026-08-01T10:0{i}:00Z",
                "sessionId": uuid,
            }
        )
    _write_claude_proj_session(tmp_sessions_dir, uuid, cwd="/dev/pp", ts="", records=records)

    rc_full, out_full, err_full = _run_inproc(
        ["read", "--agent", "claude", "--json", "--messages", "--with-tokens", uuid],
        env={"AI_R_HOME": str(tmp_sessions_dir)},
    )
    assert rc_full == 0, err_full
    full_payload = json.loads(out_full)

    rc_tail, out_tail, err_tail = _run_inproc(
        ["read", "--agent", "claude", "--messages", "--tail", "2", "--with-tokens", uuid],
        env={"AI_R_HOME": str(tmp_sessions_dir)},
    )
    assert rc_tail == 0, err_tail
    assert "--- [5] user ---" in out_tail
    assert "--- [6] assistant ---" in out_tail
    assert "--- [1]" not in out_tail
    assert "--- [4]" not in out_tail

    rc_tail_j, out_tail_j, err_tail_j = _run_inproc(
        ["read", "--agent", "claude", "--json", "--messages", "--tail", "2", "--with-tokens", uuid],
        env={"AI_R_HOME": str(tmp_sessions_dir)},
    )
    assert rc_tail_j == 0, err_tail_j
    tail_payload = json.loads(out_tail_j)
    assert tail_payload["message_count"] == 6
    assert [m_item["text"] for m_item in tail_payload["messages"]] == ["msg-5", "msg-6"]
    assert tail_payload["tokens"] == full_payload["tokens"]

    # Invalid --tail <= 0 fails loud
    for bad in ("0", "-2"):
        rc_bad, _o, err_bad = _run_inproc(
            ["read", "--agent", "claude", "--messages", "--tail", bad, uuid],
            env={"AI_R_HOME": str(tmp_sessions_dir)},
        )
        assert rc_bad != 0
        assert "ai-r:" in err_bad


# ---------------------------------------------------------------------------
# 5. Missing CLI subcommands T-54: query / plan / incidents / network / quotes
# ---------------------------------------------------------------------------


def test_t54_query_incidents_network_quotes_plan_cli_parity(
    tmp_sessions_dir: Path,
) -> None:
    uuid = "t54-claude-1"
    assistant_prose = (
        "Here is a very clear architectural summary of the new migration plan "
        "covering validation, caching, and CLI parity across modules."
    )
    records = [
        {
            "type": "user",
            "cwd": "/dev/pp",
            "message": {"role": "user", "content": f"start with {_SECRET}"},
            "timestamp": "2026-08-01T10:00:00Z",
            "sessionId": uuid,
        },
        {
            "type": "assistant",
            "cwd": "/dev/pp",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": assistant_prose},
                    {
                        "type": "tool_use",
                        "id": "tu_plan_1",
                        "name": "ExitPlanMode",
                        "input": {"plan": f"# Plan Title\n\n## Scope\nUse {_SECRET}"},
                    },
                ],
            },
            "timestamp": "2026-08-01T10:00:05Z",
            "sessionId": uuid,
        },
        {
            "type": "user",
            "cwd": "/dev/pp",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_plan_1",
                        "is_error": True,
                        "content": (
                            "The user doesn't want to proceed with this tool use. "
                            f"The tool use was rejected by the user.\n\nthe user said:\nfix {_SECRET} in Scope"
                        ),
                    }
                ],
            },
            "timestamp": "2026-08-01T10:00:10Z",
            "sessionId": uuid,
        },
        {
            "type": "assistant",
            "cwd": "/dev/pp",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tu_bash_1",
                        "name": "Bash",
                        "input": {"command": f"rm -rf /tmp/old && echo {_SECRET}"},
                    },
                    {
                        "type": "tool_use",
                        "id": "tu_web_1",
                        "name": "WebFetch",
                        "input": {"url": f"http://example.com/api?token={_SECRET}"},
                    },
                ],
            },
            "timestamp": "2026-08-01T10:00:15Z",
            "sessionId": uuid,
        },
        {
            "type": "user",
            "cwd": "/dev/pp",
            "message": {
                "role": "user",
                "content": (
                    f"{assistant_prose} — please also keep {_SECRET} out of logs."
                ),
            },
            "timestamp": "2026-08-01T10:00:20Z",
            "sessionId": uuid,
        },
    ]
    _write_claude_proj_session(
        tmp_sessions_dir, uuid, cwd="/dev/pp", ts="", records=records
    )
    env = {"AI_R_HOME": str(tmp_sessions_dir)}

    # --- query ---
    rc, out, err = _run_inproc(
        ["query", "--agent", "claude", "--session", uuid, "--type", "user_turn", "--json"],
        env=env,
    )
    assert rc == 0, err
    q_payload = json.loads(out)
    assert _SECRET not in out
    assert _REDACTED in out
    assert q_payload["events"] == query_core(
        agent="claude", session=uuid, type="user_turn", redact=True
    )

    rc, out_raw, err = _run_inproc(
        [
            "query", "--agent", "claude", "--session", uuid,
            "--type", "user_turn", "--json", "--no-redact",
        ],
        env=env,
    )
    assert rc == 0, err
    assert _SECRET in out_raw

    rc, _o, err = _run_inproc(["query", "--tool-kind", "bogus"], env=env)
    assert rc != 0
    assert "Traceback" not in err

    # --- plan ---
    rc, out, err = _run_inproc(["plan", uuid, "--agent", "claude", "--json"], env=env)
    assert rc == 0, err
    p_payload = json.loads(out)
    assert p_payload["count"] >= 1
    assert p_payload["feedback_count"] >= 1
    assert _SECRET not in out
    assert _REDACTED in out

    rc, out_raw, err = _run_inproc(
        ["plan", uuid, "--agent", "claude", "--json", "--no-redact"], env=env
    )
    assert rc == 0, err
    assert _SECRET in out_raw

    rc, out_nofb, err = _run_inproc(
        ["plan", uuid, "--agent", "claude", "--no-feedback", "--json"], env=env
    )
    assert rc == 0, err
    assert "feedback" not in json.loads(out_nofb)

    rc, _o, err = _run_inproc(["plan", uuid, "--rounds", "bogus"], env=env)
    assert rc != 0
    assert "Traceback" not in err

    # --- incidents ---
    rc, out, err = _run_inproc(
        ["incidents", "--agent", "claude", "--session", uuid, "--json"], env=env
    )
    assert rc == 0, err
    assert _SECRET not in out
    assert _REDACTED in out
    assert json.loads(out) == incidents_core(agent="claude", session=uuid, redact=True)

    rc, out_raw, err = _run_inproc(
        ["incidents", "--agent", "claude", "--session", uuid, "--json", "--no-redact"],
        env=env,
    )
    assert rc == 0, err
    assert _SECRET in out_raw

    rc, _o, err = _run_inproc(["incidents", "--category", "bogus"], env=env)
    assert rc != 0
    assert "Traceback" not in err

    # --- network ---
    rc, out, err = _run_inproc(
        ["network", "--agent", "claude", "--session", uuid, "--json"], env=env
    )
    assert rc == 0, err
    assert _SECRET not in out
    assert _REDACTED in out
    assert json.loads(out) == network_core(agent="claude", session=uuid, redact=True)

    rc, out_raw, err = _run_inproc(
        ["network", "--agent", "claude", "--session", uuid, "--json", "--no-redact"],
        env=env,
    )
    assert rc == 0, err
    assert _SECRET in out_raw

    rc, _o, err = _run_inproc(["network", "--kind", "bogus"], env=env)
    assert rc != 0
    assert "Traceback" not in err

    # --- quotes ---
    rc, out, err = _run_inproc(
        ["quotes", "--agent", "claude", "--session", uuid, "--json"], env=env
    )
    assert rc == 0, err
    assert _SECRET not in out
    assert _REDACTED in out
    assert json.loads(out) == quotes_core(agent="claude", session=uuid, redact=True)

    rc, out_raw, err = _run_inproc(
        ["quotes", "--agent", "claude", "--session", uuid, "--json", "--no-redact"],
        env=env,
    )
    assert rc == 0, err
    assert _SECRET in out_raw

    rc, _o, err = _run_inproc(["quotes", "--source-kind", "bogus"], env=env)
    assert rc != 0
    assert "Traceback" not in err


# ---------------------------------------------------------------------------
# 6. Antigravity D6 fixes: run_command nonzero exit is_error + <USER_REQUEST> origin="human"
# ---------------------------------------------------------------------------


def test_antigravity_d6_run_command_exit_code_and_human_user_request(
    tmp_sessions_dir: Path,
) -> None:
    uid = "ag-d6-1"
    transcript = (
        tmp_sessions_dir
        / ".gemini"
        / "antigravity"
        / "brain"
        / uid
        / ".system_generated"
        / "logs"
        / "transcript_full.jsonl"
    )
    records = [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-08-01T10:00:00Z",
            "content": "<USER_REQUEST>Почини проверку</USER_REQUEST>",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-08-01T10:00:05Z",
            "content": "Запускаю команды",
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": "false"}},
                {"name": "run_command", "args": {"CommandLine": "true"}},
            ],
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "RUN_COMMAND",
            "status": "DONE",
            "created_at": "2026-08-01T10:00:06Z",
            "content": "Command exited with code 1.\n\nCommand output:\nfail",
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "RUN_COMMAND",
            "status": "DONE",
            "created_at": "2026-08-01T10:00:07Z",
            "content": "Command exited with code 0.\n\nCommand output:\nok",
        },
        {
            "step_index": 4,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-08-01T10:00:10Z",
            "content": "<USER_REQUEST>Отлично, работает!</USER_REQUEST>",
        },
    ]
    _write_jsonl(transcript, records)

    msgs = antigravity.read_messages(uid)
    assert len(msgs) == 3
    assert msgs[0].extra.get("origin") == "human"
    assert msgs[2].extra.get("origin") == "human"
    assert msgs[1].tool_result[0]["is_error"] is True
    assert msgs[1].tool_result[1]["is_error"] is False

    # Outcome sees <USER_REQUEST>Отлично, работает!</USER_REQUEST> as human speech.
    out = session_outcome(msgs, AgentName.ANTIGRAVITY)
    assert out["user_verdict"] == "positive"
    assert out["status"] == "success"

    # Event layer exposes origin="human" on user_turn and is_error on bash calls.
    user_evs = query_core(agent="antigravity", session=uid, type="user_turn")
    assert len(user_evs) == 2
    assert all(ev.get("origin") == "human" for ev in user_evs)
    assert all({"origin": "human"} in ev["refs"] for ev in user_evs)

    bash_evs = query_core(agent="antigravity", session=uid, type="tool_call(bash)")
    assert len(bash_evs) == 2
    err_flags = [
        next(r["is_error"] for r in ev["refs"] if "is_error" in r)
        for ev in bash_evs
    ]
    assert err_flags == [True, False]


def test_antigravity_d6_mid_text_user_request_not_origin_human(
    tmp_sessions_dir: Path,
) -> None:
    """A quoted ``<USER_REQUEST>`` in the middle of text must NOT get ``origin='human'``."""
    uid = "ag-d6-mid"
    transcript = (
        tmp_sessions_dir
        / ".gemini"
        / "antigravity"
        / "brain"
        / uid
        / ".system_generated"
        / "logs"
        / "transcript_full.jsonl"
    )
    _write_jsonl(
        transcript,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-08-01T10:00:00Z",
                "content": (
                    "[System preamble] quoted example: "
                    "<USER_REQUEST>not a top-level request</USER_REQUEST>"
                ),
            }
        ],
    )
    msgs = antigravity.read_messages(uid)
    assert len(msgs) == 1
    assert "origin" not in msgs[0].extra

    user_evs = query_core(agent="antigravity", session=uid, type="user_turn")
    assert len(user_evs) == 1
    assert user_evs[0]["origin"] == "ambiguous"
    assert {"origin": "human"} not in user_evs[0]["refs"]


@pytest.mark.skipif(
    not all(hasattr(os, key) for key in ("O_NOFOLLOW", "O_NONBLOCK", "getuid")),
    reason="verified aliases require owner and symlink checks",
)
def test_list_project_relocation(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    monkeypatch.setenv("AI_R_HOME", str(fake_home))
    new = fake_home / "group" / "library"
    new.mkdir(parents=True)
    old = fake_home / "work" / "old-library"
    old.parent.mkdir()
    old.symlink_to(new, target_is_directory=True)
    other = fake_home / "work" / "old-library-tools"
    config = fake_home / ".config" / "ai-r" / "project-aliases.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({str(old): str(new)}))
    config.chmod(0o600)
    for uid, root in [("old-session", old / "retired-subdir"), ("new-session", new),
                      ("other-session", other)]:
        _write_claude_proj_session(fake_home, uid, cwd=str(root), ts="2026-08-01T09:00:00Z")

    def found(project):
        rc, stdout, stderr = _run_inproc(
            ["list", "--agent", "claude", "--project", str(project), "--all", "--json"],
            env={"AI_R_HOME": str(fake_home)},
        )
        assert rc == 0, stderr
        return {s["uuid"] for s in json.loads(stdout)}

    for root in (old, new):
        assert found(root) == {"old-session", "new-session"}
    assert found(old.parent) == {"old-session", "new-session", "other-session"}
    listed = m.list_sessions(agent="claude", project_dir=str(new))["sessions"]
    assert {s["uuid"]: s["project_dir"] for s in listed} == {
        "old-session": str(old / "retired-subdir"), "new-session": str(new),
    }
    for subset in (None, ["old-session", "new-session", "other-session"]):
        result = m.query(type="user_turn", agent="claude", project_dir=str(old), session=subset)
        assert {e["session_id"] for e in result["events"]} == {"old-session", "new-session"}
    assert found(new / "retired-subdir") == {"old-session"}
    assert found("OLD-LIBRARY") == {"old-session", "other-session"}
    assert found("library-tools") == {"other-session"}
    old.unlink()
    other.mkdir()
    old.symlink_to(other, target_is_directory=True)
    assert found(new) == {"new-session"}
    assert found(other) == {"other-session"}


@pytest.mark.skipif(
    not all(hasattr(os, key) for key in ("O_NOFOLLOW", "O_NONBLOCK", "getuid")),
    reason="verified aliases require owner and symlink checks",
)
def test_nested_project_relocation(tmp_path, monkeypatch):
    from ai_r.project_paths import project_matcher

    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    old, new, tools = (tmp_path / name for name in ("old", "new", "tools"))
    new.mkdir()
    tools.mkdir()
    old.symlink_to(new)
    (new / "tools").symlink_to(tools)
    config = tmp_path / ".config/ai-r/project-aliases.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({str(old / "tools"): str(tools), str(old): str(new)}))
    config.chmod(0o600)
    for root in (old, new):
        matches = project_matcher(str(root))
        assert matches(str(old / "tools/job"))
        assert matches(str(new / "tools/job"))
        assert matches(str(tools / "job"))
        assert not matches(str(tmp_path / "tools-extra/job"))
    assert project_matcher(str(new / "tools"))(str(old / "tools/job"))


def test_project_filter_unresolvable_home(monkeypatch):
    from ai_r.project_paths import project_matcher

    monkeypatch.setenv("AI_R_HOME", "~missing-user-for-test")
    assert project_matcher("/work/library")("/work/library/sub")


def test_project_filter_rejects_parent_traversal():
    from ai_r.project_paths import project_matcher

    assert not project_matcher("/work/library")("/work/library/../different")
    assert not project_matcher("/work/library/../different")("/work/library/../different")
