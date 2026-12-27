"""Persistent UUID membership only. Never deserialize transcripts or source paths."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path

from ai_r.parsers._history import sessions_scan_signature

_MAX_BYTES = 32 * 1024 * 1024
_VERSION = 1


def digest(value: object) -> str:
    return hashlib.sha256(repr(value).encode("utf-8", "surrogatepass")).hexdigest()


def _folder() -> Path:
    root = os.environ.get("AI_R_UUID_INDEX_DIR")
    if root:
        return Path(root).expanduser()
    home = Path(os.environ.get("AI_R_HOME") or "~").expanduser()
    return home / ".cache" / "ai-r" / "uuid-index"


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
            info = self.path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
                return
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                return
            raw = self.path.read_bytes()
            checksum, data = raw.split(b"\n", 1)
            if hashlib.sha256(data).hexdigest().encode() != checksum:
                return
            version, rows = json.loads(data)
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
        data = json.dumps([version, rows], separators=(",", ":")).encode()
        if len(data) + 65 > _MAX_BYTES:
            return
        try:
            self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(hashlib.sha256(data).hexdigest().encode() + b"\n" + data)
            temporary.replace(self.path)
        except OSError:
            if "temporary" in locals():
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
