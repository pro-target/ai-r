"""Discover and order Codex rollout files across session roots."""
from __future__ import annotations

import stat
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path

from ._history import file_stamp, mark_interrupted, read_checked
from ._uuid_probe import Probe, _reader
from .models import Message, Session

FileSignature = tuple[int, int, int, int, int]
ProbeResult = tuple[Path, FileSignature, str | None, bool]
Stage = Callable[[Session, FileSignature, list[Message]], None]


@dataclass(frozen=True)
class RolloutFilter:
    needle: bytes
    exclude: Callable[[str, FileSignature, str | None, bool], str | None]
    stage: Stage | None = None
    reuse: Callable[[str, FileSignature, str], Session | None] | None = None
    probes: dict[Path, ProbeResult] = field(default_factory=dict)


def interrupted(session: Session) -> bool:
    return bool(session.completeness.get("issues", {}).get("unavailable"))


def prefer(candidate: Session, previous: Session | None) -> bool:
    if previous is None:
        return True
    if not interrupted(previous):
        return False
    if candidate.completeness.get("status") == "complete":
        return True
    return candidate.message_count > previous.message_count


def copy_summary(session: Session) -> Session:
    status = session.completeness
    return replace(session, extra=session.extra.copy(),
                   completeness={**status, "issues": status.get("issues", {}).copy()})


def changed(stamps: dict[Path, tuple[FileSignature, str | None]]) -> list[Path]:
    """Validate all probes, including misses and shadowed copies."""
    result = []
    for path, (stamp, _) in stamps.items():
        try:
            if file_stamp(path) == stamp:
                continue
        except OSError:
            pass
        result.append(path)
    return result


def refresh(
    paths: list[Path], stamps: dict[Path, tuple[FileSignature, str | None]], chosen: dict[str, Session],
    inventory: Callable[[Path, FileSignature], Session],
    resolve: Callable[[str], Session],
) -> None:
    """After the retry, resolve only IDs affected by another replacement."""
    affected = set()
    for path in paths:
        if path in stamps:
            old = stamps[path][1]
            if old is not None:
                affected.add(old)
        try:
            affected.add(inventory(path, file_stamp(path)).uuid)
        except OSError:
            continue
    for sid in affected:
        try:
            chosen[sid] = resolve(sid)
        except (OSError, ValueError):
            chosen.pop(sid, None)


def select_rollouts(
    roots: list[Path], skip: RolloutFilter | None,
    header: Callable[[Path, FileSignature, Callable[[int], bytes] | None], str],
    inventory: Callable[[Path, FileSignature], Session],
    project: Callable[[Path, FileSignature, str, Stage], tuple[Session, FileSignature]],
    resolve: Callable[[str], Session], *, retrying: bool = False,
) -> list[Session]:
    """Resolve duplicate rollouts before excluding verified non-matches."""
    chosen: dict[str, Session] = {}
    stamps: dict[Path, tuple[FileSignature, str | None]] = {}
    excluded: set[str] = set()
    checked = skip.probes if skip else {}
    paths = discover_files(roots)
    for path, stamp, sid, verified in probe_rollouts(paths, skip, header, checked):
        stamps[path] = stamp, sid
        try:
            if sid is not None:
                previous = chosen.get(sid)
                resolved = sid in excluded or (previous is not None and not interrupted(previous))
                if resolved:
                    if not verified and path.suffix == ".zst":
                        inventory(path, stamp)
                    continue
                if previous is None and verified:
                    excluded.add(sid)
                    continue
            if skip and skip.stage and sid and not verified and stamp[2] >= 4096:
                cached = skip.reuse(str(path), stamp, sid) if skip.reuse else None
                if cached is None:
                    candidate, stamp = project(path, stamp, sid, skip.stage)
                else:
                    candidate = cached
            else:
                candidate = inventory(path, stamp)
        except OSError:
            mark_interrupted()
            continue
        stamps[path] = stamp, candidate.uuid
        if candidate.uuid not in excluded and prefer(candidate, chosen.get(candidate.uuid)):
            chosen[candidate.uuid] = candidate
    unstable = []
    if skip:
        unstable = changed(stamps)
        # A new rollout has no stamp to compare. Include it in the same
        # bounded retry as replacements, even if all old files are stable.
        known = set(paths)
        current = discover_files(roots)
        unstable.extend(path for path in current if path not in known)
    if unstable:
        mark_interrupted()
        if not retrying:
            return select_rollouts(roots, skip, header, inventory, project, resolve, retrying=True)
        refresh(unstable, stamps, chosen, inventory, resolve)
    sessions = [copy_summary(session) for session in chosen.values()]
    if unstable:
        # A refreshed ID may have been inserted after another session with the same date.
        order = {str(path): rank for rank, path in enumerate(current)}
        sessions.sort(key=lambda session: order.get(session.path, len(order)))
    sessions.sort(key=lambda s: s.date, reverse=True)
    return sessions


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
    checked_probes: dict[Path, ProbeResult],
) -> Iterator[ProbeResult]:
    """Overlap file reads, but resolve competing copies in discovery order."""
    def probe(path: Path) -> ProbeResult:
        stamp = file_stamp(path)
        if skip is None:
            return path, stamp, None, False
        previous = checked_probes.get(path)
        if previous is not None and previous[1] == stamp:
            if previous[3]:
                # Replay the exclusion into the new index. A miss for one
                # needle must never certify an empty index for other UUIDs.
                skip.exclude(str(path), stamp, previous[2], True)
            return previous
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

    def checked(path: Path) -> tuple[ProbeResult | None, bool]:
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
                if not interrupted:
                    checked_probes[result[0]] = result
                yield result
