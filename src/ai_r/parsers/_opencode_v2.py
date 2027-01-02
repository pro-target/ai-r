"""OpenCode v2.4.3 schema reader (``session_v2``, ``session_message``, ``session_part``)."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from ._common import _qa_from_structured_answers
from ._opencode_db import (
    _EPOCH_ZERO, _RowLoss, _epoch_ms_to_datetime, _json_or_none, _normalize_tokens, _stringify,
)
from ..redact import truncate_title
from .models import AgentName, Message, Session
from ..user_refs import make_user_ref

_TITLE_MAX_LEN = 100
_V2_ROLES = ("user", "assistant", "tool")
_V2_COLS = (
    "id", "parent_id", "title", "directory", "time_created", "time_updated",
    "model", "idle_outcome", "tokens_input", "tokens_output",
    "tokens_reasoning", "tokens_cache_read", "tokens_cache_write",
)


def has_table(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _v2_select_expr(conn: sqlite3.Connection) -> str:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(session_v2)")}
    return ", ".join(c if c in cols else f"NULL AS {c}" for c in _V2_COLS)


def _extract_model(raw: object) -> Optional[str]:
    if isinstance(raw, dict):
        mid = raw.get("id") or raw.get("modelID")
        return mid.strip() if isinstance(mid, str) and mid.strip() else None
    if isinstance(raw, str):
        s = raw.strip()
        if s.startswith("{"):
            return _extract_model(_json_or_none(s))
        return s or None
    return None


def _v2_bulk_meta(
    cur: sqlite3.Cursor, col: str, val: Optional[str]
) -> Tuple[Dict[str, int], Dict[str, List[str]]]:
    join = " JOIN session_v2 s ON s.id = m.session_id" if col == "s.parent_id" else ""
    where_c = f" AND {col} = ?" if val is not None else ""
    p = (val,) if val is not None else ()
    counts = {
        sid: int(cnt)
        for sid, cnt in cur.execute(
            f"SELECT m.session_id, COUNT(*) FROM session_message m{join} "
            f"WHERE lower(m.type) IN ('user', 'assistant', 'tool'){where_c} GROUP BY m.session_id",
            p,
        )
    }
    models: Dict[str, List[str]] = {}
    q = (
        f"SELECT m.session_id, m.data FROM session_message m{join} "
        f"WHERE lower(m.type) = 'assistant'{where_c} "
        "ORDER BY m.session_id, m.seq, m.time_created, m.id"
    )
    for sid, blob in cur.execute(q, p):
        data = _json_or_none(blob) or {}
        m = _extract_model(data.get("model")) or _extract_model(data.get("modelID"))
        if m:
            lst = models.setdefault(sid, [])
            if m not in lst:
                lst.append(m)
    return counts, models


def _row_to_v2_session(
    row: sqlite3.Row, db_path: str, msg_count: int, models: Tuple[str, ...]
) -> Session:
    title = row["title"]
    clean_title = (title.strip() if isinstance(title, str) else "") or "Untitled"
    raw_dir = row["directory"]
    directory = raw_dir if isinstance(raw_dir, str) and raw_dir.strip() else None
    pid = row["parent_id"]
    parent = pid if isinstance(pid, str) and pid else None
    tc, tu = row["time_created"], row["time_updated"]
    extra: Dict[str, Any] = {"time_created": tc, "time_updated": tu, "schema": "v2"}
    outcome = row["idle_outcome"]
    if isinstance(outcome, str) and outcome.strip():
        extra["idle_outcome"] = outcome.strip()
    return Session(
        uuid=row["id"], agent=AgentName.OPENCODE, title=truncate_title(clean_title, _TITLE_MAX_LEN),
        date=_epoch_ms_to_datetime(tu or tc or 0) or _EPOCH_ZERO, path=db_path,
        message_count=msg_count, parent_uuid=parent,
        kind="subagent" if parent else "agent", project_dir=directory,
        launch_surface=None, models=models, extra=extra,
    )


def v2_session_exists(conn: sqlite3.Connection, uuid: str) -> bool:
    if not has_table(conn, "session_v2"):
        return False
    return conn.execute("SELECT 1 FROM session_v2 WHERE id = ?", (uuid,)).fetchone() is not None


def _reconcile_histories(conn: sqlite3.Connection, sessions: List[Session], has_msg: bool) -> List[Session]:
    """Recover a legacy suffix only after matching the ordered visible prefix."""
    if not has_table(conn, "message"):
        return sessions
    columns = {r[1] for r in conn.execute("PRAGMA table_info(message)")}
    if not {"id", "session_id", "data", "time_created"} <= columns:
        return sessions
    updated_column = "time_updated" if "time_updated" in columns else "time_created"
    result = []
    for start in range(0, len(sessions), 400):
        batch = sessions[start:start + 400]
        ids = [s.uuid for s in batch]
        placeholders = ",".join("?" for _ in ids)
        prefix: dict[str, list[tuple[str, str]]] = {}
        if has_msg:
            for sid, mid, role in conn.execute(
                f"SELECT session_id,id,lower(type) FROM session_message WHERE session_id IN ({placeholders}) "
                "AND lower(type) IN ('user','assistant','tool') ORDER BY session_id,seq,time_created,id", ids
            ):
                prefix.setdefault(sid, []).append((mid, role))
        legacy: dict[str, list[tuple[str, str, Optional[str], int]]] = {}
        # Project only role/model in SQLite. Keep the Python decoder as a
        # fallback for installations built without JSON support.
        source = (f" FROM message WHERE session_id IN ({placeholders}) "
                  "ORDER BY session_id,time_created,id")
        try:
            metadata = conn.execute(
                "SELECT session_id,id,CASE WHEN json_valid(data) THEN lower(json_extract(data,'$.role')) END,"
                f"CASE WHEN json_valid(data) THEN json_extract(data,'$.modelID') END,{updated_column}" + source,
                ids,
            )
            for sid, mid, role, model, updated in metadata:
                if role in _V2_ROLES:
                    name = _extract_model(model) if role == "assistant" else None
                    legacy.setdefault(sid, []).append((mid, role, name, updated))
        except sqlite3.OperationalError as exc:
            if "no such function" not in str(exc):
                raise
            for sid, mid, blob, updated in conn.execute(
                f"SELECT session_id,id,data,{updated_column}" + source, ids
            ):
                data = _json_or_none(blob) or {}
                role = data.get("role")
                if isinstance(role, str) and role.lower() in _V2_ROLES:
                    model = _extract_model(data.get("modelID")) if role.lower() == "assistant" else None
                    legacy.setdefault(sid, []).append((mid, role.lower(), model, updated))
        for item in batch:
            old = legacy.get(item.uuid, [])
            new = prefix.get(item.uuid, [])
            common = min(len(old), len(new))
            agrees = all(old[i][:2] == new[i] for i in range(common))
            if old and not agrees:
                item.extra["history_warning"] = "schemas_diverge"
            elif len(old) > len(new):
                tail = old[len(new):]
                models = tuple(dict.fromkeys((*item.models, *(row[2] for row in tail if row[2]))))
                updated = max((r[3] for r in tail if isinstance(r[3], int)), default=0)
                date = max(item.date, _epoch_ms_to_datetime(updated) or item.date)
                item.extra.update(history_warning="legacy_tail_recovered", recovered_messages=len(tail))
                if date > item.date:
                    item.extra["time_updated"] = updated
                item = replace(item, models=models, date=date, message_count=len(old))
            result.append(item)
    return result


def _v2_fetch_sessions(
    conn: sqlite3.Connection, db_path: str, *, where: str = "", params: tuple = (),
    meta_col: str = "", meta_val: Optional[str] = None,
) -> List[Session]:
    if not has_table(conn, "session_v2"):
        return []
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        f"SELECT {_v2_select_expr(conn)} FROM session_v2{where} ORDER BY time_updated DESC",
        params,
    ).fetchall()
    if not rows:
        return []
    has_msg = has_table(conn, "session_message")
    counts, models_map = _v2_bulk_meta(conn.cursor(), meta_col, meta_val) if has_msg else ({}, {})
    out: List[Session] = []
    for r in rows:
        sid = r["id"]
        models = tuple(models_map.get(sid) or (([fb] if (fb := _extract_model(r["model"])) else [])))
        out.append(_row_to_v2_session(r, db_path, counts.get(sid, 0), models))
    return _reconcile_histories(conn, out, has_msg)


def v2_list_sessions(
    conn: sqlite3.Connection, db_path: str, *, parent_id: Optional[str] = None
) -> List[Session]:
    if parent_id is not None:
        return _v2_fetch_sessions(
            conn, db_path, where=" WHERE parent_id = ?", params=(parent_id,),
            meta_col="s.parent_id", meta_val=parent_id,
        )
    return _v2_fetch_sessions(conn, db_path)


def v2_read_session(conn: sqlite3.Connection, db_path: str, uuid: str) -> Optional[Session]:
    res = _v2_fetch_sessions(
        conn, db_path, where=" WHERE id = ?", params=(uuid,),
        meta_col="m.session_id", meta_val=uuid,
    )
    return res[0] if res else None


def _tool_output_text(state: dict) -> Optional[str]:
    value = state.get("output")
    if value is None:
        value = state.get("content")
        if isinstance(value, list):
            texts = [b["text"] for b in value if isinstance(b, dict) and isinstance(b.get("text"), str)]
            if texts:
                value = "\n".join(texts)
    err = state.get("error")
    if err is not None and state.get("status") != "completed" and value in (None, "", []):
        message = err.get("message") if isinstance(err, dict) else None
        if isinstance(message, str) and message.strip():
            return message
        return _stringify(err)
    return _stringify(value) if value is not None else None


def _handle_tool_part(
    part: dict, ts: Optional[datetime], row_cid: Optional[str],
    tool_use: List[Dict[str, Any]], tool_result: List[Dict[str, Any]], qa: List[Dict[str, Any]],
) -> None:
    name = part.get("name") or part.get("tool") or part.get("toolName") or ""
    raw_state = part.get("state")
    state: Dict[str, Any] = raw_state if isinstance(raw_state, dict) else {}
    inp = state.get("input")
    cid = row_cid or part.get("id") or part.get("callID") or part.get("callId")
    tu: Dict[str, Any] = {"name": name, "input": _stringify(inp), "timestamp": ts}
    if isinstance(cid, str) and cid:
        tu["tool_use_id"] = cid
    tool_use.append(tu)
    out_text = _tool_output_text(state)
    is_err = state.get("status") == "error" or (
        state.get("error") is not None and state.get("status") != "completed"
    )
    if out_text is not None or is_err:
        tr: Dict[str, Any] = {"content": out_text or "", "is_error": is_err}
        if isinstance(cid, str) and cid:
            tr["tool_use_id"] = cid
        tool_result.append(tr)
    if name == "question":
        raw_meta = state.get("metadata")
        meta: Dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        qs = inp.get("questions") if isinstance(inp, dict) else None
        qa.extend(_qa_from_structured_answers(qs, meta.get("answers")))


def _file_ref(item: dict) -> dict:
    mime = item.get("mime")
    fname = item.get("name") or item.get("filename")
    kind = "image" if isinstance(mime, str) and mime.startswith("image/") else "file"
    return make_user_ref(kind, fname if isinstance(fname, str) and fname else None, "structured")


def _build_v2_message(
    role: str, data: dict, parts: List[Tuple[dict, Optional[int], Optional[str]]], mtime: int
) -> Message:
    texts: List[str] = []
    thinking: List[str] = []
    tool_use: List[Dict[str, Any]] = []
    tool_result: List[Dict[str, Any]] = []
    qa: List[Dict[str, Any]] = []
    files = data.get("files")
    user_refs = [_file_ref(f) for f in files if isinstance(f, dict)] if role == "user" and isinstance(files, list) else []
    if isinstance(data.get("text"), str) and data["text"]:
        texts.append(data["text"])
    raw_content = data.get("content")
    content_list: List[Any] = raw_content if isinstance(raw_content, list) else []
    effective = parts if parts else [
        (p, (p.get("time") or {}).get("created") if isinstance(p.get("time"), dict) else None, None)
        for p in content_list if isinstance(p, dict)
    ]
    for part, ptime, row_cid in effective:
        ptype = part.get("type", "")
        ts = _epoch_ms_to_datetime(ptime) if isinstance(ptime, int) else None
        if ptype == "text" and isinstance(part.get("text"), str) and part["text"]:
            texts.append(part["text"])
        elif ptype == "reasoning" and isinstance(part.get("text"), str) and part["text"]:
            thinking.append(part["text"])
        elif ptype == "tool":
            _handle_tool_part(part, ts, row_cid, tool_use, tool_result, qa)
        elif ptype == "file" and role == "user":
            user_refs.append(_file_ref(part))
        elif ptype in ("file", "patch"):
            meta = {k: v for k, v in part.items() if k not in ("type", "data", "url")}
            tool_use.append({"name": ptype, "input": _stringify(meta), "timestamp": ts})
    raw_time = data.get("time")
    tobj: Dict[str, Any] = raw_time if isinstance(raw_time, dict) else {}
    created_raw = tobj.get("created")
    msg_ts = _epoch_ms_to_datetime(created_raw if isinstance(created_raw, int) else mtime)
    model = (_extract_model(data.get("model")) or _extract_model(data.get("modelID"))) if role == "assistant" else None
    return Message(
        role=role, text="\n".join(texts), tool_use=tuple(tool_use), tool_result=tuple(tool_result),
        timestamp=msg_ts, qa=tuple(qa), thinking="\n".join(thinking),
        tokens=_normalize_tokens(data.get("tokens")), model=model, user_refs=tuple(user_refs),
    )


def v2_extract_messages(conn: sqlite3.Connection, uuid: str, loss: _RowLoss) -> Optional[Dict[str, Message]]:
    if not v2_session_exists(conn, uuid) or not has_table(conn, "session_message"):
        return None
    conn.row_factory = sqlite3.Row
    msg_rows = conn.execute(
        "SELECT id, type, time_created, data FROM session_message WHERE session_id = ? ORDER BY seq, time_created, id",
        (uuid,),
    ).fetchall()
    parts_by_mid: Dict[str, List[Tuple[dict, Optional[int], Optional[str]]]] = {}
    if has_table(conn, "session_part"):
        for pr in conn.execute(
            "SELECT message_id, call_id, time_created, data FROM session_part WHERE session_id = ? ORDER BY message_id, ordinal, time_created",
            (uuid,),
        ):
            p = loss.part(pr["data"], pr["message_id"])
            if p is not None:
                pt = pr["time_created"] if isinstance(pr["time_created"], int) else None
                parts_by_mid.setdefault(pr["message_id"], []).append((p, pt, pr["call_id"]))
    messages = {}
    for row in msg_rows:
        role = row["type"]
        if not isinstance(role, str) or role.lower() not in _V2_ROLES:
            continue
        mid = row["id"]
        data = loss.message(row["data"])
        msg = _build_v2_message(role.lower(), data or {}, parts_by_mid.get(mid, []), row["time_created"])
        if data is None:
            loss.damaged_bodies.add(mid)
        if loss.keep(mid, msg):
            messages[mid] = msg
    return messages



def v2_read_token_usage(conn: sqlite3.Connection, uuid: str) -> Tuple[bool, Optional[dict]]:
    if not v2_session_exists(conn, uuid):
        return False, None
    totals = {"input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}
    if has_table(conn, "session_message"):
        for (blob,) in conn.execute("SELECT data FROM session_message WHERE session_id = ?", (uuid,)):
            blk = _normalize_tokens((_json_or_none(blob) or {}).get("tokens"))
            if blk is not None:
                for k in totals:
                    totals[k] += blk[k]
    if sum(totals.values()) > 0:
        return True, {**totals, "total": sum(totals.values())}
    conn.row_factory = sqlite3.Row
    row = conn.execute(f"SELECT {_v2_select_expr(conn)} FROM session_v2 WHERE id = ?", (uuid,)).fetchone()
    if row is not None:
        cm = (("input", row["tokens_input"]), ("output", row["tokens_output"]), ("reasoning", row["tokens_reasoning"]),
              ("cache_read", row["tokens_cache_read"]), ("cache_write", row["tokens_cache_write"]))
        ct = {k: v if isinstance(v, int) and not isinstance(v, bool) else 0 for k, v in cm}
        if sum(ct.values()) > 0:
            return True, {**ct, "total": sum(ct.values())}
    return True, None
