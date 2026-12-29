"""Process-local candidates for exact UUID text searches over full events."""
from __future__ import annotations

import re
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any, Callable, Iterable

from ai_r._edit_scan import to_utc_aware
from ai_r.events._common import Event
from ai_r.events._uuid_store import Store, digest
from ai_r.parsers import Message, Session
from ai_r.parsers._codex_files import FileSignature, ProbeResult, RolloutFilter
from ai_r.parsers._common import _cached_agent_sessions, _is_valid_uuid
from ai_r.parsers._history import mark_interrupted, read_checked, try_source_stamp
from ai_r.parsers._uuid_probe import DatabaseFilter

_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def _mentions(text: str) -> set[str]:
    """Use the regex engine's fast search and keep overlapping UUIDs."""
    if len(text) < 36 or "-" not in text:
        return set()
    lowered = text.lower()
    result = set()
    pos = 0
    while (match := _UUID.search(lowered, pos)) is not None:
        result.add(match.group())
        pos = match.start() + 1
    return result


def uuid_needle(text: str | None) -> str | None:
    return text if text and _UUID.fullmatch(text) else None


@dataclass(frozen=True)
class _Entry:
    ids: frozenset[str]
    needle: str
    hits: tuple[Event, ...]
    weight: int
    date: datetime
    summary: Session | None = None


_lock = Lock()
_entries: OrderedDict[tuple, _Entry] = OrderedDict()
_max_bytes = 96 * 1024 * 1024
_bytes = 0


def _remember(key: tuple, entry: _Entry) -> None:
    global _bytes
    if entry.weight > _max_bytes:
        return
    with _lock:
        previous = _entries.pop(key, None)
        if previous:
            _bytes -= previous.weight
        _entries[key] = entry
        _bytes += entry.weight
        while _bytes > _max_bytes:
            _bytes -= _entries.popitem(last=False)[1].weight


def matching_events(
    session: Session, needle: str, load: Callable[[], list[Event]],
    index: SearchIndex | None = None,
    *, expected_stamp: tuple | None = None,
) -> Iterable[Event]:
    """Index only completed parses. Match bodies before preview and redaction."""
    stamp = try_source_stamp(session.path)
    if expected_stamp is not None and expected_stamp != stamp:
        mark_interrupted()
        return ()
    # A Codex file generation fixes its summary date, even before decoding.
    date = None if session.agent == "CODEX" else session.date
    key = (session.agent, session.uuid, session.path, date, stamp)
    if stamp is not None:
        with _lock:
            cached = _entries.get(key)
            if cached is not None and cached.date == session.date:
                _entries.move_to_end(key)
                if index is not None:
                    index.add(session, stamp, cached.ids)
                if needle not in cached.ids:
                    return ()
                if cached.needle == needle:
                    return cached.hits
        if index is not None and index.excludes(session, stamp):
            return ()
    events, interrupted = read_checked(load)
    if interrupted or stamp is None:
        if index is not None:
            index.complete = False
        return events
    ids: set[str] = set()
    hits: list[Event] = []
    weight = 512
    for event in events:
        text, body = event.text or "", event.body or ""
        mentions = _mentions(text)
        mentions.update(_mentions(body))
        ids.update(mentions)
        if needle in mentions:
            hits.append(event)
            weight += 1024 + 4 * (len(text) + len(body) + len(str(event.refs)))
    if try_source_stamp(session.path) == stamp:
        summary = session if expected_stamp is not None else None
        if summary is not None:
            weight += 4 * len(repr(summary))
        _remember(key, _Entry(frozenset(ids), needle, tuple(hits), weight + 128 * len(ids),
                              session.date, summary))
        if index is not None:
            index.add(session, stamp, frozenset(ids))
    else:
        mark_interrupted()
        if index is not None:
            index.complete = False
    return hits


