"""Deterministic session audit inventory assembled from the event stream."""
from __future__ import annotations

import hashlib
import json
import os
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

from ai_r.audit_brief import _resolve_session
from ai_r.events import query
from ai_r.events._common import resolve_tool
from ai_r.parsers import iso
from ai_r.parsers._common import _qa_pairs_from_result_text, _TITLE_MAX_LEN, cached_read_messages
from ai_r.parsers.models import Session
from ai_r.redact import redact_value
from ai_r.session_stats import children_of

Row = dict[str, Any]
_ASK = {"askuserquestion", "request_user_input", "request_user_input_async", "question"}


def _title(value: str | None, redact: bool) -> str | None:
    if redact and value and len(value) >= _TITLE_MAX_LEN:
        return None
    return value


def _turn(row: Row) -> Row:
    text = row.get("text") or ""
    origin = row.get("origin") or "ambiguous"
    entry = {
        "id": row["id"], "sha256": row["sha256"], "ts": row["ts"],
        "key": row["session_id"][:8] + ":" + row["id"].rsplit(":", 1)[1],
        "message_index": row["message_index"], "origin": origin,
        "chars": len(text), "preview": text[:160],
        "body_required": len(text) > 600,
    }
    if len(text) <= 600:
        entry["_body"] = text
    return entry


def _root(file: str, project: str | None) -> str:
    path = Path(file)
    if not path.is_absolute():
        path = Path(project or "") / path
    path = Path(os.path.normpath(path))
    if project and path.is_relative_to(project):
        return project
    return str(path.parent)


def _repos(events: list[Row], project: str | None) -> Row:
    roots: dict[str, list[str]] = {}
    for row in events:
        if row.get("tool_kind") in {"edit", "write"}:
            file = row.get("file")
            if file:
                roots.setdefault(_root(file, project), []).append(file)
    result: Row = {"major": [], "minor": []}
    for root, files in sorted(roots.items()):
        entry = {"root": root, "basis": "recorded_project" if root == project else "file_parent",
                 "edit_events": len(files), "files": sorted(set(files))}
        major = root == project or len(files) >= 3 or len(set(files)) >= 2
        result["major" if major else "minor"].append(entry)
    return result


def _ask_pairs(messages: list[Any], sid: str, redact: bool, turns: list[Row]) -> list[Row]:
    calls: dict[str, Row] = {}
    ambiguous: set[str] = set()
    unlinked = []
    answered = []
    linked_ids = set()
    keys = {t["message_index"]: t["key"] for t in turns}
    for index, msg in enumerate(messages):
        for call in msg.tool_use:
            if str(call.get("name", "")).rsplit(".", 1)[-1].lower() in _ASK:
                item = {"tool_use_id": call.get("tool_use_id"), "message_index": index, "question_preview": str(call.get("input") or ""),
                        "_answer_text": None, "answer_key": None}
                call_id = call.get("tool_use_id")
                if call_id in calls:
                    ambiguous.add(call_id)
                    previous = calls.pop(call_id)
                    if call_id not in linked_ids:
                        unlinked.append(previous)
                if call_id and call_id not in ambiguous:
                    calls[call_id] = item
                else:
                    unlinked.append(item)
        correlations: dict[tuple[str, str], deque[str]] = defaultdict(deque)
        ids = set()
        for r in msg.tool_result:
            rid = r.get("tool_use_id")
            if rid in calls:
                ids.add(rid)
                for key in _qa_pairs_from_result_text(r.get("content")):
                    correlations[key].append(rid)
        for qa in msg.qa:
            candidates = correlations[(qa["question"], qa.get("answer", ""))]
            call_id = msg.extra.get("qa_tool_use_id")
            if call_id not in calls:
                call_id = candidates.popleft() if candidates else next(iter(ids)) if len(ids) == 1 else None
            if call_id:
                linked_ids.add(call_id)
            answered.append({"message_index": calls[call_id]["message_index"] if call_id else index,
                             "answer_message_index": index, "answer_key": keys.get(index),
                             "tool_use_id": call_id, "question_preview": qa["question"],
                             "_answer_text": qa.get("answer"), "options": qa.get("options", ())})
    pairs = answered + unlinked + [r for k, r in calls.items() if k not in linked_ids]
    pairs.sort(key=lambda p: p["message_index"])
    for n, pair in enumerate(pairs, 1):
        question = pair["question_preview"]
        pair["question_preview"] = (redact_value(question)[0] if redact else question)[:240]
        pair["id"] = f"ask-{sid[:8]}-{n}"
    return pairs


