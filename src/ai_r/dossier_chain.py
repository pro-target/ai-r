"""Bounded session mention graph over normalized events."""
from __future__ import annotations

from collections import defaultdict
from heapq import nlargest
import re
from typing import Any

from ai_r.events.model import iter_events
from ai_r.parsers import PARSERS, cached_list_sessions, target_agents

_UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_SESSION = re.compile(r"(?<![\w-])(?:sess_" + _UUID + "|" + _UUID
                      + r"|ses_[a-zA-Z0-9]+|agent-[0-9a-fA-F]{7,32})(?![\w-])")
_SCAN_SESSIONS = 24
_SCAN_EVENTS = 5000
_TEXT_CHARS = 65536
_EDGE_LIMIT = 1024
_ROW_LIMIT = 64


def _candidate_batches(agent: str | None, roots: set[str], mentions: set[str],
                       flags: set[str]) -> dict[str, list[str]]:
    """Prioritize explicit outbound references, then recent inventory entries."""
    ranked: list[tuple[bool, float, str, str]] = []
    for name in target_agents(agent):
        try:
            sessions = cached_list_sessions(name, PARSERS[name])
        except (OSError, ValueError):
            flags.add("inventory_unavailable")
            continue
        ranked.extend((s.uuid in mentions, s.date.timestamp(), name.value.lower(), s.uuid)
                      for s in sessions if s.uuid not in roots)
    if len(ranked) > _SCAN_SESSIONS:
        flags.add("scan_session_limit")
    batches: dict[str, list[str]] = defaultdict(list)
    for _, _, agent_name, sid in nlargest(_SCAN_SESSIONS, ranked):
        batches[agent_name].append(sid)
    return batches


def _collect(events: Any, meta: dict, edges: dict, flags: set[str],
             remaining: int) -> int:
    for event in events:
        if remaining == 0:
            flags.add("scan_event_limit")
            break
        remaining -= 1
        src = event.session_id
        meta.setdefault(src, (event.agent, event.ts))
        for value in (event.text, event.body):
            if not value:
                continue
            if len(value) > _TEXT_CHARS:
                flags.add("mention_text_limit")
            for hit in _SESSION.finditer(value[:_TEXT_CHARS + 1]):
                if hit.end() > _TEXT_CHARS:
                    continue
                dst = hit.group()
                if '-' in dst:
                    dst = dst.lower()
                if dst == src or (src, dst) in edges:
                    continue
                if len(edges) >= _EDGE_LIMIT:
                    flags.add("mention_edge_limit")
                    continue
                edges[src, dst] = event.id
    return remaining


def _order(ids: list[str], meta: dict, edges: dict) -> dict:
    def date(sid: str) -> str:
        return meta.get(sid, (None, None))[1] or ""
    ordered = sorted(ids, key=lambda sid: (not date(sid), date(sid), sid))
    notes = []
    if len(ids) > 1:
        if len({date(s) for s in ids}) != len(ids) or any(not date(s) for s in ids):
            notes.append("missing_or_tied_first_timestamp")
        if any(src in ids and dst in ids and date(src) <= date(dst) for src, dst in edges):
            notes.append("mention_conflicts_with_first_timestamp")
    return {"proposal": ordered, "basis": "ambiguous" if notes else (
        "first_event+mentions" if len(ids) > 1 else "single-session"),
        "conflict": bool(notes), "notes": notes}


def _walk(ids: list[str], meta: dict, edges: dict, hops: int, flags: set[str]) -> list[dict]:
    adjacent: dict[str, list] = defaultdict(list)
    for (src, dst), event_id in edges.items():
        adjacent[src].append((dst, "outbound", event_id))
        adjacent[dst].append((src, "inbound", event_id))
    visited = set(ids)
    frontier = sorted(visited)
    rows: list[dict] = []
    for hop in range(1, hops + 1):
        new = []
        for via in frontier:
            for sid, direction, event_id in sorted(adjacent[via]):
                if sid in visited:
                    continue
                if sid not in meta:
                    flags.add("unresolved_mention")
                    continue
                if len(rows) == _ROW_LIMIT:
                    flags.add("chain_row_limit")
                    return rows
                visited.add(sid)
                new.append(sid)
                agent, date = meta[sid]
                before = meta.get(via, (None, None))[1]
                rows.append({"session_id": sid, "hop": hop, "via": via, "agent": agent,
                             "date": date, "direction": direction, "event_id": event_id,
                             "fresher_continuation": bool(direction == "inbound" and
                                                         before and date and date > before)})
        frontier = new
    if hops and any(sid not in visited for node in frontier for sid, _, _ in adjacent[node]):
        flags.add("chain_hop_limit")
    return rows


def build_chain(session_ids: list[str], *, agent: str | None, chain_hops: int,
                redact: bool) -> dict:
    """Scan requested inputs and a bounded sample for incoming references.

    Output consists of identifiers, provenance, timestamps and categorical flags.
    A fresher reader is a candidate continuation, not evidence of shared work.
    """
    if isinstance(chain_hops, bool) or not isinstance(chain_hops, int) or not 0 <= chain_hops <= 8:
        raise ValueError("chain_hops must be an integer from 0 through 8")
    ids = list(dict.fromkeys(session_ids))
    meta: dict = {}
    edges: dict = {}
    flags: set[str] = set()
    remaining = _collect(iter_events(agent, session=ids), meta, edges, flags, _SCAN_EVENTS)
    if chain_hops and not remaining:
        flags.add("scan_event_limit")
    if chain_hops and remaining:
        batches = _candidate_batches(agent, set(ids), {dst for _, dst in edges}, flags)
        for name, candidates in batches.items():
            if not remaining:
                flags.add("scan_event_limit")
                break
            remaining = _collect(iter_events(name, session=candidates), meta, edges, flags, remaining)
            if any(sid not in meta for sid in candidates):
                flags.add("unreadable_or_empty_session")
    if any(sid not in meta for sid in ids):
        flags.add("missing_input_events")
    rows = _walk(ids, meta, edges, chain_hops, flags)
    visited = set(ids).union(row["session_id"] for row in rows)
    chain_edges = [{"source": src, "target": dst, "event_id": event_id}
                   for (src, dst), event_id in sorted(edges.items())
                   if src in visited and dst in visited]
    return {"chain": rows, "chain_edges": chain_edges,
            "chain_truncated": bool(flags), "flags": sorted(flags),
            "proposed_order": _order(ids, meta, edges)}
