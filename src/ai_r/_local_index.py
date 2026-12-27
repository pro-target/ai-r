"""Private, bounded JSON indexes shared by history readers."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any

_MAX_BYTES = 32 * 1024 * 1024


def digest(value: object) -> str:
    return hashlib.sha256(repr(value).encode("utf-8", "surrogatepass")).hexdigest()


def cache_dir(name: str) -> Path:
    home = Path(os.environ.get("AI_R_HOME") or "~").expanduser()
    return home / ".cache" / "ai-r" / name


def uuid_index_dir() -> Path:
    root = os.environ.get("AI_R_UUID_INDEX_DIR")
    return Path(root).expanduser() if root else cache_dir("uuid-index")


def load_index(path: Path) -> Any:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
            return None
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            return None
        checksum, data = path.read_bytes().split(b"\n", 1)
        if hashlib.sha256(data).hexdigest().encode() == checksum:
            return json.loads(data)
    except (OSError, ValueError, RecursionError):
        pass
    return None


def save_index(path: Path, value: object) -> None:
    data = json.dumps(value, separators=(",", ":")).encode()
    if len(data) + 65 > _MAX_BYTES:
        return
    temporary = None
    try:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(hashlib.sha256(data).hexdigest().encode() + b"\n" + data)
        temporary.replace(path)
    except OSError:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


@dataclasses.dataclass(frozen=True)
class Inventory:
    message_count: int
    models: tuple[str, ...]
    completeness: dict


_MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/@+-]{0,127}")


def _zcode_cache_path(path: str) -> Path:
    return cache_dir("zcode-inventory") / (digest(("zcode", 1, path)) + ".json")


def _inventory_version(stamp: tuple) -> str:
    # Older scans could collapse multiple messages with a NULL primary key.
    return digest((2, stamp))


def read_zcode_inventory(path: str, stamp: tuple) -> dict[str, Inventory]:
    """Reuse only an entire verified inventory for this exact database and WAL."""
    try:
        version, rows = load_index(_zcode_cache_path(path))
        if version != _inventory_version(stamp) or not isinstance(rows, list):
            return {}
        result = {}
        for sid, count, models, status, issues, compactions in rows:
            if not isinstance(sid, str) or sid in result or not isinstance(models, list):
                return {}
            if not all(isinstance(m, str) and _MODEL_ID.fullmatch(m) for m in models):
                return {}
            if status not in ("complete", "partial", "empty", "metadata_only", "compaction_only"):
                return {}
            if not isinstance(issues, dict) or not issues.keys() <= {"messages", "parts"}:
                return {}
            if not all(type(n) is int and n >= 0 for n in (count, compactions, *issues.values())):
                return {}
            result[sid] = Inventory(count, tuple(models), {
                "status": status, "issues": issues, "compactions": compactions,
            })
        return result
    except (ValueError, TypeError, RecursionError):
        return {}


def save_zcode_inventory(path: str, stamp: tuple, items: dict[str, Inventory]) -> None:
    rows = []
    for sid, item in items.items():
        if any(not _MODEL_ID.fullmatch(model) for model in item.models):
            return
        meta = item.completeness
        rows.append([sid, item.message_count, item.models, meta["status"],
                     meta["issues"], meta["compactions"]])
    save_index(_zcode_cache_path(path), [_inventory_version(stamp), rows])