def _roster(sess: Session, events: list[Row], messages: list[Any], flags: list[str], redact: bool) -> Row:
    agent = sess.agent.value.lower()
    children = children_of(sess.uuid, agent=agent)
    by_id = {child.uuid: {"uuid": child.uuid, "agent": agent, "title": _title(child.title, redact)}
             for child in children}
    fs_count = None
    mismatch = False
    if agent == "claude":
        root = Path(sess.path).with_suffix("") / "subagents"
        fs_ids: set[str] | None = None
        try:
            fs_ids = {p.stem for p in root.iterdir()
                      if p.name.startswith("agent-") and p.suffix == ".jsonl" and p.is_file()}
        except FileNotFoundError:
            fs_ids = set()
        except OSError:
            flags.append(f"filesystem_roster_unavailable:{sess.uuid}")
        if fs_ids is not None:
            fs_count = len(fs_ids)
            mismatch = fs_ids != set(by_id)
            for sid in fs_ids:
                by_id.setdefault(sid, {"uuid": sid, "agent": agent, "source": "filesystem"})
    raw = sum(resolve_tool(str(t.get("name") or ""), t.get("input"))[0] == "task"
              for msg in messages for t in msg.tool_use)
    spawn = sum(e.get("tool_kind") == "task" for e in events)
    counts = {len(children), raw, spawn}
    if fs_count is not None:
        counts.add(fs_count)
    mismatch = mismatch or len(counts) > 1
    if mismatch:
        flags.append(f"roster_mismatch:{sess.uuid}")
    return {"roster": [by_id[sid] for sid in sorted(by_id)], "rollup_count": len(children),
            "fs_count": fs_count, "raw_spawn_count": raw, "spawn_call_count": spawn,
            "roster_mismatch": mismatch}


def _block(session: str, agent: str | None, redact: bool, flags: list[str]) -> Row:
    sess, parser = _resolve_session(session, agent, redact=redact)
    name = sess.agent.value.lower()
    rows = query(session=[sess.uuid], agent=name, redact=redact)
    messages = cached_read_messages(sess.agent.value, parser, sess.uuid, session_path=str(sess.path))
    turns = [_turn(e) for e in rows if e["type"] == "user_turn"]
    plan = [e for e in rows if e["type"] == "plan_event"]
    titles = [{"id": e["id"], "sha256": e["sha256"], "title": e.get("text"),
               "refs": e["refs"]} for e in plan]
    counts = {kind + "_turns": sum(t["origin"] == kind for t in turns)
              for kind in ("human", "harness", "ambiguous")}
    return {
        "uuid": sess.uuid, "uuid8": sess.uuid[:8], "agent": name, "title": _title(sess.title, redact),
        "created_at": next((e["ts"] for e in rows if e.get("ts")), None),
        "last_at": iso(sess.date), "message_count": sess.message_count, "models": list(sess.models),
        "project_dir": sess.project_dir, "empty_shell": not rows,
        "counters": {"raw_user_turns": len(turns), **counts}, "user_turns": turns,
        "ask_pairs": _ask_pairs(messages, sess.uuid, redact, turns),
        "subagents": _roster(sess, rows, messages, flags, redact), "repos": _repos(rows, sess.project_dir),
        "plans": {"titles": titles, "count": len(titles)},
    }


def _estimate(value: Row) -> int:
    return (len(json.dumps(value, ensure_ascii=False, indent=2)) + 4) // 4


