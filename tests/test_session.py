"""Tests for runtime session_id detection (env + flag file cascade)."""
from __future__ import annotations

import contextlib
import dataclasses
import inspect
import io
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ai_r import cli as cli_module
from ai_r.parsers.models import AgentName
from ai_r.session import (
    AmbiguousSessionError,
    SessionCandidate,
    _is_valid_session_id,
    detect_session_candidates,
    detect_session_id,
    detect_session_id_with_source,
)


_DETECT_VARS = (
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
)


@pytest.fixture
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip every detection var; leaves HOME untouched."""
    for var in _DETECT_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def identity_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Path:
    """Point ``AI_R_SESSION_IDENTITY_DIR`` at a fresh tmp directory."""
    base = tmp_path / "session-identity"
    base.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AI_R_SESSION_IDENTITY_DIR", str(base))
    return base


def _write_flag(identity_dir: Path, agent: str, value: str) -> Path:
    path = identity_dir / agent / "current"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")
    return path


def test_detect_session_id_env_ai(
    _clean_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_SESSION_ID", "ses_test_xxx")
    sid, source, agent = detect_session_id_with_source()
    assert sid == "ses_test_xxx"
    assert source == "AI_SESSION_ID"
    assert agent is None


def test_detect_session_id_env_per_agent_claude(
    _clean_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    uuid = "abcdef01-2345-6789-abcd-ef0123456789"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", uuid)
    sid, source, agent = detect_session_id_with_source()
    assert sid == uuid
    assert source == "CLAUDE_CODE_SESSION_ID"
    assert agent == AgentName.CLAUDE


def test_detect_session_id_env_marker_opencode(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCODE", "1")
    _write_flag(identity_dir, "opencode", "ses_markerabc12")
    sid, source, agent = detect_session_id_with_source()
    assert sid == "ses_markerabc12"
    assert source == "flag/opencode"
    assert agent == AgentName.OPENCODE


def test_detect_session_id_env_marker_claude_wins_over_other_flag(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uuid = "abcdef01-2345-6789-abcd-ef0123456789"
    monkeypatch.setenv("CLAUDECODE", "1")
    _write_flag(identity_dir, "claude", uuid)
    _write_flag(identity_dir, "opencode", "ses_should_not_win")
    sid, source, agent = detect_session_id_with_source()
    assert sid == uuid
    assert source == "flag/claude"
    assert agent == AgentName.CLAUDE


def test_detect_session_id_fallback_first_flag(
    _clean_env: None, identity_dir: Path
) -> None:
    uuid_claude = "abcdef01-2345-6789-abcd-ef0123456789"
    uuid_codex = "fedcba98-7654-3210-fedc-ba9876543210"
    _write_flag(identity_dir, "claude", uuid_claude)
    _write_flag(identity_dir, "codex", uuid_codex)
    sid, source, agent = detect_session_id_with_source()
    assert sid == uuid_claude
    assert source == "flag/claude"
    assert agent == AgentName.CLAUDE


def test_detect_session_id_shape_mismatch_rejected(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCODE", "1")
    _write_flag(identity_dir, "opencode", "abcdef01-2345-6789-abcd-ef0123456789")
    sid, source, agent = detect_session_id_with_source()
    assert sid is None
    assert source is None
    assert agent is None


def test_detect_session_id_symlink_rejected(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENCODE", "1")
    real = identity_dir / "opencode" / "real"
    real.parent.mkdir(parents=True, exist_ok=True)
    real.write_text("ses_real_value_xx", encoding="utf-8")
    link = identity_dir / "opencode" / "current"
    link.symlink_to(real)
    sid, source, agent = detect_session_id_with_source()
    assert sid is None
    assert source is None
    assert agent is None


def test_detect_session_id_invalid_charset(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_SESSION_ID", "bad id with spaces")
    sid, source, agent = detect_session_id_with_source()
    assert sid is None
    assert source is None
    assert agent is None


def test_detect_session_id_with_source_returns_triple(
    _clean_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_SESSION_ID", "ses_triple_xxx")
    result = detect_session_id_with_source()
    assert isinstance(result, tuple)
    assert len(result) == 3
    sid, source, agent = result
    assert sid == "ses_triple_xxx"
    assert source == "AI_SESSION_ID"
    assert agent is None


def test_is_valid_session_id() -> None:
    assert _is_valid_session_id("ses_abc123") is True
    assert _is_valid_session_id("abcdef01-2345-6789-abcd-ef0123456789") is True
    assert _is_valid_session_id("abc") is False
    assert _is_valid_session_id("") is False
    assert _is_valid_session_id("has space") is False
    assert _is_valid_session_id("has/slash") is False
    assert _is_valid_session_id("has.dot") is False


def _run_cli_inproc(argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli_module.main(argv)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
    return rc, out.getvalue(), err.getvalue()


def test_cli_detect_session_found(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_SESSION_ID", "ses_cli_found_xxx")
    rc, out, err = _run_cli_inproc(["detect-session"])
    assert rc == 0
    assert "id=ses_cli_found_xxx" in out
    assert "source=AI_SESSION_ID" in out


def test_cli_detect_session_not_found(
    _clean_env: None, identity_dir: Path
) -> None:
    rc, out, err = _run_cli_inproc(["detect-session"])
    assert rc == 1
    assert "could not detect" in err.lower()


# ---------------------------------------------------------------------------
# detect_session_candidates (multi-candidate output, sidecars, modes)
# ---------------------------------------------------------------------------


def _write_per_session(identity_dir: Path, agent: str, session_id: str) -> Path:
    path = identity_dir / agent / session_id
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(session_id, encoding="utf-8")
    return path


def _write_self(identity_dir: Path, agent: str, session_id: str,
                opencode_pid: int, opencode_ppid: int) -> Path:
    path = identity_dir / agent / f"{session_id}.self"
    path.parent.mkdir(parents=True, exist_ok=True)
    content = (
        f"{agent}\t{session_id}\topencode\t{opencode_pid}\t{opencode_ppid}\n"
    )
    path.write_text(content, encoding="utf-8")
    return path


def _write_fingerprint(identity_dir: Path, agent: str, session_id: str,
                       hash_value: str) -> Path:
    path = identity_dir / agent / f"{session_id}.fingerprint"
    path.parent.mkdir(parents=True, exist_ok=True)
    content = f"{agent}\t{session_id}\t{hash_value}\t2026-06-21T00:00:00Z\n"
    path.write_text(content, encoding="utf-8")
    return path


def _find_alive_opencode_pid() -> int | None:
    proc = Path("/proc")
    if not proc.is_dir():
        return None
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            comm = (entry / "comm").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError, FileNotFoundError):
            continue
        if comm.startswith("opencode"):
            return int(entry.name)
    return None


def test_detect_session_candidates_returns_list(
    _clean_env: None, identity_dir: Path
) -> None:
    uuid_claude = "abcdef01-2345-6789-abcd-ef0123456789"
    uuid_codex = "fedcba98-7654-3210-fedc-ba9876543210"
    _write_per_session(identity_dir, "claude", uuid_claude)
    _write_per_session(identity_dir, "codex", uuid_codex)
    candidates = detect_session_candidates()
    ids = {c.session_id for c in candidates}
    assert uuid_claude in ids
    assert uuid_codex in ids
    assert all(c.source.startswith("ts_file:") for c in candidates)
    assert all(c.verified is True for c in candidates)


def test_detect_session_candidates_current_deprecated(
    _clean_env: None, identity_dir: Path
) -> None:
    uuid = "ses_depcurrentxx"
    _write_flag(identity_dir, "opencode", uuid)
    _write_per_session(identity_dir, "opencode", "ses_deptsfxxxxxx")
    with pytest.warns(DeprecationWarning, match="current pointer is deprecated"):
        candidates = detect_session_candidates()
    sources = [c.source for c in candidates]
    flag_sources = [s for s in sources if s.startswith("flag/")]
    ts_sources = [s for s in sources if s.startswith("ts_file:")]
    assert any(s == "flag/opencode" for s in flag_sources)
    assert "ts_file:opencode" in ts_sources


def test_detect_session_candidates_fingerprint_parsed(
    _clean_env: None, identity_dir: Path
) -> None:
    sid = "ses_fpparsedxxxx"
    _write_per_session(identity_dir, "opencode", sid)
    _write_fingerprint(
        identity_dir, "opencode", sid, "deadbeef" + "0" * 56
    )
    candidates = detect_session_candidates()
    matches = [c for c in candidates if c.session_id == sid]
    assert len(matches) == 1
    assert matches[0].fingerprint == "deadbeef"


def test_detect_session_candidates_self_parsed_opencode(
    _clean_env: None, identity_dir: Path
) -> None:
    opencode_pid = _find_alive_opencode_pid()
    if opencode_pid is None:
        pytest.skip("no alive opencode process on this host")
    sid = "ses_selfalivexxx"
    _write_per_session(identity_dir, "opencode", sid)
    _write_self(identity_dir, "opencode", sid, opencode_pid, opencode_pid)
    candidates = detect_session_candidates()
    matches = [c for c in candidates if c.session_id == sid]
    assert len(matches) == 1
    assert matches[0].is_self is True


def test_detect_session_candidates_self_false_dead_pid(
    _clean_env: None, identity_dir: Path
) -> None:
    sid = "ses_selfdeadjjjj"
    _write_per_session(identity_dir, "opencode", sid)
    _write_self(identity_dir, "opencode", sid, 1, 1)
    candidates = detect_session_candidates()
    matches = [c for c in candidates if c.session_id == sid]
    assert len(matches) == 1
    assert matches[0].is_self is False


def test_detect_session_id_strict_raises_on_ambiguous(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_SESSION_OUTPUT", "strict")
    _write_per_session(
        identity_dir, "claude", "abcdef01-2345-6789-abcd-ef0123456789"
    )
    _write_per_session(
        identity_dir, "codex", "fedcba98-7654-3210-fedc-ba9876543210"
    )
    with pytest.raises(AmbiguousSessionError):
        detect_session_id()


def test_detect_session_id_self_mode(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opencode_pid = _find_alive_opencode_pid()
    if opencode_pid is None:
        pytest.skip("no alive opencode process on this host")
    monkeypatch.setenv("AI_SESSION_OUTPUT", "self")
    sid_self = "ses_pickselfxxxxxx"
    sid_other = "ses_otheragentxx"
    _write_per_session(identity_dir, "opencode", sid_self)
    _write_per_session(identity_dir, "codex", sid_other)
    _write_self(identity_dir, "opencode", sid_self, opencode_pid, opencode_pid)
    assert detect_session_id() == sid_self


def test_detect_session_id_fingerprint_mode(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_hash = "abcd1234"
    monkeypatch.setenv("AI_SESSION_OUTPUT", f"fingerprint:{target_hash}")
    sid_match = "ses_fpmatchxxxxxx"
    sid_other = "ses_fpotherxxxxxx"
    _write_per_session(identity_dir, "opencode", sid_match)
    _write_per_session(identity_dir, "opencode", sid_other)
    _write_fingerprint(identity_dir, "opencode", sid_match, target_hash + "0" * 56)
    candidates = detect_session_candidates()
    assert any(c.fingerprint == target_hash for c in candidates)
    assert detect_session_id() == sid_match


def test_session_candidate_dataclass_frozen() -> None:
    cand = SessionCandidate(
        session_id="ses_imm_xx",
        agent=AgentName.OPENCODE,
        source="ts_file:opencode",
        verified=True,
        is_self=False,
        fingerprint="deadbeef",
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        cand.session_id = "ses_other_xx"  # type: ignore[misc]


def test_cli_detect_session_json_output(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json as _json

    monkeypatch.setenv("AI_SESSION_ID", "ses_cli_json_xxx")
    rc, out, err = _run_cli_inproc(["detect-session", "--json"])
    assert rc == 0
    parsed = _json.loads(out)
    assert isinstance(parsed, list)
    assert len(parsed) == 1
    assert parsed[0]["id"] == "ses_cli_json_xxx"
    assert parsed[0]["source"] == "AI_SESSION_ID"
    assert parsed[0]["verified"] is True
    assert parsed[0]["self"] is False


def test_cli_detect_session_warns_on_multiple(
    _clean_env: None, identity_dir: Path
) -> None:
    _write_per_session(
        identity_dir, "claude", "abcdef01-2345-6789-abcd-ef0123456789"
    )
    _write_per_session(
        identity_dir, "codex", "fedcba98-7654-3210-fedc-ba9876543210"
    )
    rc, out, err = _run_cli_inproc(["detect-session"])
    assert rc == 0
    assert "WARN" in err
    assert "disambiguation" in err.lower()


# ---------------------------------------------------------------------------
# Regression lock + identity-resolution gaps (audit 2026-06-21)
#
# The authorization gate (src/ai_r/access/, guard.py) was removed
# intentionally — a public single-user tool reads its owner's own sessions.
# These tests lock that decision and cover previously-untested branches of
# the session identity cascade (AI_SESSION_OUTPUT modes, sidecar parsing,
# env-vs-flag shadowing, fingerprint prefix collision).
# ---------------------------------------------------------------------------


def test_no_authorization_gate_parent_reads_sessions(
    _clean_env: None, identity_dir: Path
) -> None:
    """Regression lock: no authorization gate; parent reads own sessions.

    Asserts (1) the deleted ``ai_r.access`` module stays gone, (2) a
    process with no sub-agent env markers reads its session without
    ``PermissionError``, and (3) no symbol in ``ai_r.session``
    enforces sub-agent authorization.  Locks the approved public-repo
    decision from commit ee72961.
    """
    import importlib

    # (1) The access module is deleted — do not silently reintroduce it.
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("ai_r.access")

    # (2) Parent (no subagent markers) reads its own session: no gate.
    sid = "abcdef01-2345-6789-abcd-ef0123456789"
    _write_per_session(identity_dir, "claude", sid)
    resolved = detect_session_id_with_source()
    assert resolved[0] == sid
    assert resolved[1].startswith("ts_file:")
    assert resolved[2] is AgentName.CLAUDE

    # (3) Static lock: session.py carries no authorization primitive.
    import ai_r.session as session_mod

    source = inspect.getsource(session_mod)
    assert "PermissionError" not in source
    assert "is_subagent" not in source


def test_detect_session_id_first_mode_no_warning(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``AI_SESSION_OUTPUT=first`` returns the first candidate, no WARN."""
    monkeypatch.setenv("AI_SESSION_OUTPUT", "first")
    monkeypatch.setenv("AI_SESSION_ID", "ses_first_mode_xx")
    _write_per_session(
        identity_dir, "claude", "abcdef01-2345-6789-abcd-ef0123456789"
    )
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        sid = detect_session_id()
    assert sid == "ses_first_mode_xx"
    assert err.getvalue() == ""


