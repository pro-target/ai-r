"""Conservative UUID tests on original UTF-8 sources, before event decoding."""
from __future__ import annotations

import multiprocessing
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from ._jsonl_stream import _zstd_reader

# JSON can encode a UUID character, a backslash or the 'u' of a nested
# escape. Other control characters (e.g. terminal colours) are common.
_ESCAPED = re.compile(rb"\\u00(?:2[dD]|3[0-9]|[46][1-6]|5[cC]|75)")
_DIGITS = bytes.maketrans(b"123456789", b"000000000")
_LONG_INTEGER = b"0" * 640  # Smallest supported Python integer conversion limit.
_CHUNK = 1024 * 1024
MIN_DB_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class DatabaseFilter:
    needle: bytes
    exclude: Callable[[str, tuple, dict[str, str], set[str]], set[str]]


def possible(data: bytes, needle: bytes) -> bool:
    return needle in data.lower() or (b"\\u00" in data and _ESCAPED.search(data) is not None)


@contextmanager
def _reader(path: Path, compressed: bool) -> Iterator[Callable[[int], bytes]]:
    if compressed:
        with _zstd_reader(path) as read:
            yield read
    else:
        with path.open("rb") as stream:
            yield stream.read


class Probe:
    """Check every byte once, including the prefix consumed by the header parser."""

    def __init__(self, read: Callable[[int], bytes], needle: bytes) -> None:
        from ._common import MAX_JSONL_TOTAL_BYTES

        self._read = read
        self._needle = needle
        self._limit = MAX_JSONL_TOTAL_BYTES
        self._tail = b""
        self.size = 0
        self.match = False

    def read(self, size: int) -> bytes:
        chunk = self._read(size)
        self.size += len(chunk)
        if chunk and not self.match:
            boundary = self._tail + chunk[:35]
            self.match = (
                self.size >= self._limit
                or possible(chunk, self._needle)
                or bool(self._tail and possible(boundary, self._needle))
            )
            self._tail = chunk[-35:] if len(chunk) >= 35 else boundary[-35:]
        return chunk

    def finish(self) -> bool:
        while not self.match and self.read(_CHUNK):
            pass
        return self.match


def possible_file(path: Path, needle: bytes) -> bool:
    """Read a bounded window, including matches across chunk boundaries."""
    from ._history import file_stamp

    before = file_stamp(path)
    compressed = path.name.endswith(".jsonl.zst")
    with _reader(path, compressed) as read:
        probe = Probe(read, needle)
        if probe.finish():
            return True
    return (not compressed and probe.size != before[2]) or file_stamp(path) != before


def _filter_sources(paths: list[Path], check: Callable[[Path], bool]) -> list[Path]:
    from ._history import mark_interrupted, read_checked

    def probe(path: Path) -> tuple[bool, bool]:
        return read_checked(check, path)

    matches = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for path, (keep, interrupted) in zip(paths, pool.map(probe, paths), strict=True):
            if interrupted:
                mark_interrupted()
            if keep:
                matches.append(path)
    return matches


def claude_candidates(files: list[Path], needle: bytes) -> list[Path]:
    """Keep every copy of a duplicated stem for canonical resolution."""
    from ._history import mark_interrupted

    counts = Counter(path.stem for path in files)

    def check(path: Path) -> bool:
        try:
            return counts[path.stem] > 1 or possible_file(path, needle)
        except OSError:
            mark_interrupted()
            return True

    return _filter_sources(files, check)


def brain_candidates(brains: list[Path], needle: bytes, transcripts: tuple[str, ...]) -> set[str]:
    # Let canonical selection read duplicates in rank order. Lower-ranked
    # copies must not report failures when the first copy is usable.
    counts = Counter(p.name for p in brains)

    def check(path: Path) -> bool:
        return counts[path.name] > 1 or possible_brain(path, needle, transcripts)

    return {p.name for p in _filter_sources(brains, check)}


