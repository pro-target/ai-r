"""Bounded mention graph and task ordering."""
from types import SimpleNamespace

from ai_r import dossier_chain as chain

A, B, C, D = ["ses_" + x * 12 for x in "abcd"]


def _event(sid, day, text, i=0):
    return SimpleNamespace(session_id=sid, ts=f"2026-01-{day:02d}T00:00:00+00:00",
                           id=f"{sid}:{i}", text=text, body=None, type="user_turn",
                           agent="claude")


def _fixture(monkeypatch, rows):
    calls = []
    def events(agent, *, session=None):
        calls.append(session)
        return (r for r in rows if session is None or r.session_id in session)
    monkeypatch.setattr(chain, "iter_events", events)
    monkeypatch.setattr(chain, "_candidate_batches", lambda agent, roots, *args: {
        "claude": sorted({r.session_id for r in rows} - roots)})
    return calls


def test_directions_order_and_private_content(monkeypatch):
    rows = [_event(A, 2, B), _event(B, 1, "private text"), _event(C, 3, A),
            _event(D, 4, C)]
    calls = _fixture(monkeypatch, rows)
    result = chain.build_chain([A, B], agent="claude", chain_hops=2, redact=True)
    assert result["proposed_order"]["proposal"] == [B, A]
    assert not result["proposed_order"]["conflict"]
    assert [(r["session_id"], r["direction"], r["hop"]) for r in result["chain"]] == [
        (C, "inbound", 1), (D, "inbound", 2)]
    assert result["chain"][0]["fresher_continuation"]
    assert "private text" not in str(result)
    assert calls == [[A, B], [C, D]]


def test_zero_hops_uses_only_requested_sessions_and_flags_conflict(monkeypatch):
    calls = _fixture(monkeypatch, [_event(A, 1, B), _event(B, 2, "ok")])
    result = chain.build_chain([A, B], agent="claude", chain_hops=0, redact=True)
    assert result["proposed_order"]["conflict"]
    assert not result["chain"]
    assert None not in calls


def test_scan_budget_and_unresolved_mentions(monkeypatch):
    _fixture(monkeypatch, [_event(A, 2, B), _event(B, 1, C), _event(D, 4, "")])
    monkeypatch.setattr(chain, "_SCAN_EVENTS", 2)
    result = chain.build_chain([A], agent="claude", chain_hops=2, redact=True)
    assert result["chain_truncated"]
    assert [r["session_id"] for r in result["chain"]] == [B]
    assert "scan_event_limit" in result["flags"]


def test_recent_candidates_prioritize_outbound_and_flag_partial(tmp_sessions_dir, monkeypatch):
    import json
    root = tmp_sessions_dir / ".claude/projects/demo"
    root.mkdir(parents=True)
    for sid, day, text in [(A, 3, B), (B, 1, "older target"), (C, 4, A), (D, 2, A)]:
        row = {"type": "user", "sessionId": sid, "timestamp": f"2026-01-{day:02d}T00:00:00Z",
               "message": {"role": "user", "content": text}}
        (root / f"{sid}.jsonl").write_text(json.dumps(row) + "\n")
    monkeypatch.setattr(chain, "_SCAN_SESSIONS", 2)
    result = chain.build_chain([A], agent="claude", chain_hops=1, redact=True)
    assert {r["session_id"] for r in result["chain"]} == {B, C}
    assert result["chain_truncated"]
    assert "scan_session_limit" in result["flags"]


def test_mutual_mentions_keep_both_edges_and_respect_hop_limit(monkeypatch):
    _fixture(monkeypatch, [_event(A, 1, B), _event(B, 2, A + " " + C), _event(C, 3, "")])
    result = chain.build_chain([A], agent="claude", chain_hops=1, redact=True)
    assert [r["session_id"] for r in result["chain"]] == [B]
    assert result["chain_edges"] == [
        {"source": A, "target": B, "event_id": f"{A}:0"},
        {"source": B, "target": A, "event_id": f"{B}:0"},
    ]
    assert "chain_hop_limit" in result["flags"]

    monkeypatch.setattr(chain, "_EDGE_LIMIT", 1)
    capped = chain.build_chain([A], agent="claude", chain_hops=2, redact=True)
    assert len(capped["chain_edges"]) == 1
    assert capped["chain_truncated"] and "mention_edge_limit" in capped["flags"]
