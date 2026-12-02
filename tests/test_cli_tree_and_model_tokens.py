"""Hermetic TDD tests for CLI tree/kind/noise parity, tokens_by_model,
Antigravity tail/subagent metadata, audit_brief(include_subagents),
and cold-scan speedups in zcode/claude.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ai_r import cli as cli_module
from ai_r import mcp_server as m
from ai_r.audit_brief import audit_brief
from ai_r.cli.shared import _format_session_detail, _session_to_dict
from ai_r.parsers import AgentName, Message, Session
from ai_r.parsers import _common as _pc
from ai_r.parsers import antigravity, claude, opencode, pi, zcode
from ai_r.tokens import session_tokens, tokens_by_model


_ENV_KEYS = (
    "AI_R_HOME",
    "OPENCODE_DB",
    "ZCODE_DB",
)


def _run_inproc(
    argv: list[str], env: dict[str, str] | None = None
) -> tuple[int, str, str]:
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


# ---------------------------------------------------------------------------
# 1. _session_to_dict & _format_session_detail
# ---------------------------------------------------------------------------


def test_session_to_dict_and_format_session_detail_include_tree_fields() -> None:
    dt = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    sub = Session(
        uuid="sub-1",
        agent=AgentName.CLAUDE,
        title="Sub task",
        date=dt,
        path="/tmp/sub-1.jsonl",
        message_count=4,
        parent_uuid="parent-1",
        kind="subagent",
        project_dir="/dev/proj",
        launch_surface="claude-cli",
        models=("claude-sonnet-4-6", "claude-haiku-4-5"),
        extra={"subagent_type": "explorer", "spawn_depth": 1},
    )
    d = _session_to_dict(sub)
    for k in (
        "uuid", "agent", "title", "date", "message_count",
        "resume_command", "project_dir",
        "kind", "parent_uuid", "subagent_type", "models",
        "launch_surface", "extra",
    ):
        assert k in d, f"missing key {k!r}"
    assert d["kind"] == "subagent"
    assert d["parent_uuid"] == "parent-1"
    assert d["subagent_type"] == "explorer"
    assert d["models"] == ["claude-sonnet-4-6", "claude-haiku-4-5"]
    assert d["launch_surface"] == "claude-cli"
    assert d["extra"] == {"subagent_type": "explorer", "spawn_depth": 1}

    detail = _format_session_detail(sub)
    assert "Kind:      subagent" in detail
    assert "Parent:    parent-1" in detail
    assert "Persona:   explorer" in detail
    assert "Models:    claude-sonnet-4-6, claude-haiku-4-5" in detail

    plain = Session(
        uuid="main-1",
        agent=AgentName.CODEX,
        title="Main",
        date=dt,
        path="/tmp/main-1.jsonl",
        message_count=1,
    )
    plain_dict = _session_to_dict(plain)
    assert plain_dict["kind"] == "agent"
    assert plain_dict["parent_uuid"] is None
    assert plain_dict["subagent_type"] is None
    assert plain_dict["models"] == []
    assert plain_dict["launch_surface"] is None
    assert plain_dict["extra"] == {}

    plain_detail = _format_session_detail(plain)
    assert "Kind:      agent" in plain_detail
    assert "Parent:" not in plain_detail
    assert "Persona:" not in plain_detail
    assert "Models:" not in plain_detail


# ---------------------------------------------------------------------------
# 2. list_cmd: --kind, --noise, concurrent ThreadPoolExecutor polling
# ---------------------------------------------------------------------------


def test_cli_list_kind_and_noise_filters(
    fake_zcode_db: Path, tmp_sessions_dir: Path
) -> None:
    env = {"AI_R_HOME": str(tmp_sessions_dir)}

    rc, out, err = _run_inproc(
        ["list", "--agent", "zcode", "--kind", "subagent", "--json"], env=env
    )
    assert rc == 0, err
    subs = json.loads(out)
    assert subs
    assert all(r["kind"] == "subagent" for r in subs)

    rc, out, err = _run_inproc(
        ["list", "--agent", "zcode", "--kind", "agent", "--json"], env=env
    )
    assert rc == 0, err
    agents = json.loads(out)
    assert agents
    assert all(r["kind"] == "agent" for r in agents)

    rc, out, err = _run_inproc(
        ["list", "--agent", "zcode", "--noise", "exclude", "--json"], env=env
    )
    assert rc == 0, err
    excl = json.loads(out)
    assert all(r["kind"] == "agent" and not r["parent_uuid"] for r in excl)

    rc, out, err = _run_inproc(
        ["list", "--agent", "zcode", "--noise", "only", "--json"], env=env
    )
    assert rc == 0, err
    only = json.loads(out)
    assert only
    assert all(r["kind"] == "subagent" or r["parent_uuid"] for r in only)


def test_cli_list_polls_multiple_agents_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ai_r.cli.commands import list_cmd

    _pc._agent_sessions_cache.clear()
    barrier = threading.Barrier(2, timeout=5)
    t1 = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 9, 1, 11, 0, tzinfo=timezone.utc)

    def _parser(
        agent: AgentName, root: Path, sess: list[Session], wait: bool = False
    ) -> Any:
        root.mkdir(parents=True, exist_ok=True)
        (root / "a.jsonl").write_text("{}\n", encoding="utf-8")

        def list_fn(base_dir=None):
            if wait:
                barrier.wait()
            return list(sess)

        return SimpleNamespace(
            list_sessions=list_fn,
            source_roots=lambda base_dir=None: [str(root)],
        )

    s_cl = Session(
        uuid="cl-conc-1", agent=AgentName.CLAUDE, title="c", date=t1,
        path=str(tmp_path / "cl" / "a.jsonl"), message_count=1,
    )
    s_cx = Session(
        uuid="cx-conc-1", agent=AgentName.CODEX, title="x", date=t2,
        path=str(tmp_path / "cx" / "a.jsonl"), message_count=1,
    )
    parsers = {
        AgentName.CLAUDE: _parser(AgentName.CLAUDE, tmp_path / "cl", [s_cl], wait=True),
        AgentName.CODEX: _parser(AgentName.CODEX, tmp_path / "cx", [s_cx], wait=True),
    }
    for ag in AgentName:
        if ag not in parsers:
            parsers[ag] = _parser(ag, tmp_path / ag.value.lower(), [])
    monkeypatch.setattr(list_cmd, "_PARSERS", parsers)

    rc, out, err = _run_inproc(["list", "--json"])
    assert rc == 0, err
    assert [r["uuid"] for r in json.loads(out)] == ["cx-conc-1", "cl-conc-1"]


# ---------------------------------------------------------------------------
# 3. tokens_by_model, claude, antigravity, read_cmd, mcp_server
# ---------------------------------------------------------------------------


def test_claude_read_token_usage_by_model_and_tokens_by_model(
    tmp_sessions_dir: Path,
) -> None:
    uid = "cl-model-tok-1"
    jsonl = tmp_sessions_dir / ".claude" / "projects" / "proj-m" / f"{uid}.jsonl"
    _write_jsonl(
        jsonl,
        [
            {
                "type": "user",
                "message": {"role": "user", "content": "hi"},
                "timestamp": "2026-09-01T10:00:00Z",
                "sessionId": uid,
            },
            # Streamed call 1 on sonnet (appears twice with same msg.id + requestId)
            {
                "type": "assistant",
                "requestId": "req-1",
                "message": {
                    "id": "msg-1",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "thinking", "thinking": "..."}],
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 20,
                        "cache_read_input_tokens": 50,
                        "cache_creation_input_tokens": 10,
                    },
                },
                "timestamp": "2026-09-01T10:00:01Z",
                "sessionId": uid,
            },
            {
                "type": "assistant",
                "requestId": "req-1",
                "message": {
                    "id": "msg-1",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": "part 1"}],
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 20,
                        "cache_read_input_tokens": 50,
                        "cache_creation_input_tokens": 10,
                    },
                },
                "timestamp": "2026-09-01T10:00:02Z",
                "sessionId": uid,
            },
            # Call 2 on haiku
            {
                "type": "assistant",
                "requestId": "req-2",
                "message": {
                    "id": "msg-2",
                    "role": "assistant",
                    "model": "claude-haiku-4-5",
                    "content": [{"type": "text", "text": "quick"}],
                    "usage": {
                        "input_tokens": 30,
                        "output_tokens": 15,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 5,
                    },
                },
                "timestamp": "2026-09-01T10:00:03Z",
                "sessionId": uid,
            },
            # Call 3 on sonnet again -> order of first appearance keeps sonnet first
            {
                "type": "assistant",
                "requestId": "req-3",
                "message": {
                    "id": "msg-3",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [{"type": "text", "text": "done"}],
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 5,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 0,
                    },
                },
                "timestamp": "2026-09-01T10:00:04Z",
                "sessionId": uid,
            },
            # Synthetic stub must be ignored
            {
                "type": "assistant",
                "requestId": "req-syn",
                "message": {
                    "id": "msg-syn",
                    "role": "assistant",
                    "model": "<synthetic>",
                    "content": [{"type": "text", "text": "err"}],
                    "usage": {"input_tokens": 999, "output_tokens": 1},
                },
                "timestamp": "2026-09-01T10:00:05Z",
                "sessionId": uid,
            },
        ],
    )

    by_model = claude.read_token_usage_by_model(uid)
    assert by_model is not None
    assert list(by_model.keys()) == ["claude-sonnet-4-6", "claude-haiku-4-5"]
    assert by_model["claude-sonnet-4-6"] == {
        "input": 110,
        "output": 25,
        "reasoning": None,
        "cache_read": 50,
        "cache_write": 10,
        "total": 195,
    }
    assert by_model["claude-haiku-4-5"] == {
        "input": 30,
        "output": 15,
        "reasoning": None,
        "cache_read": 0,
        "cache_write": 5,
        "total": 50,
    }

    sess = claude.read_session(uid)
    assert tokens_by_model(sess) == by_model

    # CLI read --with-tokens --json preserves component_tokens in `tokens`
    # AND adds `session_tokens` and `tokens_by_model`.
    rc, out, err = _run_inproc(
        ["read", "--agent", "claude", uid, "--with-tokens", "--json"],
        env={"AI_R_HOME": str(tmp_sessions_dir)},
    )
    assert rc == 0, err
    payload = json.loads(out)
    assert payload["tokens"]["source"] == "estimate"
    assert "user_turn" in payload["tokens"]
    assert payload["session_tokens"]["source"] == "exact"
    assert payload["tokens_by_model"] == by_model

    # Human output renders Exact usage by model:
    rc_h, out_h, err_h = _run_inproc(
        ["read", "--agent", "claude", uid, "--with-tokens"],
        env={"AI_R_HOME": str(tmp_sessions_dir)},
    )
    assert rc_h == 0, err_h
    assert "Exact usage by model:" in out_h
    assert "claude-sonnet-4-6" in out_h
    assert "claude-haiku-4-5" in out_h

    # MCP read_session(with_tokens=True) attaches tokens_by_model
    mcp_res = m.read_session(uid, agent="claude", with_tokens=True)
    assert mcp_res["tokens_by_model"] == by_model


def test_tokens_by_model_antigravity_opencode_pi_zcode_and_codex_none(
    tmp_sessions_dir: Path, fake_zcode_db: Path
) -> None:
    # 1. Antigravity PLANNER_RESPONSE records
    ag_uid = "ag-models-1"
    _write_jsonl(
        tmp_sessions_dir
        / ".gemini" / "antigravity" / "brain" / ag_uid
        / ".system_generated" / "logs" / "transcript_full.jsonl",
        [
            {
                "step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                "status": "DONE", "created_at": "2026-09-01T10:00:00Z", "content": "hi",
            },
            {
                "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "status": "DONE", "created_at": "2026-09-01T10:00:01Z",
                "model": "gemini-2.5-pro", "content": "step 1",
                "input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 300,
            },
            {
                "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "status": "DONE", "created_at": "2026-09-01T10:00:02Z",
                "model": "gemini-2.5-flash", "content": "step 2",
                "input_tokens": 40, "output_tokens": 10, "cache_read_tokens": 0,
            },
            {
                "step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "status": "DONE", "created_at": "2026-09-01T10:00:03Z",
                "model": "gemini-2.5-pro", "content": "step 3",
                "input_tokens": 50, "output_tokens": 5, "cache_read_tokens": 100,
            },
        ],
    )
    ag_sess = antigravity.read_session(ag_uid)
    ag_msgs = antigravity.read_messages(ag_uid)
    ag_by_model = tokens_by_model(ag_sess, messages=ag_msgs)
    assert ag_by_model is not None
    assert list(ag_by_model.keys()) == ["gemini-2.5-pro", "gemini-2.5-flash"]
    assert ag_by_model["gemini-2.5-pro"] == {
        "input": 150, "output": 25, "reasoning": 0,
        "cache_read": 400, "cache_write": 0, "total": 575,
    }
    assert ag_by_model["gemini-2.5-flash"] == {
        "input": 40, "output": 10, "reasoning": 0,
        "cache_read": 0, "cache_write": 0, "total": 50,
    }

    # 2. ZCode DB
    zc_sess = zcode.read_session("sess_test-zc-1", override=str(fake_zcode_db))
    zc_msgs = zcode.read_messages("sess_test-zc-1", override=str(fake_zcode_db))
    zc_by_model = tokens_by_model(zc_sess, messages=zc_msgs)
    assert zc_by_model == {
        "GLM-5.3": {
            "input": 150, "output": 30, "reasoning": 0,
            "cache_read": 40, "cache_write": 0, "total": 180,
        }
    }

    # 3. Pi
    pi_uid = "pi-models-1"
    _write_jsonl(
        tmp_sessions_dir
        / ".pi" / "agent" / "sessions" / "--tmp-p--"
        / f"2026-09-01T10-00-00-000Z_{pi_uid}.jsonl",
        [
            {"type": "session", "id": pi_uid, "timestamp": "2026-09-01T10:00:00Z", "cwd": "/tmp/p"},
            {
                "type": "message",
                "timestamp": "2026-09-01T10:00:01Z",
                "message": {
                    "role": "assistant", "model": "pi-model-a",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input": 10, "output": 5, "cacheRead": 2, "cacheWrite": 1},
                },
            },
        ],
    )
    pi_sess = pi.read_session(pi_uid)
    assert tokens_by_model(pi_sess) == {
        "pi-model-a": {
            "input": 10, "output": 5, "reasoning": None,
            "cache_read": 2, "cache_write": 1, "total": 18,
        }
    }

    # 3b. OpenCode DB
    oc_db = tmp_sessions_dir / "opencode-tok.db"
    oc_conn = sqlite3.connect(str(oc_db))
    oc_conn.executescript(
        """
        CREATE TABLE session (
            id TEXT PRIMARY KEY, parent_id TEXT, title TEXT,
            directory TEXT, time_created INTEGER, time_updated INTEGER
        );
        CREATE TABLE message (
            id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER,
            time_updated INTEGER, data TEXT
        );
        CREATE TABLE part (
            id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,
            time_created INTEGER, time_updated INTEGER, data TEXT
        );
        """
    )
    oc_conn.execute(
        "INSERT INTO session VALUES ('oc-m-1', NULL, 'OC Models', '/repo', 1000, 2000)"
    )
    oc_conn.execute(
        "INSERT INTO message VALUES ('om1', 'oc-m-1', 1001, 1001, ?)",
        (
            json.dumps(
                {
                    "role": "assistant",
                    "modelID": "big-pickle",
                    "tokens": {
                        "input": 20, "output": 10, "reasoning": 4,
                        "cache": {"read": 30, "write": 2},
                    },
                }
            ),
        ),
    )
    oc_conn.commit()
    oc_conn.close()
    oc_sess = opencode.read_session("oc-m-1", override=str(oc_db))
    oc_msgs = opencode.read_messages("oc-m-1", override=str(oc_db))
    assert tokens_by_model(oc_sess, messages=oc_msgs) == {
        "big-pickle": {
            "input": 20, "output": 10, "reasoning": 4,
            "cache_read": 30, "cache_write": 2, "total": 66,
        }
    }

    # 3c. Synthetic in-memory Message folding + session_tokens parity
    syn_sess = Session(
        uuid="syn-1", agent=AgentName.ANTIGRAVITY, title="syn",
        date=datetime(2026, 9, 1, tzinfo=timezone.utc),
        path="/nonexistent/syn-1", message_count=1,
    )
    syn_msgs = [
        Message(
            role="assistant", text="hi", model="m-x",
            tokens={
                "input": 12, "output": 8, "reasoning": None,
                "cache_read": 0, "cache_write": 0, "total": 20,
            },
        )
    ]
    assert tokens_by_model(syn_sess, messages=syn_msgs) == {
        "m-x": {
            "input": 12, "output": 8, "reasoning": None,
            "cache_read": 0, "cache_write": 0, "total": 20,
        }
    }
    assert session_tokens(zc_sess, messages=zc_msgs)["total"] == 180

    # 4. Codex -> no per-model exact tokens -> None (and omitted from CLI/MCP)
    cx_uid = "cx-no-model-tok"
    _write_jsonl(
        tmp_sessions_dir / ".codex" / "sessions" / "2026" / "09" / "01" / f"rollout-{cx_uid}.jsonl",
        [
            {
                "timestamp": "2026-09-01T10:00:00Z",
                "type": "session_meta",
                "payload": {"id": cx_uid, "cwd": "/tmp/c"},
            },
            {
                "timestamp": "2026-09-01T10:00:01Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "hello from codex user"},
            },
        ],
    )
    rc_cx, out_cx, err_cx = _run_inproc(
        ["read", "--agent", "codex", cx_uid, "--with-tokens", "--json"],
        env={"AI_R_HOME": str(tmp_sessions_dir)},
    )
    assert rc_cx == 0, err_cx
    cx_payload = json.loads(out_cx)
    assert "tokens_by_model" not in cx_payload
    assert "session_tokens" in cx_payload


def test_cli_read_subagent_rollup_includes_child_tokens(
    fake_zcode_db: Path, tmp_sessions_dir: Path
) -> None:
    rc, out, err = _run_inproc(
        [
            "read", "--agent", "zcode", "sess_test-zc-1",
            "--with-tokens", "--include-subagents", "--json",
        ],
        env={"AI_R_HOME": str(tmp_sessions_dir)},
    )
    assert rc == 0, err
    payload = json.loads(out)
    children = payload["subagent_rollup"]["children"]
    assert children
    for child in children:
        assert "tokens" in child
        assert set(child["tokens"]).issuperset({"total", "source"})


# ---------------------------------------------------------------------------
# 3b. Antigravity _scan_brain tail metadata + read_session subagent fallback
# ---------------------------------------------------------------------------


def test_antigravity_scan_brain_extra_tail_signals_and_read_session_subagent_index(
    tmp_sessions_dir: Path,
) -> None:
    brain_root = tmp_sessions_dir / ".gemini" / "antigravity" / "brain"

    # Case 1: completed with model_last & context_window_last
    uid_done = "ag-tail-done"
    _write_jsonl(
        brain_root / uid_done / ".system_generated" / "logs" / "transcript_full.jsonl",
        [
            {
                "step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                "status": "DONE", "created_at": "2026-09-01T10:00:00Z", "content": "q",
            },
            {
                "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "status": "DONE", "created_at": "2026-09-01T10:00:01Z",
                "model": "m-first", "content": "a",
                "input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 20,
            },
            {
                "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "status": "DONE", "created_at": "2026-09-01T10:00:02Z",
                "model": "m-last", "content": "b",
                "input_tokens": 25, "output_tokens": 10, "cache_read_tokens": 100,
            },
        ],
    )
    s_done = antigravity.read_session(uid_done)
    assert s_done.extra["model_last"] == "m-last"
    assert s_done.extra["context_window_last"] == 125
    assert s_done.extra["stop_reason"] == "completed"

    # Case 2: quota_exhausted (429 / resource_exhausted)
    uid_quota = "ag-tail-quota"
    _write_jsonl(
        brain_root / uid_quota / ".system_generated" / "logs" / "transcript_full.jsonl",
        [
            {
                "step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                "status": "DONE", "created_at": "2026-09-01T10:00:00Z", "content": "q",
            },
            {
                "step_index": 1, "source": "SYSTEM", "type": "ERROR_MESSAGE",
                "status": "ERROR", "created_at": "2026-09-01T10:00:01Z",
                "content": "RESOURCE_EXHAUSTED (code 429)",
            },
        ],
    )
    assert antigravity.read_session(uid_quota).extra["stop_reason"] == "quota_exhausted"

    # Case 3: generic error status
    uid_err = "ag-tail-err"
    _write_jsonl(
        brain_root / uid_err / ".system_generated" / "logs" / "transcript_full.jsonl",
        [
            {
                "step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                "status": "DONE", "created_at": "2026-09-01T10:00:00Z", "content": "q",
            },
            {
                "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "status": "INVALID", "created_at": "2026-09-01T10:00:01Z",
                "content": "failed",
            },
        ],
    )
    assert antigravity.read_session(uid_err).extra["stop_reason"] == "error"

    # Case 4: running (status RUNNING or unfinished tool_calls)
    uid_run = "ag-tail-run"
    _write_jsonl(
        brain_root / uid_run / ".system_generated" / "logs" / "transcript_full.jsonl",
        [
            {
                "step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                "status": "DONE", "created_at": "2026-09-01T10:00:00Z", "content": "q",
            },
            {
                "step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "status": "DONE", "created_at": "2026-09-01T10:00:01Z",
                "content": "running tool",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls"}}],
            },
        ],
    )
    assert antigravity.read_session(uid_run).extra["stop_reason"] == "running"

    # Case 5: no transcript records (markdown-only brain) -> no fabricated signals
    uid_md = "ag-md-only"
    (brain_root / uid_md).mkdir(parents=True, exist_ok=True)
    (brain_root / uid_md / "task.md").write_text("# Markdown Only\n", encoding="utf-8")
    s_md = antigravity.read_session(uid_md)
    assert "model_last" not in s_md.extra
    assert "context_window_last" not in s_md.extra
    assert "stop_reason" not in s_md.extra

    # Case 6: read_session resolves parent_uuid via subagents/*.json
    parent_uid = uid_done
    child_uid = "ag-child-sub-1"
    _write_jsonl(
        brain_root / child_uid / ".system_generated" / "logs" / "transcript_full.jsonl",
        [
            {
                "step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                "status": "DONE", "created_at": "2026-09-01T10:05:00Z", "content": "sub",
            },
        ],
    )
    sub_json = brain_root / parent_uid / ".system_generated" / "subagents" / f"{child_uid}.json"
    sub_json.parent.mkdir(parents=True, exist_ok=True)
    sub_json.write_text(
        json.dumps({"subagentDescriptor": {"typeName": "explorer", "role": "Explore code"}}),
        encoding="utf-8",
    )
    child_sess = antigravity.read_session(child_uid)
    assert child_sess.parent_uuid == parent_uid
    assert child_sess.kind == "subagent"
    assert child_sess.extra["subagent_type"] == "explorer"


# ---------------------------------------------------------------------------
# 4. audit_brief(include_subagents=...)
# ---------------------------------------------------------------------------


def test_audit_brief_include_subagents_and_back_compat(
    fake_zcode_db: Path, tmp_sessions_dir: Path
) -> None:
    base_a = audit_brief("sess_test-zc-1", agent="zcode")
    base_b = audit_brief("sess_test-zc-1", agent="zcode", include_subagents=False)
    assert "subagents" not in base_a
    assert json.dumps(base_a, ensure_ascii=False, default=str) == json.dumps(
        base_b, ensure_ascii=False, default=str
    )

    with_subs = audit_brief("sess_test-zc-1", agent="zcode", include_subagents=True)
    assert "subagents" in with_subs
    subs = with_subs["subagents"]
    assert subs["count"] == 2
    by_id = {c["uuid"]: c for c in subs["children"]}
    sub4 = by_id["sess_test-zc-4-sub"]
    assert sub4["agent"] == "zcode"
    assert sub4["subagent_type"] == "explorer"
    assert isinstance(sub4["title"], str)
    assert isinstance(sub4["models"], list)
    assert isinstance(sub4["message_count"], int)
    assert isinstance(sub4["tools_total"], int)
    assert isinstance(sub4["errors_count"], int)
    assert isinstance(sub4["files_edited"], list)
    assert set(sub4["tokens"]) == {"total", "source"}

    # used_chars equals exact serialized JSON length
    serialized = json.dumps(with_subs, ensure_ascii=False, default=str)
    assert with_subs["budget"]["used_chars"] == len(serialized)

    # CLI --include-subagents (markdown & json)
    rc_md, out_md, err_md = _run_inproc(
        ["audit-brief", "sess_test-zc-1", "--agent", "zcode", "--include-subagents"],
        env={"AI_R_HOME": str(tmp_sessions_dir)},
    )
    assert rc_md == 0, err_md
    assert "## Subagents (2)" in out_md
    assert "sess_test-zc-4-sub" in out_md

    rc_js, out_js, err_js = _run_inproc(
        [
            "audit-brief", "sess_test-zc-1", "--agent", "zcode",
            "--include-subagents", "--json",
        ],
        env={"AI_R_HOME": str(tmp_sessions_dir)},
    )
    assert rc_js == 0, err_js
    assert json.loads(out_js)["subagents"]["count"] == 2

    # MCP audit_brief forwards include_subagents and validates bool
    mcp_res = m.audit_brief("sess_test-zc-1", agent="zcode", include_subagents=True)
    assert mcp_res["subagents"]["count"] == 2
    bad = m.audit_brief("sess_test-zc-1", include_subagents="yes")  # type: ignore[arg-type]
    assert bad["error"] == "invalid_argument"


def test_audit_brief_ladder_drops_subagent_file_details_before_plan_bodies(
    tmp_sessions_dir: Path,
) -> None:
    proj = tmp_sessions_dir / ".claude" / "projects" / "proj-ab-ladder"
    parent_uid = "ab-parent-1"
    child_uid = "agent-ab-child-1"
    _write_jsonl(
        proj / f"{parent_uid}.jsonl",
        [
            {
                "type": "user", "sessionId": parent_uid,
                "message": {"role": "user", "content": "Coordinate"},
                "timestamp": "2026-09-01T10:00:00Z",
            },
            {
                "type": "assistant", "sessionId": parent_uid,
                "message": {
                    "role": "assistant",
                    "content": [{
                        "type": "tool_use", "id": "tu-p", "name": "ExitPlanMode",
                        "input": {"plan": "# Plan\n\n" + ("Detail line. " * 20)},
                    }],
                },
                "timestamp": "2026-09-01T10:00:05Z",
            },
        ],
    )
    _write_jsonl(
        proj / parent_uid / "subagents" / f"{child_uid}.jsonl",
        [
            {
                "type": "user", "sessionId": parent_uid, "isSidechain": True,
                "message": {"role": "user", "content": "Edit files"},
                "timestamp": "2026-09-01T10:00:10Z",
            },
            {
                "type": "assistant", "sessionId": parent_uid, "isSidechain": True,
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use", "id": f"e-{i}", "name": "Edit",
                            "input": {
                                "file_path": f"/repo/very/long/path/number_{i}/module.py",
                                "old_string": "a", "new_string": "b",
                            },
                        }
                        for i in range(10)
                    ],
                },
                "timestamp": "2026-09-01T10:00:15Z",
            },
        ],
    )

    full = audit_brief(parent_uid, agent="claude", budget_chars=0, include_subagents=True)
    # Cap at 8 edited files, sorted by edits/path
    assert len(full["subagents"]["children"][0]["files_edited"]) == 8

    # Tight budget that triggers subagent_file_details BEFORE plan_bodies
    # Full size minus small delta: plan body is > 260 chars, files_edited is ~400 chars
    plan_body_len = len(full["plans"]["tasks"][0]["body"])
    target_budget = full["budget"]["used_chars"] - 100
    tight = audit_brief(
        parent_uid, agent="claude", budget_chars=target_budget, include_subagents=True
    )
    assert "subagent_file_details" in tight["budget"]["dropped"]
    assert tight["subagents"]["children"][0]["files_edited"] is None
    assert tight["subagents"]["children"][0]["files_edited_dropped"] is True
    # plan_bodies was NOT dropped if dropping subagent_file_details sufficed
    if plan_body_len > 100:
        assert "plan_bodies" not in tight["budget"]["dropped"]


# ---------------------------------------------------------------------------
# 5. Cold scan speedups: zcode batch queries + claude os.scandir
# ---------------------------------------------------------------------------


def test_zcode_list_sessions_batch_handles_corrupt_json_and_sqlite_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "zcode.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE session (
            id TEXT PRIMARY KEY, parent_id TEXT, title TEXT,
            directory TEXT, time_created INTEGER, time_updated INTEGER
        );
        CREATE TABLE message (
            id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER,
            time_updated INTEGER, data TEXT, sequence INTEGER
        );
        """
    )
    conn.execute(
        "INSERT INTO session VALUES ('s1', NULL, 'First', '/repo', 1000, 2000)"
    )
    conn.execute(
        "INSERT INTO session VALUES ('s2', NULL, 'Corrupt', '/repo', 1000, 3000)"
    )
    conn.execute(
        "INSERT INTO session VALUES ('s3', NULL, 'Empty', '/repo', 1000, 1500)"
    )
    # s1: two assistant messages with distinct models
    conn.execute(
        "INSERT INTO message VALUES ('m1', 's1', 1001, 1001, ?, 0)",
        (json.dumps({"role": "assistant", "modelId": "model-a"}),),
    )
    conn.execute(
        "INSERT INTO message VALUES ('m2', 's1', 1002, 1002, ?, 1)",
        (json.dumps({"role": "assistant", "modelId": "model-b"}),),
    )
    conn.execute(
        "INSERT INTO message VALUES ('m3', 's1', 1003, 1003, ?, 2)",
        (json.dumps({"role": "assistant", "modelId": "model-a"}),),
    )
    # s2: one valid assistant message + one corrupted non-JSON row
    conn.execute(
        "INSERT INTO message VALUES ('m4', 's2', 1001, 1001, ?, 0)",
        (json.dumps({"role": "assistant", "modelId": "model-ok"}),),
    )
    conn.execute(
        "INSERT INTO message VALUES ('m5', 's2', 1002, 1002, '{not-json', 1)"
    )
    conn.commit()
    conn.close()

    sessions = {s.uuid: s for s in zcode.list_sessions(override=str(db_path))}
    assert sessions["s1"].message_count == 3
    assert sessions["s1"].models == ("model-a", "model-b")
    assert sessions["s2"].message_count == 2
    assert sessions["s2"].models == ("model-ok",)
    assert sessions["s3"].message_count == 0
    assert sessions["s3"].models == ()


