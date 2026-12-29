"""Persistent UUID membership only. Never deserialize transcripts or source paths."""
from __future__ import annotations

from ai_r._local_index import digest, load_index, save_index, uuid_index_dir
from ai_r.parsers._history import sessions_scan_signature
from ai_r.parsers._uuid_probe import brain_signature, claude_signature

# Bump an agent's version when its searchable event text or body changes.
# Antigravity v2 includes HTTP 429 notices previously omitted from events.
# SQLite v2 retries damaged rows that previously looked like verified misses.
# Codex v2 discovers compressed rollouts. Antigravity v3 recovers metadata
# from checkpointed databases in read-only directories.
# Codex v4 retries misses that may have skipped a damaged archived copy.
_VERSIONS = {"ANTIGRAVITY": 5, "CODEX": 4, "ZCODE": 3, "OPENCODE": 3, "CLAUDE": 2}


class Store:
    def __init__(self, agent: str, roots: list[str]) -> None:
        self.roots = roots
        self.path = uuid_index_dir() / (digest((agent, roots, _VERSIONS.get(agent, 1))) + ".json")
        self._signature = {"ANTIGRAVITY": brain_signature, "CLAUDE": claude_signature}.get(
            agent, sessions_scan_signature
        )
        self.signature = self._signature(roots)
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
        self, records: dict[str, tuple[str, frozenset[str]]], *, incremental: bool, complete: bool,
        needle: str | None = None,
    ) -> bool:
        """Check the generation even when the results cannot certify a full index."""
        if self.signature is None:
            return False
        generation = digest((self.signature, needle)) if needle else digest(self.signature)
        changed = self._signature(self.roots) != self.signature
        stable = complete and not changed
        if stable and self.version == generation and records == self.records:
            return False
        if not stable and not incremental:
            return changed
        version = generation if stable else ""
        rows = [[key, sid, sorted(ids)] for key, (sid, ids) in records.items()]
        save_index(self.path, [version, rows])
        return changed
