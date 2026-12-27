"""Discover and order Codex rollout files across session roots."""
from __future__ import annotations

import stat
from collections.abc import Callable
from pathlib import Path

from ._history import mark_interrupted


def discover_files(
    roots: list[Path], matches: Callable[[Path], bool] | None = None,
) -> list[Path]:
    """Return Codex rollout files under any of ``roots``, deduped and sorted by mtime desc."""
    seen: set[Path] = set()
    files: list[tuple[int, bool, Path]] = []
    for root in roots:
        if not root.is_dir():
            continue
        for p in root.glob("**/rollout-*.jsonl*"):
            if not p.name.endswith((".jsonl", ".jsonl.zst")) or p in seen:
                continue
            if matches and not matches(p):
                continue
            try:
                info = p.stat()
            except OSError:
                mark_interrupted()
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            seen.add(p)
            files.append((-info.st_mtime_ns, p.suffix == ".zst", p))
    # Equal timestamps are common when a compressor preserves the original mtime.
    return [p for _, _, p in sorted(files)]
