"""Fast O(1)/glob/SQLite lookup helpers and parallel scan fallback for :mod:`ai_r.locate`."""

from __future__ import annotations

import dataclasses
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ai_r.parsers import AgentName, PARSERS, Session

_ID_VARIANT_MAX_STRIP = 3
_ID_NEEDLE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{7,}$")
_FULL_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


def _id_variants(value: str) -> tuple[str, ...]:
    """``value`` plus its leading ``<token>_``-stripped forms (D1)."""
    out = [value]
    current = value
    for _ in range(_ID_VARIANT_MAX_STRIP):
        _head, sep, tail = current.partition("_")
        if not sep or not tail:
            break
        out.append(tail)
        current = tail
    return tuple(out)


def _match_kind(session: Session, needle_l: str) -> Optional[str]:
    """``"id"`` / ``"title"`` when ``session`` matches, else ``None``."""
    needles = _id_variants(needle_l)
    for variant in _id_variants(session.uuid.lower()):
        if any(variant.startswith(needle) for needle in needles):
            return "id"
    stem = Path(str(session.path)).stem.lower()
    for variant in _id_variants(stem):
        if any(variant.startswith(needle) for needle in needles):
            return "id"
    title = (session.title or "").lower()
    if needle_l in title:
        return "title"
    return None


def _looks_like_id_needle(needle_l: str) -> bool:
    if not _ID_NEEDLE_RE.match(needle_l):
        return False
    return (
        "-" in needle_l
        or needle_l.startswith(("sess_", "ses_", "agent_"))
        or all(c in "0123456789abcdef" for c in needle_l)
    )


def _id_matches_str(candidate: str, needles: tuple[str, ...]) -> bool:
    return any(
        variant.startswith(needle)
        for variant in _id_variants(candidate.lower())
        for needle in needles
    )


def _safe_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _read_matched(
    sids: List[str], read_fn: Callable[[str], Session], needle_l: str
) -> List[Session]:
    out: List[Session] = []
    for sid in sids:
        try:
            sess = read_fn(sid)
        except (FileNotFoundError, ValueError, OSError):
            continue
        if _match_kind(sess, needle_l) == "id":
            out.append(sess)
    return out


def _fast_antigravity(needles: tuple[str, ...], needle_l: str) -> List[Session]:
    from ai_r.parsers import antigravity

    matched_uids: List[str] = []
    seen_uids: set[str] = set()
    is_full = bool(_FULL_UUID_RE.match(needle_l))
    for root in antigravity._resolve_brain_roots(None):
        if is_full:
            cand = root / needle_l
            try:
                if cand.is_dir() and needle_l not in seen_uids:
                    seen_uids.add(needle_l)
                    matched_uids.append(needle_l)
            except OSError:
                pass
            continue
        try:
            entries = list(os.scandir(root))
        except OSError:
            continue
        for entry in entries:
            try:
                is_dir = entry.is_dir()
            except OSError:
                continue
            if is_dir and entry.name not in seen_uids and _id_matches_str(entry.name, needles):
                seen_uids.add(entry.name)
                matched_uids.append(entry.name)
    return _read_matched(matched_uids, antigravity.read_session, needle_l)


def _fast_claude_slugs(
    root: Path,
    slug_paths: List[Path],
    needles: tuple[str, ...],
    desktop_index: dict[str, Any],
    seen_uids: set[str],
) -> List[Session]:
    from ai_r.parsers import claude

    skip_dirs = getattr(claude, "_CLAUDE_SKIP_DIRS", ())
    sessions: List[Session] = []
    for slug in slug_paths:
        try:
            entries = list(os.scandir(slug))
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name.endswith(".jsonl") and _id_matches_str(name[:-6], needles):
                sess = claude._scan_file(Path(entry.path), root)
                if sess is not None and sess.uuid not in seen_uids:
                    seen_uids.add(sess.uuid)
                    if sess.uuid in desktop_index:
                        sess = claude._enrich_from_desktop(sess, desktop_index[sess.uuid][0])
                    sessions.append(sess)
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=True)
            except OSError:
                continue
            if not is_dir or name in skip_dirs:
                continue
            sub_dir = Path(entry.path) / "subagents"
            if not sub_dir.is_dir():
                continue
            try:
                sub_entries = list(os.scandir(sub_dir))
            except OSError:
                continue
            for sf in sub_entries:
                if sf.name.endswith(".jsonl") and _id_matches_str(sf.name[:-6], needles):
                    p = Path(sf.path)
                    sess = claude._scan_file(p, root)
                    if sess is not None and sess.uuid not in seen_uids:
                        sess = claude._resolve_spawn_parent_single(sess, p)
                        if "_emitted_spawn_ids" in sess.extra:
                            cleaned = dict(sess.extra)
                            cleaned.pop("_emitted_spawn_ids", None)
                            sess = dataclasses.replace(sess, extra=cleaned)
                        seen_uids.add(sess.uuid)
                        sessions.append(sess)
    return sessions


