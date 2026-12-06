"""Hermetic tests for the 2026-12-06 W5-A changes:
1. Fast O(1)/glob/index locate() path + parallel fallback;
2. Antigravity @[Quote] extraction into conversation_quotes + quotes() filtering;
3. Compact tool_use argument summaries in `ai-r read --messages`.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from ai_r import locate as locate_mod
from ai_r.cli.main import main as cli_main
from ai_r.cli.shared import _format_session_detail, _messages_to_dicts
from ai_r.parsers import antigravity
from ai_r.parsers.models import AgentName, Message, Session
from ai_r.quotes import quotes


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False))
            fh.write("\n")


# ---------------------------------------------------------------------------
# 1. Instant locate() fast path
# ---------------------------------------------------------------------------


def test_locate_fast_path_skips_full_scan_for_antigravity_uuid(
    tmp_sessions_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uid = "11112222-3333-4444-8888-99990000aaaa"
    tpath = (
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
        tpath,
        [
            {
                "step_index": 1,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-06T10:00:00Z",
                "content": "<USER_REQUEST>\nFast locate target\n</USER_REQUEST>",
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-06T10:00:05Z",
                "content": "Done",
            },
        ],
    )

    def _boom(*_a, **_kw):
        raise AssertionError("cached_list_sessions must not run on fast ID hit")

    monkeypatch.setattr(locate_mod, "cached_list_sessions", _boom)

    res = locate_mod.locate(uid)
    assert res["count"] == 1
    assert res["matches"][0]["uuid"] == uid
    assert res["matches"][0]["agent"] == "antigravity"
    assert res["matches"][0]["match"] == "id"

    prefix_res = locate_mod.locate("11112222")
    assert prefix_res["count"] == 1
    assert prefix_res["matches"][0]["uuid"] == uid


def test_locate_fast_path_claude_codex_zcode_without_list_sessions(
    tmp_sessions_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Claude session
    cl_id = "aaaa0000-1111-4000-8000-000000000010"
    _write_jsonl(
        tmp_sessions_dir / ".claude" / "projects" / "proj-fast" / f"{cl_id}.jsonl",
        [
            {
                "type": "user",
                "message": {"role": "user", "content": "Claude fast test"},
                "timestamp": "2026-12-06T09:00:00Z",
                "sessionId": cl_id,
            }
        ],
    )
    # Codex rollout
    cx_id = "bbbb0000-2222-4000-8000-000000000020"
    _write_jsonl(
        tmp_sessions_dir
        / ".codex"
        / "sessions"
        / "2026"
        / "12"
        / "06"
        / f"rollout-2026-12-06T09-00-00-{cx_id}.jsonl",
        [
            {
                "timestamp": "2026-12-06T09:00:00Z",
                "type": "session_meta",
                "payload": {"id": cx_id, "cwd": "/tmp/p"},
            },
            {
                "timestamp": "2026-12-06T09:00:01Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Codex fast test"}],
                },
            },
        ],
    )
    # ZCode DB session with sess_ prefix
    zc_bare = "cccc0000-3333-4000-8000-000000000030"
    zc_id = f"sess_{zc_bare}"
    db_path = tmp_sessions_dir / ".zcode" / "cli" / "db" / "db.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, title TEXT, "
        "directory TEXT, time_created INTEGER, time_updated INTEGER)"
    )
    conn.execute(
        "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, "
        "time_created INTEGER, data TEXT)"
    )
    conn.execute(
        "INSERT INTO session VALUES (?, NULL, ?, ?, ?, ?)",
        (zc_id, "ZCode fast test", "/tmp/z", 1765000000000, 1765000000000),
    )
    conn.execute(
        "INSERT INTO message VALUES (?, ?, ?, ?)",
        ("m1", zc_id, 1765000000000, json.dumps({"role": "user", "text": "hi"})),
    )
    conn.commit()
    conn.close()

    def _boom(*_a, **_kw):
        raise AssertionError("cached_list_sessions must not run on fast ID hit")

    monkeypatch.setattr(locate_mod, "cached_list_sessions", _boom)

    assert locate_mod.locate(cl_id)["matches"][0]["agent"] == "claude"
    assert locate_mod.locate("bbbb0000")["matches"][0]["uuid"] == cx_id
    assert locate_mod.locate(zc_bare)["matches"][0]["uuid"] == zc_id
    assert locate_mod.locate(zc_id)["matches"][0]["uuid"] == zc_id


def test_locate_title_needle_falls_back_to_parallel_list_sessions(
    tmp_sessions_dir: Path,
) -> None:
    cl_id = "dddd0000-4444-4000-8000-000000000040"
    _write_jsonl(
        tmp_sessions_dir / ".claude" / "projects" / "proj-title" / f"{cl_id}.jsonl",
        [
            {
                "type": "user",
                "message": {"role": "user", "content": "Unique title needle xyz"},
                "timestamp": "2026-12-06T09:00:00Z",
                "sessionId": cl_id,
            }
        ],
    )
    res = locate_mod.locate("unique title needle xyz", agent="claude")
    assert res["count"] == 1
    assert res["matches"][0]["match"] == "title"
    assert res["matches"][0]["uuid"] == cl_id

    miss = locate_mod.locate("aaaa9999-missing-id", agent="claude")
    assert miss["count"] == 0
    assert "diagnostics" in miss


# ---------------------------------------------------------------------------
# 2. Antigravity @[Quote] -> conversation_quotes -> quotes()
# ---------------------------------------------------------------------------


def test_antigravity_extracts_single_and_multi_quotes(
    tmp_sessions_dir: Path,
) -> None:
    uid = "6cf0efb1-9635-4078-b316-eb268f41169b"
    tpath = (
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
        tpath,
        [
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-06T15:10:00Z",
                "content": "Ждёт твоего решения:\n1) Вариант А\n2) Вариант Б",
            },
            {
                "step_index": 2,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-06T15:12:35Z",
                "content": (
                    "<USER_REQUEST>\n\n@[Quote] все да\n"
                    "+Мы можем в дашборд вывести данные из wiki?\n\n"
                    "</USER_REQUEST>\n"
                    "<ADDITIONAL_METADATA>\n"
                    "The current local time is: 2026-12-06T15:12:35+07:00.\n\n"
                    "@[Quote] is a [Text Block]:\n"
                    "Ждёт твоего решения:\n"
                    "</ADDITIONAL_METADATA>"
                ),
            },
            {
                "step_index": 3,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-06T15:15:00Z",
                "content": (
                    "<USER_REQUEST>\n"
                    "Контекст:\n"
                    "@[Quote] первый комментарий\n"
                    "@[Quote] второй комментарий\n"
                    "</USER_REQUEST>\n"
                    "<ADDITIONAL_METADATA>\n"
                    "@[File] is a [File]:\n"
                    "/tmp/ignore_me.py\n"
                    "@[Quote] is a [Text Block]:\n"
                    "Первая цитата\n"
                    "строка 2\n"
                    "@[Quote] is a [Text Block]:\n"
                    "Вторая цитата\n"
                    "</ADDITIONAL_METADATA>"
                ),
            },
        ],
    )

    msgs = antigravity.read_messages(uid)
    assert msgs[1].extra["conversation_quotes"] == [
        {
            "text": "Ждёт твоего решения:",
            "comment": "все да\n+Мы можем в дашборд вывести данные из wiki?",
        }
    ]
    assert msgs[2].extra["conversation_quotes"] == [
        {
            "text": "Первая цитата\nстрока 2",
            "comment": "Контекст:\nпервый комментарий",
        },
        {
            "text": "Вторая цитата",
            "comment": "второй комментарий",
        },
    ]

    res = quotes(session=uid)
    assert res["count"] == 3
    assert res["by_source_kind"] == {"structured": 3}
    assert res["quotes"][0]["quote"] == "Ждёт твоего решения:"
    assert "все да" in res["quotes"][0]["comment"]
    assert res["quotes"][1]["quote"] == "Первая цитата\nстрока 2"
    assert res["quotes"][2]["quote"] == "Вторая цитата"
    assert res["quotes"][2]["comment"] == "второй комментарий"

    # source_kind filtering works for both structured and assistant
    assert quotes(session=uid, source_kind="structured")["count"] == 3
    assert quotes(session=uid, source_kind="assistant")["count"] == 0


def test_antigravity_long_structured_quote_not_reclassified_as_assistant(
    tmp_sessions_dir: Path,
) -> None:
    uid = "7cf0efb1-9635-4078-b316-eb268f41169c"
    long_asst = (
        "This assistant response contains more than forty characters of detailed "
        "instructions about migrating the token cache safely."
    )
    tpath = (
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
        tpath,
        [
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-06T15:10:00Z",
                "content": long_asst,
            },
            {
                "step_index": 2,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-06T15:12:00Z",
                "content": (
                    "<USER_REQUEST>\n@[Quote] ship this part\n</USER_REQUEST>\n"
                    "<ADDITIONAL_METADATA>\n"
                    f"@[Quote] is a [Text Block]:\n{long_asst}\n"
                    "</ADDITIONAL_METADATA>"
                ),
            },
        ],
    )
    assert quotes(session=uid, source_kind="structured")["count"] == 1
    assert quotes(session=uid, source_kind="assistant")["count"] == 0


# ---------------------------------------------------------------------------
# 3. Compact tool_use arguments in `read --messages`
# ---------------------------------------------------------------------------


def test_messages_to_dicts_and_format_detail_compact_tool_args() -> None:
    long_cmd = "pytest -q " + " ".join(f"tests/test_{i}.py" for i in range(20))
    msgs = [
        Message(
            role="assistant",
            text="Editing and testing",
            tool_use=(
                {
                    "name": "edit_file",
                    "input": json.dumps({"Path": "scripts/triage_idea.py", "Target": "a\nb"}),
                },
                {
                    "name": "run_command",
                    "input": json.dumps({"CommandLine": f"echo 1\n{long_cmd}"}),
                },
                {
                    "name": "search_grep",
                    "input": json.dumps({"query": "needle_term"}),
                },
                {
                    "name": "code_item",
                    "input": json.dumps({"TypeName": "SessionReader"}),
                },
            ),
        )
    ]
    dicts = _messages_to_dicts(msgs)
    assert dicts[0]["tool_use"] == [
        "edit_file",
        "run_command",
        "search_grep",
        "code_item",
    ]
    args = dicts[0]["tool_use_args"]
    assert args[0] == "edit_file(scripts/triage_idea.py)"
    assert args[1].startswith("run_command(echo 1 pytest -q ")
    assert args[1].endswith("...)")
    assert "\n" not in args[1]
    # Value inside (...) must be <= 80 chars
    inner_cmd = args[1][len("run_command(") : -1]
    assert len(inner_cmd) <= 80
    assert args[2] == "search_grep(needle_term)"
    assert args[3] == "code_item(SessionReader)"

    dummy = Session(
        uuid="cli-tools-demo",
        agent=AgentName.CLAUDE,
        title="Demo",
        date=antigravity._parse_ag_timestamp("2026-12-06T10:00:00Z"),
        path="/tmp/demo.jsonl",
        message_count=1,
    )
    rendered = _format_session_detail(dummy, messages=dicts)
    assert "[tool_use: edit_file, run_command, search_grep, code_item]" in rendered
    assert "[tool_use_args: edit_file(scripts/triage_idea.py), run_command(" in rendered


def test_cli_read_messages_surfaces_compact_args_and_redacts_secrets(
    tmp_sessions_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sid = "claude-read-args-1"
    secret = "sk-" + "ant-api03-1234567890abcdef1234567890"
    _write_jsonl(
        tmp_sessions_dir / ".claude" / "projects" / "proj-cli" / f"{sid}.jsonl",
        [
            {
                "type": "user",
                "message": {"role": "user", "content": "Patch and run"},
                "timestamp": "2026-12-06T10:00:00Z",
                "sessionId": sid,
            },
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Working"},
                        {
                            "type": "tool_use",
                            "name": "Edit",
                            "input": {"file_path": "scripts/triage_idea.py"},
                        },
                        {
                            "type": "tool_use",
                            "name": "Bash",
                            "input": {"command": f"curl -H 'Bearer {secret}' https://x"},
                        },
                    ],
                },
                "timestamp": "2026-12-06T10:00:05Z",
                "sessionId": sid,
            },
        ],
    )
    rc = cli_main(["read", "--agent", "claude", sid, "--messages"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[tool_use: Edit, Bash]" in out
    assert "Edit(scripts/triage_idea.py)" in out
    assert secret not in out
    assert "[REDACTED_" in out

    rc_json = cli_main(["read", "--agent", "claude", sid, "--messages", "--json"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    asst = payload["messages"][1]
    assert asst["tool_use"] == ["Edit", "Bash"]
    assert asst["tool_use_args"][0] == "Edit(scripts/triage_idea.py)"
    assert secret not in json.dumps(payload)


def test_compact_tool_arg_redacts_secret_straddling_80_char_boundary() -> None:
    secret = "sk-" + "ant-api03-1234567890abcdef1234567890"
    # Place the secret starting around index 68 so [:77] would otherwise slice
    # right through "sk-ant-api0" and evade the 16-char ANTHROPIC_KEY pattern.
    padding = "x" * 58
    cmd = f"curl -H {padding} {secret}"
    assert len(cmd[:77]) < 68 + len(secret)
    dicts = _messages_to_dicts(
        [
            Message(
                role="assistant",
                text="Running",
                tool_use=({"name": "Bash", "input": json.dumps({"command": cmd})},),
            )
        ]
    )
    arg_label = dicts[0]["tool_use_args"][0]
    assert "sk-ant-" not in arg_label
    assert "[REDACTED_" in arg_label