def _fit(result: Row, budget: int) -> Row:
    report = {"limit_tokens": budget, "estimated_tokens": 0, "over_budget": False}
    result["budget"] = report
    if _estimate(result) > budget:
        for block in result["sessions"]:
            for turn in block["user_turns"]:
                if "_body" in turn:
                    del turn["_body"]
                    turn["body_required"] = True
        result["dossier_truncated"] = True
        result["flags"].append("turn_bodies_on_demand")
    if _estimate(result) > budget:
        for block in result["sessions"]:
            for turn in block["user_turns"]:
                turn.pop("preview", None)
                turn["body_required"] = True
        result["flags"].append("turn_previews_on_demand")
    if _estimate(result) > budget:
        for block in result["sessions"]:
            for pair in block["ask_pairs"]:
                pair.pop("options", None)
                pair.pop("_answer_text", None)
            for plan in block["plans"]["titles"]:
                plan.pop("refs", None)
                plan.pop("title", None)
        result["flags"].append("ask_and_plan_details_on_demand")
    if _estimate(result) > budget and (result["chain"] or result.get("chain_edges")):
        result["chain"] = []
        result["chain_edges"] = []
        result["chain_truncated"] = True
        result["flags"].append("chain_details_omitted_for_budget")
    report["over_budget"] = _estimate(result) > budget
    while report["estimated_tokens"] != _estimate(result):
        report["estimated_tokens"] = _estimate(result)
    if report["estimated_tokens"] > budget:
        report["over_budget"] = True
    return result


def _unique_keys(blocks: dict[str, Row], redact: bool) -> None:
    prefixes = Counter(sid[:8] for sid in blocks)
    for sid, block in blocks.items():
        prefix = sid if prefixes[sid[:8]] > 1 else sid[:8]
        if redact and redact_value(sid)[1]:
            prefix = "redacted-" + hashlib.sha256(sid.encode()).hexdigest()
        block["uuid8"] = prefix
        keys = {}
        for turn in block["user_turns"]:
            key = prefix + ":" + turn["id"].rsplit(":", 1)[1]
            keys[turn["key"]] = key
            turn["key"] = key
        for index, pair in enumerate(block["ask_pairs"], 1):
            pair["id"] = f"ask-{prefix}-{index}"
            pair["answer_key"] = keys.get(pair["answer_key"])


def dossier(session: str | list[str], *, agent: str | None = None, chain_hops: int = 2,
            budget_tokens: int = 30000, redact: bool = True) -> Row:
    """Collect evidence for one or more sessions; event IDs support get_body lookups."""
    ids = [session] if isinstance(session, str) else session
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i.strip() for i in ids):
        raise ValueError("session must be a nonempty ID or list of IDs")
    if type(chain_hops) is not int or not 0 <= chain_hops <= 8:
        raise ValueError("chain_hops must be an integer from 0 through 8")
    if type(budget_tokens) is not int or budget_tokens < 1:
        raise ValueError("budget_tokens must be a positive integer")
    if type(redact) is not bool:
        raise ValueError("redact must be a boolean")
    from ai_r.dossier_chain import build_chain

    flags: list[str] = []
    blocks: dict[str, Row] = {}
    for sid in dict.fromkeys(ids):
        block = _block(sid, agent, redact, flags)
        blocks[block["uuid"]] = block
    links = build_chain(list(blocks), agent=agent, chain_hops=chain_hops, redact=redact)
    _unique_keys(blocks, redact)
    sessions = list(blocks.values())
    children = sessions[0]["subagents"]
    lite = (len(sessions) == 1 and len(sessions[0]["user_turns"]) < 50
            and not children["roster"] and not children["spawn_call_count"]
            and not children["raw_spawn_count"] and not children["roster_mismatch"]
            and not flags and not links["chain_truncated"] and len(links["chain"]) <= 1)
    result = {**links, "dossier_version": 1, "uuids": list(blocks), "primary_uuid": next(iter(blocks)),
              "sessions": sessions, "profile": "lite" if lite else "full",
              "flags": sorted(set(flags + links["flags"])), "dossier_truncated": False}
    return _fit(redact_value(result)[0] if redact else result, budget_tokens)