def _fast_claude(
    needles: tuple[str, ...], needle_l: str
) -> Tuple[List[Session], List[Path], set[str], dict[str, Any], Path]:
    from ai_r.parsers import claude

    root = claude._resolve_base_dir(None)
    skip_dirs = getattr(claude, "_CLAUDE_SKIP_DIRS", ())
    desktop_index: dict[str, Any] = {}
    if claude._desktop_scan_enabled(None, None):
        desktop_index = claude._load_desktop_index(claude._resolve_desktop_dir(None))

    primary_slugs: List[Path] = []
    tmp_slugs: List[Path] = []
    if root.is_dir():
        try:
            with os.scandir(root) as it:
                for entry in it:
                    name = entry.name
                    if name in skip_dirs:
                        continue
                    if name.startswith("-tmp-tmp-"):
                        tmp_slugs.append(Path(entry.path))
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=True):
                            primary_slugs.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            pass

    seen_uids: set[str] = set()
    sessions = _fast_claude_slugs(root, primary_slugs, needles, desktop_index, seen_uids)
    for uid, entry in desktop_index.items():
        if uid not in seen_uids and _id_matches_str(uid, needles):
            meta_sess = claude._session_from_desktop_meta(uid, *entry)
            if meta_sess is not None:
                seen_uids.add(uid)
                sessions.append(meta_sess)
    hits = [s for s in sessions if _match_kind(s, needle_l) == "id"]
    return hits, tmp_slugs, seen_uids, desktop_index, root


def _fast_codex(needles: tuple[str, ...], needle_l: str) -> List[Session]:
    from ai_r.parsers import codex

    matched_paths: List[Path] = []
    for root in codex._resolve_base_dir(None):
        if not root.is_dir():
            continue
        for p in root.glob("**/rollout-*.jsonl"):
            stem_l = p.stem.lower()
            if _id_matches_str(stem_l, needles) or any(f"-{n}" in stem_l for n in needles):
                if p.is_file():
                    matched_paths.append(p)
    matched_paths.sort(key=_safe_mtime, reverse=True)
    out: List[Session] = []
    seen_uids: set[str] = set()
    for p in matched_paths:
        sess = codex._scan_file(p)
        if sess is not None and sess.uuid not in seen_uids and _match_kind(sess, needle_l) == "id":
            seen_uids.add(sess.uuid)
            out.append(sess)
    return out


def _fast_pi(needles: tuple[str, ...], needle_l: str) -> List[Session]:
    from ai_r.parsers import pi

    root = pi._resolve_base_dir(None)
    if not root.is_dir():
        return []
    out: List[Session] = []
    seen_uids: set[str] = set()
    for p in root.glob("**/*.jsonl"):
        if any(n in p.stem.lower() for n in needles) and p.is_file():
            sess = pi._scan_file(p)
            if sess is not None and sess.uuid not in seen_uids and _match_kind(sess, needle_l) == "id":
                seen_uids.add(sess.uuid)
                out.append(sess)
    return out


def _fast_sqlite_ids(
    conn: sqlite3.Connection, table: str, needles: tuple[str, ...]
) -> List[str]:
    sids: List[str] = []
    for needle in needles:
        esc = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = conn.execute(
            f"SELECT id FROM {table} "
            "WHERE lower(id) LIKE ? ESCAPE '\\' "
            "OR lower(id) LIKE ? ESCAPE '\\'",
            (f"{esc}%", f"%\\_{esc}%"),
        ).fetchall()
        for (sid,) in rows:
            if isinstance(sid, str) and sid not in sids:
                sids.append(sid)
    return sids