def test_claude_scandir_skips_tool_results_and_handles_symlink_loops(
    tmp_sessions_dir: Path,
) -> None:
    proj = tmp_sessions_dir / ".claude" / "projects" / "-dev-proj"
    _write_jsonl(
        proj / "top-1.jsonl",
        [{
            "type": "user", "sessionId": "top-1",
            "message": {"role": "user", "content": "top"},
            "timestamp": "2026-09-01T10:00:00Z",
        }],
    )
    # Directory-form subagent
    _write_jsonl(
        proj / "top-1" / "subagents" / "agent-dir-1.jsonl",
        [{
            "type": "user", "sessionId": "top-1", "isSidechain": True,
            "message": {"role": "user", "content": "dir sub"},
            "timestamp": "2026-09-01T10:00:01Z",
        }],
    )
    # Flat-form subagent
    _write_jsonl(
        proj / "subagents" / "agent-flat-1.jsonl",
        [{
            "type": "user", "sessionId": "top-1", "isSidechain": True,
            "message": {"role": "user", "content": "flat sub"},
            "timestamp": "2026-09-01T10:00:02Z",
        }],
    )
    # Noise directories that MUST be skipped (even if they contain subagents/agent-*.jsonl)
    for ignored in ("tool-results", "file-history", ".git"):
        _write_jsonl(
            proj / "top-1" / ignored / "subagents" / f"agent-ignored-{ignored}.jsonl",
            [{
                "type": "user", "sessionId": "top-1", "isSidechain": True,
                "message": {"role": "user", "content": "should ignore"},
                "timestamp": "2026-09-01T10:00:03Z",
            }],
        )
    # Symlink loop inside project dir
    loop_link = proj / "top-1" / "loop"
    loop_link.symlink_to(proj)

    found = {s.uuid: s for s in claude.list_sessions()}
    assert "top-1" in found
    assert "agent-dir-1" in found
    assert "agent-flat-1" in found
    assert not any(k.startswith("agent-ignored-") for k in found)