class SearchIndex:
    """Only plain, unscoped searches can skip the full session inventory."""

    def __init__(self, agent: str, parser: Any, needle: str) -> None:
        self.agent = agent
        self.parser = parser
        self.needle = needle
        self.store = Store(agent, parser.source_roots())
        self.records: dict[str, tuple[str, frozenset[str]]] = {}
        self.db_keys: dict[tuple[str, str], tuple[tuple, str]] = {}
        self.probes: dict[Path, ProbeResult] = {}
        self.complete = True
        self.partial_inventory = False
        self.scoped = False

    def _miss(self, key: str, sid: str) -> None:
        # A raw miss says nothing about the other UUIDs in the same source.
        self.scoped = True
        self.records[digest((key, self.needle))] = (sid, frozenset())

    def _record_key(self, session: Session, stamp: tuple) -> str | None:
        if self.agent == "OPENCODE" or (self.agent == "ZCODE" and session.extra.get("source") != "rollout"):
            source = self.db_keys.get((session.path, session.uuid))
            return source[1] if source and source[0] == stamp else None
        if self.agent == "CODEX":
            return digest((session.path, stamp[0]))
        return digest((session.path, stamp, session.uuid))

    def excludes(self, session: Session, stamp: tuple) -> bool:
        """Carry forward a verified non-match after resolving the canonical session."""
        key = self._record_key(session, stamp)
        if key is None:
            return False
        record = self.store.records.get(key)
        if record is None or record[0] != session.uuid or self.needle in record[1]:
            return False
        self.records[key] = record
        return True

    def add(self, session: Session, stamp: tuple, ids: frozenset[str]) -> None:
        key = self._record_key(session, stamp)
        if key is None:
            self.complete = False
        else:
            self.records[key] = (session.uuid, ids)

    def sessions(self) -> list[Session]:
        store = self.store
        scoped = store.version == digest((store.signature, self.needle))
        if store.signature is not None and (scoped or store.version == digest(store.signature)):
            candidates = [sid for sid, ids in store.records.values() if self.needle in ids]
            if not candidates or self.agent == "ANTIGRAVITY":
                self.partial_inventory = True
                self.scoped = scoped
                self.records.update(store.records)
                try:
                    sessions = [self.parser.read_session(sid) for sid in candidates]
                    if all(digest((s.path, try_source_stamp(s.path), s.uuid)) in store.records for s in sessions):
                        return sessions
                except (ValueError, OSError):
                    pass
                self.partial_inventory = False
                self.records.clear()
        if self.agent in ("OPENCODE", "ZCODE") and hasattr(self.parser, "candidate_sessions"):
            def skip_db(path: str, stamp: tuple, fingerprints: dict[str, str], misses: set[str]) -> set[str]:
                excluded = set()
                for sid, fingerprint in fingerprints.items():
                    key = digest((path, fingerprint, sid))
                    self.db_keys[path, sid] = (stamp, key)
                    record = store.records.get(key)
                    if record and self.needle not in record[1]:
                        self.records[key] = record
                        excluded.add(sid)
                    elif sid in misses or digest((key, self.needle)) in store.records:
                        self._miss(key, sid)
                        excluded.add(sid)
                return excluded

            self.partial_inventory = True
            sessions, interrupted = read_checked(
                self.parser.candidate_sessions, DatabaseFilter(self.needle.encode(), skip_db)
            )
            self.complete = not interrupted
            return sessions
        if self.agent == "CODEX" and hasattr(self.parser, "candidate_sessions"):
            # The current rollout can grow during every audit. Reuse the
            # validated files independently, even when the root has changed.
            def skip(path: str, stamp: tuple, sid: str | None, raw_miss: bool) -> str | None:
                key = digest((path, stamp))
                record = store.records.get(key)
                miss_key = digest((key, self.needle))
                miss = self.records.get(miss_key) or store.records.get(miss_key)
                if miss is not None:
                    self._miss(key, miss[0])
                    return miss[0]
                if record is None and sid is not None:
                    # Migrate entries from the previous path/stamp/ID format.
                    record = store.records.get(digest((path, (stamp, None), sid)))
                if record is None:
                    if sid is None or not raw_miss:
                        return None
                    self._miss(key, sid)
                    return sid
                if self.needle in record[1]:
                    return None
                self.records[key] = record
                return record[0]

            def reuse(path: str, stamp: FileSignature, sid: str) -> Session | None:
                with _lock:
                    cached = _entries.get(("CODEX", sid, path, None, (stamp, None)))
                    if cached and cached.needle == self.needle:
                        return cached.summary
                return None

            def stage(session: Session, stamp: FileSignature, messages: list[Message]) -> None:
                from .model import _messages_to_events

                if not _is_valid_uuid(session.uuid):
                    mark_interrupted()
                    return
                matching_events(session, self.needle, lambda: _messages_to_events(
                    messages, session_id=session.uuid, agent="codex",
                    session_ts=to_utc_aware(session.date), session_path=session.path,
                ), expected_stamp=(stamp, None))

            self.partial_inventory = True
            rollout_filter = RolloutFilter(self.needle.encode(), skip, stage, reuse, self.probes)
            sessions, interrupted = read_checked(self.parser.candidate_sessions, rollout_filter)
            self.complete = not interrupted
            return sessions
        if self.agent in ("CLAUDE", "ANTIGRAVITY") and hasattr(self.parser, "candidate_sessions"):
            self.partial_inventory = True
            self.scoped = True
            sessions, interrupted = read_checked(self.parser.candidate_sessions, self.needle.encode())
        else:
            sessions, interrupted = read_checked(_cached_agent_sessions, self.agent, self.parser)
        self.complete = not interrupted
        return sessions

    def finish(self) -> bool:
        incremental = self.agent in ("CODEX", "OPENCODE", "ZCODE")
        if self.complete or incremental:
            if self.store.save(self.records, incremental=incremental, complete=self.complete,
                               needle=self.needle if self.scoped else None):
                mark_interrupted()
                return True
        return False


def merge_search(
    agents: list[str], scan: Callable[[str, dict[str, Any] | None], Iterable[Event]],
    scanned: dict[str, Any] | None,
) -> Iterable[Event]:
    """Finish each source independently, including projection, before ordered merging."""
    def read(agent: str) -> tuple[list[Event], bool, dict[str, Any] | None]:
        inventory: dict[str, Any] | None = {} if scanned is not None else None
        rows, interrupted = read_checked(lambda: list(scan(agent, inventory)))
        return rows, interrupted, inventory

    # Start the largest independent scans together. Let short inventories
    # complete while the other workers are reading rollouts and database pages.
    order = sorted(agents, key=lambda agent: agent not in ("CODEX", "ZCODE"))
    with ThreadPoolExecutor(max_workers=4) as pool:
        tasks = {agent: pool.submit(read, agent) for agent in order}
        for agent in agents:
            rows, interrupted, inventory = tasks.pop(agent).result()
            if interrupted:
                mark_interrupted()
            if scanned is not None and inventory is not None:
                scanned.update(inventory)
            yield from rows