def _fast_opencode(needles: tuple[str, ...], needle_l: str) -> List[Session]:
    from ai_r.parsers import opencode
    from ai_r.parsers._opencode_db import _iter_dbs
    from ai_r.parsers._opencode_v2 import has_table

    matched_sids: List[str] = []
    for _db_path, conn in _iter_dbs(None, None):
        for table in ("session", "session_v2"):
            try:
                if has_table(conn, table):
                    for sid in _fast_sqlite_ids(conn, table, needles):
                        if sid not in matched_sids:
                            matched_sids.append(sid)
            except sqlite3.Error:
                continue
    return _read_matched(matched_sids, opencode.read_session, needle_l)


def _fast_zcode(needles: tuple[str, ...], needle_l: str) -> List[Session]:
    from ai_r.parsers import zcode

    matched_sids: List[str] = []
    for db_path in zcode._resolve_db_paths(None, None):
        conn = zcode._open_db(db_path)
        if conn is None:
            continue
        try:
            for sid in _fast_sqlite_ids(conn, "session", needles):
                if sid not in matched_sids:
                    matched_sids.append(sid)
        except sqlite3.Error:
            continue
        finally:
            conn.close()
    rdir = zcode._rollout_dir()
    if rdir.is_dir():
        try:
            for entry in os.scandir(rdir):
                name = entry.name
                if name.startswith("model-io-") and name.endswith(".jsonl"):
                    sid = name[len("model-io-") : -len(".jsonl")]
                    if _id_matches_str(sid, needles) and sid not in matched_sids:
                        matched_sids.append(sid)
        except OSError:
            pass
    return _read_matched(matched_sids, zcode.read_session, needle_l)


def _fast_locate_id(targets: List[AgentName], needle_l: str) -> List[Tuple[Session, str]]:
    needles = _id_variants(needle_l)
    claude_deferred: Optional[Tuple[List[Path], set[str], dict[str, Any], Path]] = None

    def _run_agent(ag: AgentName) -> List[Session]:
        nonlocal claude_deferred
        try:
            if ag == AgentName.ANTIGRAVITY:
                return _fast_antigravity(needles, needle_l)
            if ag == AgentName.CLAUDE:
                hits, tmp_slugs, seen_uids, desktop_index, root = _fast_claude(needles, needle_l)
                if tmp_slugs:
                    claude_deferred = (tmp_slugs, seen_uids, desktop_index, root)
                return hits
            if ag == AgentName.CODEX:
                return _fast_codex(needles, needle_l)
            if ag == AgentName.PI:
                return _fast_pi(needles, needle_l)
            if ag == AgentName.OPENCODE:
                return _fast_opencode(needles, needle_l)
            if ag == AgentName.ZCODE:
                return _fast_zcode(needles, needle_l)
        except (OSError, ValueError, sqlite3.Error):
            return []
        return []

    if len(targets) > 1:
        with ThreadPoolExecutor(max_workers=len(targets)) as pool:
            per_agent = list(pool.map(_run_agent, targets))
    else:
        per_agent = [_run_agent(ag) for ag in targets]

    found: List[Tuple[Session, str]] = [(s, "id") for batch in per_agent for s in batch]
    if claude_deferred is not None and (not found or not _FULL_UUID_RE.match(needle_l)):
        tmp_slugs, seen_uids, desktop_index, root = claude_deferred
        extra = _fast_claude_slugs(root, tmp_slugs, needles, desktop_index, seen_uids)
        for sess in extra:
            if _match_kind(sess, needle_l) == "id":
                found.append((sess, "id"))
    return found


def _parallel_scan_agents(
    targets: List[AgentName],
    needle_l: str,
    list_fn: Callable[[AgentName, Any], List[Session]],
) -> Tuple[Dict[str, List[Session]], List[Tuple[Session, str]]]:
    def _scan_agent(ag: AgentName) -> Tuple[str, List[Session]]:
        parser = PARSERS[ag]
        try:
            sess_list = list_fn(ag, parser)
        except (OSError, ValueError):
            sess_list = []
        return ag.value.lower(), sess_list

    if len(targets) > 1:
        with ThreadPoolExecutor(max_workers=len(targets)) as pool:
            per_agent = list(pool.map(_scan_agent, targets))
    else:
        per_agent = [_scan_agent(ag) for ag in targets]

    scanned_sessions: Dict[str, List[Session]] = {}
    matched: List[Tuple[Session, str]] = []
    for ag_key, sessions in per_agent:
        scanned_sessions[ag_key] = sessions
        for session in sessions:
            kind = _match_kind(session, needle_l)
            if kind is not None:
                matched.append((session, kind))
    return scanned_sessions, matched