def test_detect_session_id_unknown_mode_falls_back_to_list(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown ``AI_SESSION_OUTPUT`` warns and falls back to list mode."""
    monkeypatch.setenv("AI_SESSION_OUTPUT", "bogus")
    monkeypatch.setenv("AI_SESSION_ID", "ses_unknown_mode")
    _write_per_session(
        identity_dir, "claude", "abcdef01-2345-6789-abcd-ef0123456789"
    )
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        sid = detect_session_id()
    assert sid == "ses_unknown_mode"
    stderr = err.getvalue()
    assert "unknown AI_SESSION_OUTPUT" in stderr
    assert "WARN" in stderr


def test_detect_session_id_empty_output_var_defaults_to_list(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Empty ``AI_SESSION_OUTPUT`` does not crash; defaults to list mode."""
    monkeypatch.setenv("AI_SESSION_OUTPUT", "")
    monkeypatch.setenv("AI_SESSION_ID", "ses_empty_out")
    _write_per_session(
        identity_dir, "claude", "abcdef01-2345-6789-abcd-ef0123456789"
    )
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        sid = detect_session_id()
    assert sid == "ses_empty_out"
    assert "disambiguation" in err.getvalue().lower()


def test_detect_session_candidates_env_shadows_flag_file(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Env-var and flag-file candidates for the same id both survive; the
    env candidate is emitted first, so callers taking ``[0]`` get the
    env-var provenance (env shadows via ordering, not cross-list dedup)."""
    uuid = "abcdef01-2345-6789-abcd-ef0123456789"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", uuid)
    _write_per_session(identity_dir, "claude", uuid)
    resolved = detect_session_id_with_source()
    assert resolved == (uuid, "CLAUDE_CODE_SESSION_ID", AgentName.CLAUDE)
    sources = [
        c.source for c in detect_session_candidates() if c.session_id == uuid
    ]
    assert "CLAUDE_CODE_SESSION_ID" in sources
    assert "ts_file:claude" in sources


def test_read_self_malformed_returns_none(tmp_path: Path) -> None:
    """``.self`` with too few fields / non-integer PID yields None."""
    from ai_r.session import _read_self

    flag_dir = tmp_path / "opencode"
    flag_dir.mkdir(parents=True, exist_ok=True)
    sid = "ses_selfbadxxxx"
    too_few = flag_dir / f"{sid}.self"
    too_few.write_text("opencode\tses_selfbadxxxx\tname\n", encoding="utf-8")
    assert _read_self(flag_dir, sid) is None
    bad_pid = flag_dir / f"{sid}.self"
    bad_pid.write_text(
        "opencode\tses_selfbadxxxx\tname\tnotapid\t10\n", encoding="utf-8"
    )
    assert _read_self(flag_dir, sid) is None


def test_read_self_symlink_rejected(tmp_path: Path) -> None:
    """A symlinked ``.self`` sidecar is rejected (symmetry with ``current``)."""
    from ai_r.session import _read_self

    flag_dir = tmp_path / "opencode"
    flag_dir.mkdir(parents=True, exist_ok=True)
    sid = "ses_selflnkxxxxx"
    real = flag_dir / "real"
    real.write_text("opencode\tsid\tname\t100\t10\n", encoding="utf-8")
    (flag_dir / f"{sid}.self").symlink_to(real)
    assert _read_self(flag_dir, sid) is None


def test_read_fingerprint_malformed_and_symlink(tmp_path: Path) -> None:
    """``.fingerprint`` with too few fields / empty hash / symlink → None."""
    from ai_r.session import _read_fingerprint

    flag_dir = tmp_path / "opencode"
    flag_dir.mkdir(parents=True, exist_ok=True)
    sid = "ses_fpbadxxxxxx"
    fp = flag_dir / f"{sid}.fingerprint"

    fp.write_text("opencode\tses_fpbadxxxxxx\n", encoding="utf-8")
    assert _read_fingerprint(flag_dir, sid) is None

    fp.write_text(
        "opencode\tses_fpbadxxxxxx\t\t2026-06-21T00:00:00Z\n", encoding="utf-8"
    )
    assert _read_fingerprint(flag_dir, sid) is None

    fp.unlink()
    real = flag_dir / "real"
    real.write_text(
        "opencode\tses_fpbadxxxxxx\tdeadbeef\t2026-06-21T00:00:00Z\n",
        encoding="utf-8",
    )
    fp.symlink_to(real)
    assert _read_fingerprint(flag_dir, sid) is None


def test_fingerprint_prefix_collision_documents_behaviour(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two sessions sharing the ``sha256[:8]`` prefix both match; mode
    ``fingerprint:<prefix>`` returns the first.  Documents collision
    behaviour (8-char prefix = 32 bits) as a lock-in until the prefix
    is widened."""
    prefix = "deadbeef"
    sid_a = "ses_collide01aa"
    sid_b = "ses_collide02bb"
    _write_per_session(identity_dir, "opencode", sid_a)
    _write_per_session(identity_dir, "opencode", sid_b)
    _write_fingerprint(identity_dir, "opencode", sid_a, prefix + "0" * 56)
    _write_fingerprint(identity_dir, "opencode", sid_b, prefix + "1" * 56)
    candidates = detect_session_candidates()
    matched = {c.session_id for c in candidates if c.fingerprint == prefix}
    assert matched == {sid_a, sid_b}
    monkeypatch.setenv("AI_SESSION_OUTPUT", f"fingerprint:{prefix}")
    assert detect_session_id() in {sid_a, sid_b}


# ---------------------------------------------------------------------------
# Zcode store freshness fallback (source="zcode-recent")
# ---------------------------------------------------------------------------


def _write_zcode_rollout(
    fake_home: Path, sid: str, completed_at: datetime
) -> Path:
    """One-record zcode rollout model-io JSONL with a set ``completedAt``.

    Mirrors the observed wire format (see conftest's ``fake_zcode_rollout``):
    the parser takes the session id from the record's ``sessionId`` and the
    last-activity date from the last parseable ``completedAt``.
    """
    rollout_dir = fake_home / ".zcode" / "cli" / "rollout"
    rollout_dir.mkdir(parents=True, exist_ok=True)
    path = rollout_dir / f"model-io-{sid}.jsonl"
    record = {
        "type": "model_io",
        "querySource": "main_turn",
        "sessionId": sid,
        "request": {
            "messages": [{"role": "user", "content": "probe"}],
            "messagesKind": "full",
            "messageCount": 1,
        },
        "completedAt": completed_at.isoformat(timespec="milliseconds").replace(
            "+00:00", "Z"
        ),
        "response": {"text": "ok"},
    }
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    return path


def _fake_home() -> Path:
    """The autouse ``_isolate_ai_r_home`` fixture's temp home."""
    return Path(os.environ["AI_R_HOME"])


def test_detect_session_zcode_recent_fresh(
    _clean_env: None, identity_dir: Path
) -> None:
    sid = "sess_aaaa1111-2222-3333-4444-555555555555"
    _write_zcode_rollout(_fake_home(), sid, datetime.now(timezone.utc))
    candidates = detect_session_candidates()
    matches = [c for c in candidates if c.source == "zcode-recent"]
    assert len(matches) == 1
    assert matches[0].session_id == sid
    assert matches[0].agent is AgentName.ZCODE
    assert matches[0].verified is False


def test_detect_session_zcode_recent_stale_excluded(
    _clean_env: None, identity_dir: Path
) -> None:
    sid = "sess_bbbb1111-2222-3333-4444-555555555555"
    _write_zcode_rollout(
        _fake_home(), sid, datetime.now(timezone.utc) - timedelta(hours=2)
    )
    candidates = detect_session_candidates()
    assert [c for c in candidates if c.source == "zcode-recent"] == []


def test_detect_session_zcode_fallback_fires_under_zcode_env(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The zcode-subprocess path: agent IS declared (ZCODE_APP_VERSION),
    yet no env/flag channel exists — the fallback must still fire."""
    monkeypatch.setenv("ZCODE_APP_VERSION", "9.9.9")
    sid = "sess_cccc1111-2222-3333-4444-555555555555"
    _write_zcode_rollout(_fake_home(), sid, datetime.now(timezone.utc))
    candidates = detect_session_candidates()
    matches = [c for c in candidates if c.source == "zcode-recent"]
    assert [c.session_id for c in matches] == [sid]


def test_detect_session_no_zcode_guess_for_declared_other_agent(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A declared NON-zcode agent with no flag keeps the honest
    "no heuristic guess" behaviour — the zcode fallback stays off."""
    monkeypatch.setenv("CLAUDECODE", "1")
    sid = "sess_dddd1111-2222-3333-4444-555555555555"
    _write_zcode_rollout(_fake_home(), sid, datetime.now(timezone.utc))
    assert detect_session_candidates() == []


def test_detect_session_zcode_flag_file_shadows_recent(
    _clean_env: None, identity_dir: Path
) -> None:
    """A real per-session flag file (the future sh-layer channel) wins:
    its ts_file candidate surfaces and the fallback never fires."""
    sid = "sess_eeee1111-2222-3333-4444-555555555555"
    _write_per_session(identity_dir, "zcode", sid)
    _write_zcode_rollout(_fake_home(), sid, datetime.now(timezone.utc))
    candidates = detect_session_candidates()
    assert [c.source for c in candidates] == ["ts_file:zcode"]
    assert candidates[0].verified is True


def test_detect_session_zcode_recent_cap_and_order(
    _clean_env: None, identity_dir: Path
) -> None:
    """Fresh parallel sessions each get a candidate, newest first, capped
    at _STORE_RECENT_MAX."""
    from ai_r.session import _STORE_RECENT_MAX

    now = datetime.now(timezone.utc)
    sids = [
        "sess_1aaa1111-2222-3333-4444-555555555555",
        "sess_2bbb1111-2222-3333-4444-555555555555",
        "sess_3ccc1111-2222-3333-4444-555555555555",
        "sess_4ddd1111-2222-3333-4444-555555555555",
    ]
    # Written oldest-newest so a naive glob order != recency order.
    for i, sid in enumerate(sids):
        _write_zcode_rollout(
            _fake_home(), sid, now - timedelta(seconds=60 - 15 * i)
        )
    candidates = [c for c in detect_session_candidates()
                  if c.source == "zcode-recent"]
    assert len(candidates) == _STORE_RECENT_MAX
    # Newest first: sids[3] (now-15s), sids[2] (now-30s), sids[1] (now-45s).
    assert [c.session_id for c in candidates] == list(reversed(
        sids[1:]
    ))


# ---------------------------------------------------------------------------
# Pi store freshness fallback (source="pi-recent")
# ---------------------------------------------------------------------------


def _write_pi_session(fake_home: Path, sid: str, started_at: datetime) -> Path:
    """One-record Pi session JSONL with a set header ``timestamp``.

    Mirrors conftest's ``fake_pi_session`` shape: the parser takes the
    uuid from the ``session`` header's ``id`` and the last-activity date
    from the newest entry timestamp (the header's, for a single record).
    """
    sessions_dir = fake_home / ".pi" / "agent" / "sessions" / "--tmp-work--"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    path = sessions_dir / (
        f"{started_at.strftime('%Y-%m-%dT%H-%M-%S-000Z')}_{sid}.jsonl"
    )
    record = {
        "type": "session",
        "version": 3,
        "id": sid,
        "timestamp": started_at.isoformat(timespec="milliseconds").replace(
            "+00:00", "Z"
        ),
        "cwd": "/tmp/work",
    }
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    return path


def test_detect_session_pi_recent_fresh(
    _clean_env: None, identity_dir: Path
) -> None:
    sid = "pi-fresh-aaaa"
    _write_pi_session(_fake_home(), sid, datetime.now(timezone.utc))
    candidates = detect_session_candidates()
    matches = [c for c in candidates if c.source == "pi-recent"]
    assert len(matches) == 1
    assert matches[0].session_id == sid
    assert matches[0].agent is AgentName.PI
    assert matches[0].verified is False


def test_detect_session_pi_recent_stale_excluded(
    _clean_env: None, identity_dir: Path
) -> None:
    sid = "pi-stale-bbbb"
    _write_pi_session(
        _fake_home(), sid, datetime.now(timezone.utc) - timedelta(hours=2)
    )
    candidates = detect_session_candidates()
    assert [c for c in candidates if c.source == "pi-recent"] == []


def test_detect_session_pi_fallback_fires_under_pi_env(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pi-caller path: agent IS declared (AGENT_NAME=pi), yet no
    env/flag channel exists — the fallback must still fire."""
    monkeypatch.setenv("AGENT_NAME", "pi")
    sid = "pi-envvar-cccc"
    _write_pi_session(_fake_home(), sid, datetime.now(timezone.utc))
    candidates = detect_session_candidates()
    matches = [c for c in candidates if c.source == "pi-recent"]
    assert [c.session_id for c in matches] == [sid]


def test_detect_session_no_pi_guess_for_declared_other_agent(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A declared NON-fallback agent with no flag keeps the honest
    "no heuristic guess" behaviour — the pi fallback stays off."""
    monkeypatch.setenv("AGENT_NAME", "claude")
    sid = "pi-other-dddd"
    _write_pi_session(_fake_home(), sid, datetime.now(timezone.utc))
    assert detect_session_candidates() == []


def test_detect_session_pi_flag_file_shadows_recent(
    _clean_env: None, identity_dir: Path
) -> None:
    """A real per-session flag file (the sh-layer channel) wins: its
    ts_file candidate surfaces and the fallback never fires."""
    sid = "pi-flag-eeee"
    _write_per_session(identity_dir, "pi", sid)
    _write_pi_session(_fake_home(), sid, datetime.now(timezone.utc))
    candidates = detect_session_candidates()
    assert [c.source for c in candidates] == ["ts_file:pi"]
    assert candidates[0].verified is True


def test_detect_session_pi_recent_cap_and_order(
    _clean_env: None, identity_dir: Path
) -> None:
    """Fresh parallel pi sessions each get a candidate, newest first,
    capped at _STORE_RECENT_MAX."""
    from ai_r.session import _STORE_RECENT_MAX

    now = datetime.now(timezone.utc)
    sids = ["pi-cap-1aaa", "pi-cap-2bbb", "pi-cap-3ccc", "pi-cap-4ddd"]
    for i, sid in enumerate(sids):
        _write_pi_session(
            _fake_home(), sid, now - timedelta(seconds=60 - 15 * i)
        )
    candidates = [c for c in detect_session_candidates()
                  if c.source == "pi-recent"]
    assert len(candidates) == _STORE_RECENT_MAX
    assert [c.session_id for c in candidates] == list(reversed(
        sids[1:]
    ))


def test_detect_session_fallback_priority_zcode_before_pi(
    _clean_env: None, identity_dir: Path
) -> None:
    """Unknown caller (the shared MCP daemon): when BOTH stores show
    fresh sessions the deterministic priority order (zcode first) wins
    and only that agent's candidates are emitted."""
    pi_sid = "pi-prio-aaaa"
    zc_sid = "sess_5eee1111-2222-3333-4444-555555555555"
    _write_pi_session(_fake_home(), pi_sid, datetime.now(timezone.utc))
    _write_zcode_rollout(_fake_home(), zc_sid, datetime.now(timezone.utc))
    candidates = detect_session_candidates()
    sources = {c.source for c in candidates}
    assert sources == {"zcode-recent"}
    assert candidates[0].session_id == zc_sid


# ---------------------------------------------------------------------------
# D2: flag-file freshness gate (forensics 2026-09-29)
# ---------------------------------------------------------------------------


def _age_flag(path: Path, seconds: float) -> None:
    """Wind a flag file's mtime back by ``seconds`` (the stale case)."""
    old = datetime.now().timestamp() - seconds
    os.utime(path, (old, old))


def test_stale_flag_dropped_fresh_kept(
    _clean_env: None, identity_dir: Path
) -> None:
    """The daemon scenario: no env at all; a dead session's leftover flag
    (mtime frozen a day ago) must be dropped while the refreshed flag of
    the live session stays — previously readdir order decided, and the
    2026-09-29 forensics caught a 23h-dead session reported as current."""
    stale_sid = "sess_b0ede3c8-0000-4000-8000-000000000001"
    fresh_sid = "sess_2934a4ce-0000-4000-8000-000000000002"
    stale_flag = _write_per_session(identity_dir, "zcode", stale_sid)
    _write_per_session(identity_dir, "zcode", fresh_sid)
    _age_flag(stale_flag, 24 * 3600)
    candidates = detect_session_candidates()
    ids = [c.session_id for c in candidates]
    assert stale_sid not in ids
    assert candidates[0].session_id == fresh_sid
    assert candidates[0].source == "ts_file:zcode"


def test_stale_flag_newest_first_ordering(
    _clean_env: None, identity_dir: Path
) -> None:
    """Two live flags: the most recently refreshed one leads."""
    older_sid = "sess_11111111-0000-4000-8000-000000000001"
    newer_sid = "sess_22222222-0000-4000-8000-000000000002"
    older_flag = _write_per_session(identity_dir, "zcode", older_sid)
    _write_per_session(identity_dir, "zcode", newer_sid)  # written second
    _age_flag(older_flag, 300)  # still inside the default 1h window
    candidates = [
        c for c in detect_session_candidates() if c.agent is AgentName.ZCODE
    ]
    assert [c.session_id for c in candidates] == [newer_sid, older_sid]


def test_all_flags_stale_falls_back_to_store(
    _clean_env: None, identity_dir: Path
) -> None:
    """Stale flags must not suppress the step-6 store-recency fallback:
    with every flag dropped the live store session surfaces."""
    stale_sid = "sess_b0ede3c8-0000-4000-8000-000000000001"
    flag = _write_per_session(identity_dir, "zcode", stale_sid)
    _age_flag(flag, 24 * 3600)
    live_sid = "sess_2934a4ce-0000-4000-8000-000000000002"
    _write_zcode_rollout(_fake_home(), live_sid, datetime.now(timezone.utc))
    candidates = detect_session_candidates()
    assert [c.session_id for c in candidates] == [live_sid]
    assert candidates[0].source == "zcode-recent"


def test_stale_mtime_kept_when_store_confirms_activity(
    _clean_env: None, identity_dir: Path
) -> None:
    """A flag whose mtime is old BUT whose session the store shows written
    right now stays (belt-and-braces for a hook that does not refresh
    mtimes) — with the ts_file provenance, not the heuristic one."""
    sid = "sess_33333333-0000-4000-8000-000000000003"
    flag = _write_per_session(identity_dir, "zcode", sid)
    _age_flag(flag, 2 * 3600)
    _write_zcode_rollout(_fake_home(), sid, datetime.now(timezone.utc))
    candidates = detect_session_candidates()
    assert [c.session_id for c in candidates] == [sid]
    assert candidates[0].source == "ts_file:zcode"
    assert candidates[0].verified is True


def test_flag_gate_disabled_keeps_stale(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AI_R_FLAG_STALE_SEC=0 disables the gate (legacy keep-everything)."""
    monkeypatch.setenv("AI_R_FLAG_STALE_SEC", "0")
    stale_sid = "sess_44444444-0000-4000-8000-000000000004"
    flag = _write_per_session(identity_dir, "zcode", stale_sid)
    _age_flag(flag, 48 * 3600)
    candidates = detect_session_candidates()
    assert [c.session_id for c in candidates] == [stale_sid]


def test_resolve_flag_stale_sec_matrix() -> None:
    from ai_r.session import (
        DEFAULT_FLAG_STALE_SEC,
        FLAG_STALE_SEC_ENV,
        resolve_flag_stale_sec,
    )

    assert resolve_flag_stale_sec({}) == DEFAULT_FLAG_STALE_SEC
    assert resolve_flag_stale_sec({FLAG_STALE_SEC_ENV: ""}) == (
        DEFAULT_FLAG_STALE_SEC
    )
    assert resolve_flag_stale_sec({FLAG_STALE_SEC_ENV: " 120 "}) == 120.0
    assert resolve_flag_stale_sec({FLAG_STALE_SEC_ENV: "0"}) is None
    assert resolve_flag_stale_sec({FLAG_STALE_SEC_ENV: "-5"}) is None
    with pytest.raises(ValueError, match=FLAG_STALE_SEC_ENV):
        resolve_flag_stale_sec({FLAG_STALE_SEC_ENV: "soon"})


def test_detect_session_declared_agent_does_not_leak_foreign_flags(
    _clean_env: None, identity_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L-28 Case A: declared OPENCODE=1 with no opencode flag must never inherit a fresh zcode flag/current."""
    monkeypatch.setenv("OPENCODE", "1")
    zcode_sid = "sess_a59b49fa-7b29-49eb-bcc3-9bfe9cb10980"
    _write_per_session(identity_dir, "zcode", zcode_sid)
    _write_flag(identity_dir, "zcode", zcode_sid)
    assert detect_session_candidates() == []

