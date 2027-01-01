"""Match recorded project paths across explicitly configured local relocations."""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Callable


def _aliases() -> dict[str, str]:
    if not all(hasattr(os, key) for key in ("O_NOFOLLOW", "O_NONBLOCK", "getuid")):
        return {}
    try:
        home = Path(os.environ.get("AI_R_HOME") or Path.home()).expanduser()
        config = home / ".config" / "ai-r" / "project-aliases.json"
        # This file is owner configuration, never parser or transcript input.
        fd = os.open(config, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o022 or info.st_size > 65536):
                return {}
            pairs = json.loads(source.read(65537))
    except (OSError, ValueError, RuntimeError):
        return {}
    if not isinstance(pairs, dict) or len(pairs) > 128:
        return {}
    verified = {}
    for old, new in pairs.items():
        if not isinstance(new, str):
            continue
        origin, target = Path(old), Path(new)
        if (not origin.is_absolute() or not target.is_absolute()
                or ".." in origin.parts or ".." in target.parts or target == Path("/")):
            continue
        try:
            if (origin.is_symlink() and target.is_dir()
                    and origin.resolve(strict=True) == target == target.resolve(strict=True)):
                verified[str(origin)] = str(target)
        except (OSError, RuntimeError, ValueError):
            continue
    # A nested link is also reachable through its parent's verified target.
    for link in sorted(verified, key=len):
        parent, _, name = link.rpartition("/")
        physical = _canonical(parent, verified)
        if physical != parent:
            verified[physical + "/" + name] = verified[link]
    return verified


def _canonical(path: str, aliases: dict[str, str]) -> str:
    if not aliases or not path.startswith("/") or ".." in path.split("/"):
        return path
    prefix = path
    while prefix:
        if prefix in aliases:
            return aliases[prefix] + path[len(prefix):]
        prefix = prefix.rpartition("/")[0]
    return path


def project_matcher(wanted: str) -> Callable[[str | None], bool]:
    """Resolve configured root aliases once per scan, preserving historical origins."""
    aliases = _aliases() if wanted.startswith("/") else {}
    base = _canonical(wanted.rstrip("/") or "/", aliases)
    roots = {base}
    pending = [base]
    while pending:
        prefix = pending.pop().rstrip("/") + "/"
        for link, target in aliases.items():
            if link.startswith(prefix) and target not in roots:
                roots.add(target)
                pending.append(target)
    prefixes = tuple(root.rstrip("/") + "/" for root in roots)

    def matches(candidate: str | None) -> bool:
        if not candidate or ".." in candidate.split("/") or ".." in base.split("/"):
            return False
        current = _canonical(candidate.rstrip("/") or "/", aliases)
        return current in roots or current.startswith(prefixes)

    return matches
