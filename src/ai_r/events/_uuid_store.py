"""Persistent UUID membership only. Never deserialize transcripts or source paths."""
from __future__ import annotations

import os
from pathlib import Path

from ai_r._local_index import cache_dir, digest, load_index, save_index
from ai_r.parsers._history import sessions_scan_signature

_VERSION = 1


def _folder() -> Path:
    root = os.environ.get("AI_R_UUID_INDEX_DIR")
    if root:
        return Path(root).expanduser()
    return cache_dir("uuid-index")


class Store:
    def __init__(self, agent: str, roots: list[str]) -> None:
        self.roots = roots
        self.path = _folder() / (digest((agent, roots, _VERSION)) + ".json")
        self.signature = sessions_scan_signature(roots)
        self.version = ""
        self.records: dict[str, tuple[str, frozenset[str]]] = {}
        if self.signature is not None:
            self._load()

    def _load(self) -> None:
        try:
            version, rows = load_index(self.path)
            if not isinstance(version, str) or not isinstance(rows, list):
                return
            records = {}
            for key, sid, ids in rows:
                if not isinstance(key, str) or not isinstance(sid, str) or not isinstance(ids, list):
                    return
                if not all(isinstance(item, str) for item in ids):
                    return
                records[key] = (sid, frozenset(ids))
            self.records = records
            self.version = version
        except (OSError, ValueError, TypeError, RecursionError):
            return

    def save(
        self, records: dict[str, tuple[str, frozenset[str]]], *, incremental: bool, complete: bool
    ) -> None:
        if self.signature is None:
            return
        if self.version == digest(self.signature) and records == self.records:
            return
        stable = complete and sessions_scan_signature(self.roots) == self.signature
        if not stable and not incremental:
            return
        version = digest(self.signature) if stable else ""
        rows = [[key, sid, sorted(ids)] for key, (sid, ids) in records.items()]
        save_index(self.path, [version, rows])
