"""Tests for the Codex session parser."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from ai_r.parsers import AgentName, codex
from ai_r.parsers.codex import (
    _extract_text_from_parts,
    _is_system_noise,
    _is_valid_uuid,
    _parse_iso_timestamp,
    _scan_file,
)


def test_list_sessions_real(real_codex_dir: Path) -> None:
    sessions = codex.list_sessions(base_dir=str(real_codex_dir))
    assert sessions, "expected at least one Codex session on this host"
    for s in sessions[:3]:
        assert s.agent is AgentName.CODEX
        assert s.title
        assert "rollout-" in s.path
    # Most-recent first.
    dates = [s.date for s in sessions]
    assert dates == sorted(dates, reverse=True)


def test_list_sessions_synthetic(fake_codex_session: Path, tmp_sessions_dir: Path) -> None:
    base = str(tmp_sessions_dir / ".codex" / "sessions")
    sessions = codex.list_sessions(base_dir=base)
    assert len(sessions) == 1
    s = sessions[0]
    assert s.uuid == "test-codex-1"
    assert s.agent is AgentName.CODEX
    assert s.title == "Roll out please"  # first user message becomes title
    assert s.message_count == 2  # 1 user + 1 assistant (system noise ignored)
    assert s.extra.get("cwd") == "/tmp/work"


def test_list_orders_sessions_by_work_after_settings_change(tmp_path):
    def append(sid, hour, kind, payload):
        row = {"timestamp": f"2026-12-17T{hour:02}:00:00Z", "type": kind, "payload": payload}
        with (tmp_path / f"rollout-{sid}.jsonl").open("a") as stream:
            stream.write(json.dumps(row) + "\n")

    for sid, hour in (("old", 10), ("recent", 11)):
        append(sid, 9, "session_meta", {"id": sid})
        append(sid, hour, "event_msg", {"type": "task_complete"})
    append("old", 12, "event_msg", {"type": "thread_settings_applied"})

    def listed():
        return [(s.uuid, s.date.hour) for s in codex.list_sessions(str(tmp_path))]

    assert listed() == [("recent", 11), ("old", 10)]
    append("old", 13, "response_item", _user_record("Continue")["payload"])
    assert listed() == [("old", 13), ("recent", 11)]


def test_parse_message(fake_codex_session: Path, tmp_sessions_dir: Path) -> None:
    base = str(tmp_sessions_dir / ".codex" / "sessions")
    s = codex.read_session("test-codex-1", base_dir=base)
    assert s.title == "Roll out please"
    assert s.message_count == 2
    assert s.uuid == "test-codex-1"


def test_extract_uuid_from_filename(fake_codex_session: Path) -> None:
    """The filename embeds the uuid — verify the regex extracts it."""
    name = fake_codex_session.name  # rollout-2026-06-14T10-00-00-test-codex-1.jsonl
    m = re.search(r"rollout-\d{4}-\d{2}-\d{2}T[\d-]+-(.+)\.jsonl$", name)
    assert m is not None
    assert m.group(1) == "test-codex-1"


def test_list_sessions_dedupes_same_uuid(tmp_sessions_dir: Path) -> None:
    base = tmp_sessions_dir / ".codex" / "sessions" / "2026" / "06" / "14"
    base.mkdir(parents=True, exist_ok=True)
    payload = {
        "timestamp": "2026-06-14T10:00:00Z",
        "type": "session_meta",
        "payload": {"id": "dup", "timestamp": "2026-06-14T10:00:00Z"},
    }
    (base / "rollout-2026-06-14T10-00-00-dup.jsonl").write_text(
        json.dumps(payload) + "\n", encoding="utf-8"
    )
    (base / "rollout-2026-06-14T11-00-00-dup.jsonl").write_text(
        json.dumps(payload) + "\n", encoding="utf-8"
    )
    sessions = codex.list_sessions(base_dir=str(tmp_sessions_dir / ".codex" / "sessions"))
    assert len(sessions) == 1


def test_session_meta_without_id_returns_none(tmp_path: Path) -> None:
    base = tmp_path / "x"
    base.mkdir()
    (base / "rollout-test.jsonl").write_text(
        json.dumps(
            {"type": "session_meta", "payload": {"timestamp": "2026-06-14T10:00:00Z"}}
        )
        + "\n",
        encoding="utf-8",
    )
    sessions = codex.list_sessions(base_dir=str(base))
    assert sessions == []


def test_read_session_invalid_uuid(tmp_sessions_dir: Path) -> None:
    base = str(tmp_sessions_dir / ".codex" / "sessions")
    with pytest.raises(ValueError):
        codex.read_session("../escape", base_dir=base)
    with pytest.raises(ValueError):
        codex.read_session("", base_dir=base)


def test_read_session_missing(tmp_sessions_dir: Path) -> None:
    with pytest.raises(FileNotFoundError):
        codex.read_session("nope", base_dir=str(tmp_sessions_dir / ".codex" / "sessions"))


def test_search_filters_titles(fake_codex_session: Path, tmp_sessions_dir: Path) -> None:
    base = str(tmp_sessions_dir / ".codex" / "sessions")
    out = codex.search("roll out", base_dir=base)
    assert len(out) == 1
    assert codex.search("zzz", base_dir=base) == []
    assert codex.search("", base_dir=base) == []


def test_extract_text_from_parts() -> None:
    parts = [
        {"type": "input_text", "text": "hello"},
        {"type": "output_text", "text": "world"},
        {"type": "image", "text": "ignored"},
        {"text": "no-type"},
        "not-a-dict",
    ]
    assert _extract_text_from_parts(parts) == "hello\nworld\nno-type"


def test_extract_text_from_parts_non_list() -> None:
    """The function only iterates a list; everything else is empty."""
    assert _extract_text_from_parts(None) == ""  # type: ignore[arg-type]
    assert _extract_text_from_parts("a string") == ""  # type: ignore[arg-type]
    assert _extract_text_from_parts(123) == ""  # type: ignore[arg-type]


def test_is_system_noise() -> None:
    assert _is_system_noise("<permissions")
    assert _is_system_noise("## Apps")
    assert _is_system_noise("<command-message>")
    assert _is_system_noise("<system-reminder>")
    assert not _is_system_noise("ordinary prompt text")


def test_is_valid_uuid() -> None:
    assert _is_valid_uuid("abc-123")
    assert not _is_valid_uuid("")
    assert not _is_valid_uuid(" has space")
    assert not _is_valid_uuid("has/slash")
    assert not _is_valid_uuid("has\\slash")
    assert not _is_valid_uuid(None)  # type: ignore[arg-type]


def test_parse_iso_timestamp_variants() -> None:
    assert _parse_iso_timestamp("2026-06-14T10:00:00Z") is not None
    assert _parse_iso_timestamp("2026-06-14T10:00:00.123456Z") is not None
    assert _parse_iso_timestamp("") is None
    assert _parse_iso_timestamp("nope") is None
    assert _parse_iso_timestamp(123) is None  # type: ignore[arg-type]


def test_scan_file_returns_none_on_unreadable(tmp_path: Path) -> None:
    # Point at a path that doesn't exist; the inner ``open`` will raise OSError.
    ghost = tmp_path / "nope.jsonl"
    assert _scan_file(ghost) is None


# ---------------------------------------------------------------------------
# read_messages
# ---------------------------------------------------------------------------


def test_read_messages_basic(fake_codex_session: Path, tmp_sessions_dir: Path) -> None:
    base = str(tmp_sessions_dir / ".codex" / "sessions")
    msgs = codex.read_messages("test-codex-1", base_dir=base)
    assert len(msgs) == 2
    assert msgs[0].role == "user"
    assert msgs[0].text == "Roll out please"
    assert msgs[1].role == "assistant"
    assert msgs[1].text == "Done."


def test_read_messages_preserves_tool_calls(
    fake_codex_session_with_tools: Path, tmp_sessions_dir: Path
) -> None:
    base = str(tmp_sessions_dir / ".codex" / "sessions")
    msgs = codex.read_messages("codex-tools-1", base_dir=base)
    # user message + function_call + function_call_output
    assert len(msgs) == 3
    assert msgs[0].role == "user"
    call = msgs[1]
    assert call.role == "assistant"
    assert len(call.tool_use) == 1
    assert call.tool_use[0]["name"] == "shell"
    assert call.tool_use[0]["input"] == "pytest"
    out = msgs[2]
    assert out.role == "tool"
    assert len(out.tool_result) == 1
    assert out.tool_result[0]["content"] == "5 passed"


def test_read_messages_missing_raises(tmp_sessions_dir: Path) -> None:
    with pytest.raises(FileNotFoundError):
        codex.read_messages("nope", base_dir=str(tmp_sessions_dir / ".codex" / "sessions"))


def test_read_messages_invalid_uuid(tmp_sessions_dir: Path) -> None:
    with pytest.raises(ValueError):
        codex.read_messages("../escape", base_dir=str(tmp_sessions_dir / ".codex" / "sessions"))


def test_extract_event_msg_user_message(codex_event_msg_jsonl: Path) -> None:
    msgs = codex._extract_messages_from_rollout(codex_event_msg_jsonl)
    user_msgs = [m for m in msgs if m.role == "user"]
    assert len(user_msgs) == 1
    assert user_msgs[0].text == "hello world from response_item"
    assert sum(1 for m in msgs if m.role == "assistant") == 1


def test_extract_event_msg_short_message_preserved(tmp_path: Path) -> None:
    rollout = tmp_path / "rollout-short.jsonl"
    records = [
        {
            "timestamp": "2026-06-14T10:00:00Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "yes"},
        },
        {
            "timestamp": "2026-06-14T10:00:01Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "yes please continue"},
        },
    ]
    rollout.write_text(
        "".join(json.dumps(rec) + "\n" for rec in records), encoding="utf-8"
    )
    msgs = codex._extract_messages_from_rollout(rollout)
    texts = [m.text for m in msgs if m.role == "user"]
    assert "yes" in texts
    assert "yes please continue" in texts


def test_discover_archived_sessions(tmp_sessions_dir: Path) -> None:
    active_uuid = "active-uuid-1"
    archived_uuid = "archived-uuid-1"
    active = (
        tmp_sessions_dir
        / ".codex"
        / "sessions"
        / "2026"
        / "06"
        / "14"
        / f"rollout-2026-06-14T10-00-00-{active_uuid}.jsonl"
    )
    archived = (
        tmp_sessions_dir
        / ".codex"
        / "archived_sessions"
        / "2026"
        / "05"
        / "01"
        / f"rollout-2026-05-01T10-00-00-{archived_uuid}.jsonl"
    )
    active.parent.mkdir(parents=True, exist_ok=True)
    active.write_text(
        json.dumps(
            {
                "timestamp": "2026-06-14T10:00:00Z",
                "type": "session_meta",
                "payload": {"id": active_uuid, "timestamp": "2026-06-14T10:00:00Z"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    archived.parent.mkdir(parents=True, exist_ok=True)
    archived.write_text(
        json.dumps(
            {
                "timestamp": "2026-05-01T10:00:00Z",
                "type": "session_meta",
                "payload": {"id": archived_uuid, "timestamp": "2026-05-01T10:00:00Z"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    sessions = codex.list_sessions(
        base_dir=str(tmp_sessions_dir / ".codex" / "sessions")
    )
    uuids = [s.uuid for s in sessions]
    assert active_uuid in uuids
    assert archived_uuid in uuids
    assert len(sessions) == 2


def test_event_msg_filters_system_noise(tmp_sessions_dir: Path) -> None:
    """event_msg.user_message payloads starting with system-noise prefixes
    must be skipped, not projected as user-role messages."""
    uuid_str = "system-noise-uuid"
    rollout = (
        tmp_sessions_dir
        / ".codex"
        / "sessions"
        / "2026"
        / "06"
        / "14"
        / f"rollout-2026-06-14T12-00-00-{uuid_str}.jsonl"
    )
    rollout.parent.mkdir(parents=True, exist_ok=True)
    rollout.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "timestamp": "2026-06-14T12:00:00Z",
                        "type": "session_meta",
                        "payload": {"id": uuid_str, "timestamp": "2026-06-14T12:00:00Z"},
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-06-14T12:00:01Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "user_message",
                            "message": "<command-message>orchestrator</command-message>\n<command-name>/orchestrator</command-name>",
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-06-14T12:00:02Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "user_message",
                            "message": "<system-reminder>agent runtime injected this</system-reminder>",
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-06-14T12:00:03Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "user_message",
                            "message": "a real user prompt with enough length to pass the gate",
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    msgs = codex._extract_messages_from_rollout(rollout)
    user_texts = [m.text for m in msgs if m.role == "user"]
    assert user_texts == ["a real user prompt with enough length to pass the gate"]


def test_event_msg_dedup_with_response_item(tmp_sessions_dir: Path) -> None:
    """Same user text in response_item and event_msg → 1 message after dedup,
    regardless of dedup key length."""
    uuid_str = "dedup-cross-type-uuid"
    long_prompt = "x" * 500 + " distinctive-tail-marker-zzz"
    rollout = (
        tmp_sessions_dir
        / ".codex"
        / "sessions"
        / "2026"
        / "06"
        / "14"
        / f"rollout-2026-06-14T13-00-00-{uuid_str}.jsonl"
    )
    rollout.parent.mkdir(parents=True, exist_ok=True)
    rollout.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "timestamp": "2026-06-14T13:00:00Z",
                        "type": "session_meta",
                        "payload": {"id": uuid_str, "timestamp": "2026-06-14T13:00:00Z"},
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-06-14T13:00:01Z",
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "text", "text": long_prompt}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "timestamp": "2026-06-14T13:00:02Z",
                        "type": "event_msg",
                        "payload": {"type": "user_message", "message": long_prompt},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    msgs = codex._extract_messages_from_rollout(rollout)
    user_msgs = [m for m in msgs if m.role == "user"]
    assert len(user_msgs) == 1
    assert user_msgs[0].text == long_prompt


# ---------------------------------------------------------------------------
# Reasoning response items → Message.thinking
# ---------------------------------------------------------------------------


def test_reasoning_summary_becomes_thinking(tmp_path: Path) -> None:
    """A ``reasoning`` item's plaintext ``summary[].text`` surfaces as an
    assistant message with ``thinking`` set (text stays empty); Codex has
    no per-message usage → ``tokens`` stays None on every record."""
    rollout = tmp_path / "rollout-reasoning.jsonl"
    rollout.write_text(
        "\n".join(
            json.dumps(r)
            for r in [
                {
                    "timestamp": "2026-06-14T13:00:00Z",
                    "type": "response_item",
                    "payload": {
                        "type": "reasoning",
                        "summary": [
                            {"type": "summary_text", "text": "plan step one"},
                            {"type": "summary_text", "text": "then step two"},
                        ],
                        "encrypted_content": "gAAAAAB-opaque",
                    },
                },
                {
                    "timestamp": "2026-06-14T13:00:01Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "done"}],
                    },
                },
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    msgs = codex._extract_messages_from_rollout(rollout)
    assert len(msgs) == 2
    reasoning = msgs[0]
    assert reasoning.role == "assistant"
    assert reasoning.text == ""
    assert reasoning.thinking == "plan step one\nthen step two"
    assert "gAAAAAB" not in reasoning.thinking  # ciphertext never surfaces
    assert msgs[1].thinking == ""
    assert all(m.tokens is None for m in msgs)  # cumulative-only format


def test_reasoning_without_summary_is_skipped(tmp_path: Path) -> None:
    """Encrypted-only reasoning items (``summary: []`` — the common real
    shape) yield NO message: absence of plaintext is honest, and blank
    assistant messages would pollute the dialogue."""
    rollout = tmp_path / "rollout-encrypted.jsonl"
    rollout.write_text(
        json.dumps(
            {
                "timestamp": "2026-06-14T13:00:00Z",
                "type": "response_item",
                "payload": {
                    "type": "reasoning",
                    "summary": [],
                    "encrypted_content": "gAAAAAB-opaque",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert codex._extract_messages_from_rollout(rollout) == []


@pytest.mark.parametrize(
    "name,body", [("exec", "text(42)"), ("apply_patch", "*** Begin Patch\n*** End Patch")]
)
def test_codex177_custom_tool(tmp_path: Path, name: str, body: str) -> None:
    path = tmp_path / "rollout-custom.jsonl"
    rows = [
        {"type": "session_meta", "payload": {"id": "custom"}},
        {
            "type": "response_item",
            "payload": {"type": "custom_tool_call", "name": name, "input": body},
        },
        {"type": "response_item", "payload": {"type": "custom_tool_call_output", "output": "OK"}},
    ]
    path.write_text("\n".join(map(json.dumps, rows)))
    call, result = codex.read_messages("custom", str(tmp_path))
    assert call.tool_use == ({"name": name, "input": body},)
    assert result.tool_result == ({"content": "OK", "is_error": False},)


def _user_record(*texts: str) -> dict:
    parts = [{"type": "input_text", "text": text} for text in texts]
    return {
        "type": "response_item",
        "payload": {"type": "message", "role": "user", "content": parts},
    }


def test_codex177_context_is_not_a_user_request(tmp_path: Path) -> None:
    path = tmp_path / "rollout-context.jsonl"
    instructions = "# AGENTS.md instructions for /work\n<INSTRUCTIONS>\nRules\n</INSTRUCTIONS>"
    environment = "<environment_context>\n<cwd>/work</cwd>\n</environment_context>"
    rows = [
        {"type": "session_meta", "payload": {"id": "context"}},
        _user_record(instructions, environment),
        _user_record("go"),
        _user_record(instructions),
        _user_record(instructions, environment, "Explain this"),
    ]
    path.write_text("\n".join(map(json.dumps, rows)))
    messages = codex.read_messages("context", str(tmp_path))
    assert [m.text for m in messages] == [
        "go",
        instructions,
        f"{instructions}\n{environment}\nExplain this",
    ]
    assert codex.read_session("context", str(tmp_path)).message_count == 3


@pytest.mark.parametrize("forked", [True, False])
def test_codex177_child_owns_only_its_calls(tmp_path: Path, forked: bool) -> None:
    path = tmp_path / "rollout-child.jsonl"
    rows = [{"type": "session_meta", "payload": {"id": "child", "parent_thread_id": "parent"}}]
    if forked:
        rows.extend(
            [
                {"type": "session_meta", "payload": {"id": "parent"}},
                {
                    "type": "event_msg",
                    "payload": {"type": "thread_settings_applied", "thread_id": "parent"},
                },
                _user_record("Parent question"),
                {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "exec"}},
                {
                    "type": "response_item",
                    "payload": {"type": "custom_tool_call_output", "output": "old"},
                },
                {
                    "type": "response_item",
                    "payload": {"type": "function_call", "name": "spawn_agent"},
                },
                {
                    "type": "event_msg",
                    "payload": {"type": "thread_settings_applied", "thread_id": "child"},
                },
            ]
        )
    rows.extend(
        [
            _user_record("Child question"),
            {
                "type": "response_item",
                "payload": {"type": "custom_tool_call", "name": "apply_patch"},
            },
        ]
    )
    path.write_text("\n".join(map(json.dumps, rows)))
    messages = codex.read_messages("child", str(tmp_path))
    assert [m.role for m in messages] == ["user", "assistant"]
    assert messages[-1].tool_use[0]["name"] == "apply_patch"
    assert codex.read_session("child", str(tmp_path)).title == "Child question"


def test_one_mirror_per_user_turn(tmp_path):
    path = tmp_path / "rollout-repeat.jsonl"
    a = "x" * 256
    mirror = {"type": "event_msg", "payload": {"type": "user_message", "message": a}}
    rows = [
        _user_record(a),
        mirror,
        mirror,
        _user_record(a),
        _user_record(a + "b"),
        _user_record(a + "b"),
        _user_record(a),
        {"type": "event_msg", "payload": {"type": "task_started"}},
        mirror,
    ]
    path.write_text("\n".join(map(json.dumps, rows)))
    assert [m.text for m in codex._extract_messages_from_rollout(path)] == [
        a,
        a,
        a + "b",
        a + "b",
        a,
        a,
    ]


@pytest.mark.parametrize("family", ["custom_tool_call", "function_call", "local_shell_call"])
def test_result_link(tmp_path, family, monkeypatch):
    from ai_r.find_tool_calls import find_tool_calls

    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    path = tmp_path / ".codex/sessions/rollout-link.jsonl"
    path.parent.mkdir(parents=True)
    rows = [{"type": family, "name": "run", "call_id": k} for k in ("a", "b")]
    rows += [
        {
            "type": family + "_output",
            "call_id": "b",
            "output": [
                {"type": "input_text", "text": "Script failed\nWall time 1 seconds"},
                {"type": "input_image"},
                {"type": "text", "text": "details"},
            ],
        },
        {"type": family + "_output", "call_id": "a", "output": "normal error log"},
    ]
    path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "link"}})
        + "\n"
        + "\n".join(json.dumps({"type": "response_item", "payload": p}) for p in rows)
    )
    records = find_tool_calls(agent="codex", tool_name="run", is_error=True)["records"]
    assert [(r["tool_use_id"], r["output"]) for r in records] == [
        ("b", "Script failed\nWall time 1 seconds\ndetails")
    ]


def test_codex_usage_and_status(tmp_path):
    path = tmp_path / "rollout-status.jsonl"
    raw = {
        "type": "raw_response_completed",
        "response_id": "a",
        "token_usage": {"total_tokens": 12},
    }
    rows = [
        {"type": "session_meta", "payload": {"id": "status"}},
        {
            "type": "response_item",
            "payload": {"type": "agent_message", "content": [{"text": "progress"}]},
        },
    ]
    rows += [
        {"type": "event_msg", "payload": p}
        for p in [
            raw,
            raw,
            dict(raw, response_id="b", guardian={"model": "review"}),
            {
                "type": "task_complete",
                "error": {"message": "limit", "codex_error_info": "usage_limit_exceeded"},
            },
        ]
    ]
    path.write_text("\n".join(map(json.dumps, rows)))
    assert codex.read_token_usage("status", str(tmp_path))["total"] == 12
    agent, error = codex.read_messages("status", str(tmp_path))
    assert agent.text == "progress" and agent.role != "user"
    assert error.extra["error"]["codex_error_info"] == "usage_limit_exceeded"
    with path.open("a") as stream:
        stream.write(
            '\n{"type":"event_msg","payload":{"type":"token_count","info":{"total_token_usage":{"total_tokens":42}}}}'
        )
    assert codex.read_token_usage("status", str(tmp_path))["total"] == 42


def test_guardian_only_has_no_parent_usage(tmp_path):
    path = tmp_path / "rollout-review.jsonl"
    rows = [
        {
            "type": "session_meta",
            "payload": {
                "id": "review",
                "thread_source": "guardian_review",
                "source": {"subagent": {"other": "guardian"}},
            },
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "raw_response_completed",
                "guardian": {"model": "review"},
                "token_usage": {"total_tokens": 57},
            },
        },
    ]
    path.write_text("\n".join(map(json.dumps, rows)))
    assert codex.read_token_usage("review", str(tmp_path)) is None
    assert codex.read_session("review", str(tmp_path)).kind == "subagent"


@pytest.mark.parametrize(
    "output,failed",
    [
        ("Script completed\nWall time 2 seconds\nError: example", False),
        ("Process exited with code 2\nOutput:\n", True),
        ("Exit code: 0\n", False),
        ("Script failed\nWall time 1 seconds", True),
    ],
)
def test_codex_runtime_headers(output, failed):
    assert codex._result_failed({}, output) is failed
    assert codex._result_failed({"is_error": False}, output) is False
    assert codex._result_failed({"isError": True}, output) is True


def test_mixed_usage_formats_ignore_invalid_counts(tmp_path):
    raw = {"type": "raw_response_completed"}
    events = [
        dict(raw, response_id="a", token_usage={"total_tokens": True}),
        dict(raw, response_id="a", token_usage={"total_tokens": 10}),
        dict(raw, response_id="b", token_usage={"input_tokens": 3, "output_tokens": 2}),
        {"type": "token_count", "info": {"total_token_usage": {"total_tokens": "bad"}}},
    ]
    rows = [{"type": "session_meta", "payload": {"id": "mixed"}}]
    rows.extend({"type": "event_msg", "payload": p} for p in events)
    (tmp_path / "rollout-mixed.jsonl").write_text("\n".join(map(json.dumps, rows)))
    assert codex.read_token_usage("mixed", str(tmp_path))["total"] == 15


@pytest.mark.parametrize("rejection", [
    "agent_name must use only lowercase letters, digits, and underscores",
    "collab spawn failed: agent thread limit reached",
    "agent path `/root/reader` already exists",
    "agent path `/root/worker/reader_2` already exists",
])
def test_spawn_rejection_matches_only_linked_call(tmp_sessions_dir, rejection):
    from ai_r.find_tool_calls import find_tool_calls

    path = tmp_sessions_dir / ".codex/sessions/rollout-spawn.jsonl"
    rows = [
        {"type": "function_call", "name": name, "call_id": key}
        for key, name in (("bad", "spawn_agent"), ("ok", "spawn_agent"), ("other", "exec_command"),
                          ("quoted", "spawn_agent"))
    ] + [
        {"type": "function_call_output", "call_id": key, "output": output}
        for key, output in (("other", rejection), ("orphan", rejection),
                            ("ok", '{"task_name":"/root/reader"}'), ("quoted", "Note: " + rejection),
                            ("bad", rejection))
    ]
    path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "spawn"}}) + "\n"
        + "\n".join(json.dumps({"type": "response_item", "payload": row}) for row in rows)
    )
    messages = codex._extract_messages_from_rollout(path)
    errors = [m.tool_result[0]["is_error"] for m in messages if m.tool_result]
    assert errors == [False, False, False, False, True]
    failed = find_tool_calls(agent="codex", tool_name="spawn_agent", is_error=True)
    assert failed["count"] == 1
    record = failed["records"][0]
    assert record["tool_use_id"] == "bad" and record["is_error_reliable"] is False