def possible_brain(brain: Path, needle: bytes, transcripts: tuple[str, ...]) -> bool:
    # Only the canonical reader knows which fallback files contribute events.
    for name in transcripts:
        try:
            if possible_file(brain / name, needle):
                return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    try:
        return needle.decode() in (brain / "implementation_plan.md").read_text(encoding="utf-8").lower()
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError):
        return True


def claude_signature(roots: list[str]) -> tuple | None:
    from ._history import sessions_scan_signature
    from .claude import _CLAUDE_SKIP_DIRS

    projects = sessions_scan_signature(roots[:1], skip_dirs=_CLAUDE_SKIP_DIRS, parallel=True)
    desktop = sessions_scan_signature(roots[1:])
    if projects is None or desktop is None:
        return None
    return projects + desktop


def _brain_files(brain: Path) -> tuple[list[tuple], bool] | None:
    from ._history import file_stamp
    from .antigravity import _TRANSCRIPT_CANDIDATES

    entries: list[tuple] = [(str(brain), file_stamp(brain))]
    transcript = False
    for name in (*_TRANSCRIPT_CANDIDATES, "implementation_plan.md"):
        try:
            entries.append((str(brain / name), file_stamp(brain / name)))
            transcript |= name in _TRANSCRIPT_CANDIDATES
        except FileNotFoundError:
            continue
        # A plan can become visible when a parent supplies its title.
        if not transcript or not (brain / name).is_file():
            return None
    return entries, transcript


def brain_signature(roots: list[str]) -> tuple | None:
    """Only event sources and inputs to duplicate selection affect UUID membership."""
    from ._history import sessions_scan_signature

    entries = []
    seen: dict[str, bool] = {}
    try:
        for root in map(Path, roots):
            if root.name != "brain":
                metadata = sessions_scan_signature([str(root)])
                if metadata is None:
                    return None
                entries.append(metadata)
                continue
            if not root.is_dir():
                entries.append((str(root), None))
                continue
            brains = sorted(path for path in root.iterdir() if path.is_dir())
            with ThreadPoolExecutor(max_workers=4) as pool:
                for brain, result in zip(brains, pool.map(_brain_files, brains), strict=True):
                    if result is None:
                        return None
                    files, transcript = result
                    # A metadata-only copy can change which sibling wins.
                    if brain.name in seen and not (seen[brain.name] and transcript):
                        return None
                    seen[brain.name] = transcript
                    entries.extend(files)
    except OSError:
        return None
    return tuple(entries)


def _probe_range(task: tuple[str, tuple[str, int, int], bytes]) -> set[str]:
    from ._zcode_inventory import _MMAP_BYTES
    from ._opencode_db import _sqlite_text

    path, (table, start, end), needle = task
    owner = "session_id" if table == "message" else "message_id"
    sql = (f"SELECT {owner}, CAST(data AS BLOB), typeof(data)='text' AND json_valid(data) "
           f"FROM {table} WHERE rowid BETWEEN ? AND ?")
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.text_factory = _sqlite_text
        db.execute(f"PRAGMA mmap_size={_MMAP_BYTES}")
        return {key for key, raw, valid in db.execute(sql, (start, end))
                if possible_row(raw, valid, needle)}


def _probe_hints(conn: sqlite3.Connection, path: str, parts: int) -> Generator[None, None, None]:
    from ._zcode_inventory import _read_ahead

    # A file-wide hint can pull in mostly deleted data after compaction.
    try:
        free = conn.execute("PRAGMA freelist_count").fetchone()
        pages = conn.execute("PRAGMA page_count").fetchone()
        if free and pages and free[0] * 2 < pages[0]:
            yield from _read_ahead(path, os.stat(path).st_size, parts)
    except (OSError, sqlite3.Error):
        return


