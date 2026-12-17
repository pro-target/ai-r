"""Reconcile Codex request counters without adding cache or child usage twice."""

import json

import pytest

from ai_r.parsers import codex
from ai_r.tokens import session_tokens


def counts(n):
    return dict(
        input_tokens=10 * n,
        cached_input_tokens=8 * n,
        output_tokens=3 * n,
        reasoning_output_tokens=n,
        total_tokens=13 * n,
    )


def request(rid, n, **extra):
    payload = dict(response_id=rid, usage=counts(n), thread_id="own", session_id="root")
    return dict(type="token_usage_record", payload={**payload, **extra})


def snapshot(n):
    return dict(
        type="event_msg", payload=dict(type="token_count", info=dict(total_token_usage=counts(n)))
    )


COMPACT = dict(type="compacted", payload={})


def read(tmp_path, monkeypatch, rows):
    monkeypatch.setenv("AI_R_HOME", str(tmp_path))
    path = tmp_path / ".codex/sessions/rollout-own.jsonl"
    path.parent.mkdir(parents=True)
    header = dict(type="session_meta", payload=dict(id="own"))
    path.write_text("\n".join(map(json.dumps, [header, *rows])))
    return session_tokens(codex.read_session("own"), messages=[])


@pytest.mark.parametrize("cumulative", [4, 7])
def test_compaction_reconciles_once(tmp_path, monkeypatch, cumulative):
    rows = [
        request("a", 1),
        COMPACT,
        request("a", 1),
        request("b", 2),
        COMPACT,
        request("foreign", 99, thread_id="child"),
        request("review", 99, guardian={}),
        request("c", 4, thread_token_usage=counts(7)),
        snapshot(cumulative),
    ]
    assert read(tmp_path, monkeypatch, rows) == {
        "input": 70,
        "cache_read": 56,
        "output": 21,
        "reasoning": 7,
        "total": 91,
        "cache_write": None,
        "source": "exact",
    }


@pytest.mark.parametrize(
    "bad",
    [
        request("a", 2),
        request("", 1),
        request("b", 2, usage=dict(counts(2), cached_input_tokens=90)),
        request("c", 1, thread_token_usage=counts(999)),
    ],
)
def test_unverified_compaction_is_not_exact(tmp_path, monkeypatch, bad):
    result = read(tmp_path, monkeypatch, [request("a", 1), COMPACT, bad, snapshot(1)])
    assert result["source"] is None and result["total"] is None


def test_ordinary_cumulative_unchanged(tmp_path, monkeypatch):
    assert read(tmp_path, monkeypatch, [request("a", 1), snapshot(1)])["total"] == 13


@pytest.mark.parametrize("thread", [None, counts(9)])
def test_unconfirmed_gap_does_not_claim_exact(tmp_path, monkeypatch, thread):
    rows = [request("a", 1), COMPACT, request("b", 2, thread_token_usage=thread), snapshot(2)]
    assert read(tmp_path, monkeypatch, rows)["source"] is None


def test_foreign_snapshot_cannot_override_local_total(tmp_path, monkeypatch):
    foreign = snapshot(99)
    foreign["payload"]["thread_id"] = "other"
    rows = [request("a", 1, thread_token_usage=counts(1)), COMPACT, snapshot(1), foreign]
    assert read(tmp_path, monkeypatch, rows)["total"] == 13
