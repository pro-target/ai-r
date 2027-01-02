"""Regression checks for the exact-match rejection shortcut."""

from unittest.mock import patch

import pytest

from ai_r.quotes import find_verbatim_quote, quotes
from tests.test_quotes import _codex_selections, _user, _write_claude


def test_disjoint_passages_skip_pairwise_character_diff():
    with patch("difflib.SequenceMatcher", side_effect=AssertionError("unnecessary diff")):
        assert find_verbatim_quote("abc " * 1000, "xyz " * 1000) is None


@pytest.mark.parametrize("minimum", [1, 2, 39, 40, 41])
def test_threshold_match_survives_every_anchor_offset(minimum):
    shared = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcde"[:minimum]
    for offset in range(minimum):
        user = "!" * offset + shared + "?"
        source = "..." + shared + "..."
        assert find_verbatim_quote(user, source, minimum) == (
            minimum, shared, ("!" * offset + " … ?").strip()
        )


@pytest.mark.parametrize("scoped", [False, True])
def test_sessions_with_the_same_id_keep_their_own_selections(tmp_sessions_dir, scoped):
    text = "\n# Selected text:\n\n## Selection 1\nBlue\n\n## My request for Codex:\nWhy?\n"
    sid = _codex_selections(tmp_sessions_dir, [text])
    _write_claude(tmp_sessions_dir, sid, [_user("No selection", "2026-07-09T10:00:00Z", sid)])
    result = quotes(session=sid if scoped else None, source_kind="structured")
    assert [(r["agent"], r["quote"]) for r in result["quotes"]] == [("codex", "Blue")]


def test_empty_scoped_quotes_diagnose_only_requested_sessions(tmp_sessions_dir, monkeypatch):
    from ai_r.parsers import claude

    quote_session = "test-scoped-quotes"
    _write_claude(tmp_sessions_dir, quote_session, [_user("No quotes", "2026-07-09T10:00:00Z", quote_session)])

    def no_inventory(*args, **kwargs):
        pytest.fail("a scoped quote query must not enumerate the whole corpus")

    monkeypatch.setattr(claude, "list_sessions", no_inventory)
    result = quotes(agent="claude", session=[quote_session, "unknown"], source_kind="structured")
    assert result["count"] == 0
    diag = result["diagnostics"]
    assert diag["corpus"]["sessions"] == 1
    assert any("some requested session uuid(s) are absent" in h and "unknown" in h
               for h in diag["hints"])
    mixed = quotes(session=quote_session, source_kind="structured")["diagnostics"]
    assert mixed["corpus"]["sessions"] == 1
    assert [(r["agent"], r["sessions"]) for r in mixed["scanned"] if r["sessions"]] == [
        ("claude", 1)
    ]
    missing = quotes(agent="claude", session="unknown")["diagnostics"]
    assert missing["scanned"][0]["source_found"]
    assert "none of the requested sessions" in missing["scanned"][0]["hint"]