def probe_ranges(conn: sqlite3.Connection, path: str, ids: set[str], needle: bytes) -> set[str] | None:
    """Return possible owners. None delegates the entire check to the serial probe."""
    from ._zcode_inventory import WORKERS, _has_message_key, _hash_ranges

    if conn.in_transaction or WORKERS < 2 or multiprocessing.current_process().daemon:
        return None
    if not _has_message_key(conn.cursor()):
        return None
    for table, key in (("message", "id"), ("part", "message_id")):
        columns = conn.execute(f"PRAGMA table_info({table})")
        if not any(row[1] == key and row[2].upper() == "TEXT" for row in columns):
            return None
        schema = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()
        if not schema or "COLLATE" in schema[0].upper():
            return None
    jobs = _hash_ranges(conn)
    if not jobs or len(jobs) < 2:
        return None
    possible: set[str] = set()
    try:
        with ProcessPoolExecutor(max_workers=min(8, WORKERS, len(jobs)),
                                 mp_context=multiprocessing.get_context("spawn")) as pool:
            results = pool.map(_probe_range, ((path, job, needle) for job in jobs))
            with closing(_probe_hints(conn, path, len(jobs))) as hints:
                next(hints, None)
                for (table, _, _), keys in zip(jobs, results, strict=True):
                    if table == "message":
                        possible.update(keys)
                    else:
                        for mid in keys:
                            if not isinstance(mid, str):
                                return None
                            row = conn.execute("SELECT session_id FROM message WHERE id=?", (mid,)).fetchone()
                            if row:
                                possible.add(row[0])
                    next(hints, None)
    except (OSError, RuntimeError, sqlite3.Error, ValueError):
        return None
    return ids & possible


def database_misses(conn: sqlite3.Connection, ids: set[str], needle: bytes, *, path: str = "") -> set[str]:
    """Check all payload sources, including v2 inline content and legacy tails.

    Follow the message owner for legacy parts. Unreadable or ambiguous rows
    must still reach the ordinary reader, which reports incomplete history.
    """
    from ._opencode_db import _check_session_keys

    _check_session_keys(conn, ("message", "session_message", "session_part"))
    if conn.execute("PRAGMA encoding").fetchone()[0] != "UTF-8":
        raise sqlite3.DatabaseError("unsupported encoding")
    conn.execute("PRAGMA mmap_size=2147418112")
    tables = {row[0].lower(): row[1] for row in conn.execute(
        "SELECT name,type FROM sqlite_master WHERE type IN ('table','view')"
    )}
    misses = ids.copy()
    if path and tables.get("message") == tables.get("part") == "table":
        candidates = probe_ranges(conn, path, ids, needle)
        if candidates is not None:
            misses.difference_update(candidates)
            tables.pop("message")
            tables.pop("part")
    sources = {
        "message": ("session_id", "message NOT INDEXED"),
        "part": ("m.session_id", "part AS p NOT INDEXED JOIN message m ON p.message_id=m.id"),
        "session_message": ("session_id", "session_message NOT INDEXED"),
        "session_part": ("session_id", "session_part NOT INDEXED"),
    }
    for name, (owner, source) in sources.items():
        if name not in tables:
            continue
        if tables[name] != "table":
            raise sqlite3.DatabaseError("nonstandard history source")
        data = "p.data" if name == "part" else "data"
        sql = (f"SELECT {owner}, CAST({data} AS BLOB), "
               f"typeof({data})='text' AND json_valid({data}) FROM {source}")
        for sid, raw, valid in conn.execute(sql):
            if sid in misses and possible_row(raw, valid, needle):
                misses.remove(sid)
    return misses


def possible_row(raw: bytes, valid: bool, needle: bytes) -> bool:
    return not valid or possible(raw, needle) or _uncertain(raw)


def _uncertain(raw: bytes) -> bool:
    # SQLite json_valid accepts some inputs rejected by Python's reader.
    if not raw.lstrip().startswith(b"{") or b"\0" in raw:
        return True
    if len(raw) >= len(_LONG_INTEGER) and _LONG_INTEGER in raw.translate(_DIGITS):
        return True
    if not raw.isascii():
        try:
            raw.decode("utf-8")
        except UnicodeError:
            return True
    return False
