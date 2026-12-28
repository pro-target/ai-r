"""Discover and order Codex rollout files across session roots."""
from __future__ import annotations

import stat
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from ._history import file_stamp, mark_interrupted, read_checked
from ._uuid_probe import Probe, _reader

FileSignature = tuple[int, int, int, int, int]


@dataclass(frozen=True)
class RolloutFilter:
    needle: bytes
    exclude: Callable[[str, FileSignature, str | None, bool], str | None]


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


def probe_rollouts(
    paths: list[Path], skip: RolloutFilter | None,
    header: Callable[[Path, FileSignature, Callable[[int], bytes] | None], str],
) -> Iterator[tuple[Path, FileSignature, str | None, bool]]:
    """Overlap file reads, but resolve competing copies in discovery order."""
    def probe(path: Path) -> tuple[Path, FileSignature, str | None, bool]:
        stamp = file_stamp(path)
        if skip is None:
            return path, stamp, None, False
        cached = skip.exclude(str(path), stamp, None, False)
        if cached is not None:
            return path, stamp, cached, True
        if stamp[2] < 4096:
            short_sid = header(path, stamp, None)
            return path, stamp, short_sid, skip.exclude(str(path), stamp, short_sid, False) is not None
        compressed = path.name.endswith(".jsonl.zst")
        sid = None
        try:
            with _reader(path, compressed) as read:
                probe = Probe(read, skip.needle)
                sid = header(path, stamp, probe.read)
                miss = not probe.finish() and (compressed or probe.size == stamp[2])
        except OSError:
            if sid is None:
                raise
            # The decoder can report truncation when its context exits.
            mark_interrupted()
            return path, stamp, sid, False
        return path, stamp, sid, skip.exclude(str(path), stamp, sid, miss) is not None

    def checked(path: Path) -> tuple[tuple[Path, FileSignature, str | None, bool] | None, bool]:
        try:
            result, interrupted = read_checked(probe, path)
            # Never let a replacement's negative probe suppress a copy of
            # the session identified by the original header.
            current = file_stamp(path)
            if current != result[1]:
                return (path, current, None, False), True
            return result, interrupted
        except OSError as exc:
            if path.name.endswith(".jsonl.zst"):
                from ._jsonl_stream import report_archive_error

                report_archive_error(exc)
            return None, True

    if skip is None:
        for path in paths:
            try:
                yield probe(path)
            except OSError:
                mark_interrupted()
        return
    with ThreadPoolExecutor(max_workers=6) as pool:
        for result, interrupted in pool.map(checked, paths):
            if interrupted:
                mark_interrupted()
            if result is not None:
                yield result
