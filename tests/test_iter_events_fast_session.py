"""Hermetic TDD tests for the fast ``session`` path in ``iter_events``.

When ``session`` is specified and neither ``parent`` nor
``scanned_sessions_out`` is requested, ``iter_events`` must probe
``session_exists`` / ``read_session`` directly instead of calling
``list_sessions`` across the whole corpus.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ai_r.events import query
from ai_r.events.model import iter_events
from ai_r.parsers import PARSERS, AgentName, claude
from ai_r.parsers import _common as _parsers_common


@pytest.fixture(autouse=True)
def _isolate_caches_and_claude(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Point Claude root at ``tmp_path`` and reset parser caches."""
    _parsers_common._agent_sessions_cache.clear()
    _parsers_common._msg_cache.clear()
    _parsers_common._msg_cache_bytes = 0

    claude_root = tmp_path / ".claude"
    proj = claude_root / "projects" / "demo-proj"
    proj.mkdir(parents=True)

    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    monkeypatch.setattr(
        claude, "_desktop_scan_enabled", lambda *a, **kw: False
    )

    yield proj

    _parsers_common._agent_sessions_cache.clear()
    _parsers_common._msg_cache.clear()
    _parsers_common._msg_cache_bytes = 0


def _write_claude_session(
    proj_dir: Path,
    uid: str,
    *,
    cwd: str = "/tmp/demo-proj",
    user_text: str = "hello fast path",
    assistant_text: str = "done fast path",
) -> Path:
    path = proj_dir / f"{uid}.jsonl"
    records = [
        {
            "type": "user",
            "uuid": f"{uid}-u1",
            "sessionId": uid,
            "cwd": cwd,
            "timestamp": "2026-12-01T10:00:00Z",
            "message": {"role": "user", "content": user_text},
        },
        {
            "type": "assistant",
            "uuid": f"{uid}-a1",
            "sessionId": uid,
            "cwd": cwd,
            "timestamp": "2026-12-01T10:00:05Z",
            "message": {
                "role": "assistant",
                "model": "claude-sonnet-4-5",
                "content": [{"type": "text", "text": assistant_text}],
            },
        },
    ]
    path.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
    )
    return path


def _spy_list_sessions(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    calls = {"n": 0}
    orig = claude.list_sessions

    def _wrapped(*args, **kwargs):
        calls["n"] += 1
        return orig(*args, **kwargs)

    monkeypatch.setattr(claude, "list_sessions", _wrapped)
    # Ensure PARSERS[AgentName.CLAUDE] uses the patched module object.
    monkeypatch.setitem(PARSERS, AgentName.CLAUDE, claude)
    return calls


def test_query_single_session_skips_list_sessions(
    _isolate_caches_and_claude: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``query(session=[uid], agent="claude")`` must never call ``list_sessions``."""
    uid = "11111111-1111-4111-8111-111111111111"
    _write_claude_session(_isolate_caches_and_claude, uid)
    _write_claude_session(
        _isolate_caches_and_claude,
        "22222222-2222-4222-8222-222222222222",
        user_text="other session",
    )
    calls = _spy_list_sessions(monkeypatch)

    rows = query(session=[uid], agent="claude")
    assert calls["n"] == 0
    assert [r["type"] for r in rows] == ["user_turn", "assistant_turn"]
    assert rows[0]["session_id"] == uid
    assert rows[0]["text"] == "hello fast path"
    assert rows[1]["text"] == "done fast path"


def test_iter_events_fast_path_respects_filters_and_missing_uid(
    _isolate_caches_and_claude: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Batch ``session`` skips missing ids and applies ``project_dir``."""
    uid_hit = "33333333-3333-4333-8333-333333333333"
    uid_other_dir = "44444444-4444-4444-8444-444444444444"
    uid_missing = "55555555-5555-4555-8555-555555555555"
    _write_claude_session(
        _isolate_caches_and_claude, uid_hit, cwd="/repo/alpha"
    )
    _write_claude_session(
        _isolate_caches_and_claude, uid_other_dir, cwd="/repo/beta"
    )
    calls = _spy_list_sessions(monkeypatch)

    events = list(
        iter_events(
            agent="claude",
            session=[uid_hit, uid_other_dir, uid_missing],
            project_dir="/repo/alpha",
        )
    )
    assert calls["n"] == 0
    assert len(events) == 2
    assert {e.session_id for e in events} == {uid_hit}


def test_iter_events_with_scanned_sessions_out_keeps_full_path(
    _isolate_caches_and_claude: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``scanned_sessions_out`` is supplied, the inventory path runs."""
    uid = "66666666-6666-4666-8666-666666666666"
    _write_claude_session(_isolate_caches_and_claude, uid)
    calls = _spy_list_sessions(monkeypatch)
    out: dict = {}

    events = list(
        iter_events(agent="claude", session=[uid], scanned_sessions_out=out)
    )
    assert calls["n"] == 1
    assert "claude" in out
    assert len(events) == 2
