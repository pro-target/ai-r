"""Private, bounded JSON indexes shared by history readers."""
from __future__ import annotations

import hashlib
import json
import os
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
