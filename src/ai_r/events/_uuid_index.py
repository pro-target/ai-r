"""Process-local candidates for exact UUID text searches over full events."""
from __future__ import annotations

import re
from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from typing import Callable, Iterable

from ai_r.events._common import Event
from ai_r.parsers import Session
from ai_r.parsers._history import read_checked, try_source_stamp

_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# Query uses substring matching, including two UUIDs sharing a suffix/prefix.
_MENTION = re.compile(r"(?=(" + _UUID.pattern + r"))")


def uuid_needle(text: str | None) -> str | None:
    return text if text and _UUID.fullmatch(text) else None


@dataclass(frozen=True)
class _Entry:
    ids: frozenset[str]
    needle: str
    hits: tuple[Event, ...]
    weight: int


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
    session: Session, needle: str, load: Callable[[], list[Event]]
) -> Iterable[Event]:
    """Index only completed parses. Match bodies before preview and redaction."""
    stamp = try_source_stamp(session.path)
    key = (session.agent, session.uuid, session.path, session.date, stamp)
    if stamp is not None:
        with _lock:
            cached = _entries.get(key)
            if cached is not None:
                _entries.move_to_end(key)
                if needle not in cached.ids:
                    return ()
                if cached.needle == needle:
                    return cached.hits
    events, interrupted = read_checked(load)
    if interrupted or stamp is None:
        return events
    ids: set[str] = set()
    hits: list[Event] = []
    weight = 512
    for event in events:
        text, body = event.text or "", event.body or ""
        mentions = set(_MENTION.findall(text.lower()))
        mentions.update(_MENTION.findall(body.lower()))
        ids.update(mentions)
        if needle in mentions:
            hits.append(event)
            weight += 1024 + 4 * (len(text) + len(body) + len(str(event.refs)))
    if try_source_stamp(session.path) == stamp:
        _remember(key, _Entry(frozenset(ids), needle, tuple(hits), weight + 128 * len(ids)))
    return hits
