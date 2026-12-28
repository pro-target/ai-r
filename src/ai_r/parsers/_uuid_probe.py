"""Conservative UUID tests on original UTF-8 sources, before event decoding."""
from __future__ import annotations

import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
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


def possible_file(path: Path, needle: bytes, *, minimum: int = 256 * 1024) -> bool:
    """Read a bounded window, including matches across chunk boundaries."""
    from ._common import MAX_JSONL_TOTAL_BYTES
    from ._history import file_stamp

    before = file_stamp(path)
    if before[2] < minimum:
        return True
    compressed = path.name.endswith(".jsonl.zst")
    with _reader(path, compressed) as read:
        tail = b""
        size = 0
        while chunk := read(_CHUNK):
            size += len(chunk)
            if size >= MAX_JSONL_TOTAL_BYTES:
                return True
            data = tail + chunk
            if possible(data, needle):
                return True
            tail = data[-35:]
    return (not compressed and size != before[2]) or file_stamp(path) != before


def claude_candidates(files: list[Path], needle: bytes) -> list[Path]:
    """Keep every copy of a duplicated stem for canonical resolution."""
    from ._history import mark_interrupted

    counts = Counter(path.stem for path in files)
    candidates = []
    for path in files:
        try:
            if counts[path.stem] > 1 or possible_file(path, needle, minimum=0):
                candidates.append(path)
        except OSError:
            mark_interrupted()
            candidates.append(path)
    return candidates


def possible_brain(brain: Path, needle: bytes, transcripts: tuple[str, ...]) -> bool:
    from ._history import mark_interrupted

    for name in transcripts:
        try:
            if possible_file(brain / name, needle, minimum=0):
                return True
        except FileNotFoundError:
            continue
        except OSError:
            mark_interrupted()
            return True
    try:
        return needle.decode() in (brain / "implementation_plan.md").read_text(encoding="utf-8").lower()
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError):
        mark_interrupted()
        return True


def brain_signature(roots: list[str]) -> tuple | None:
    """Only event sources and inputs to duplicate selection affect UUID membership."""
    from ._history import file_stamp, sessions_scan_signature
    from .antigravity import _TRANSCRIPT_CANDIDATES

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
            for brain in sorted(root.iterdir()):
                if not brain.is_dir():
                    continue
                entries.append((str(brain), file_stamp(brain)))
                transcript = False
                for name in (*_TRANSCRIPT_CANDIDATES, "implementation_plan.md"):
                    try:
                        entries.append((str(brain / name), file_stamp(brain / name)))
                        transcript |= name in _TRANSCRIPT_CANDIDATES
                    except FileNotFoundError:
                        continue
                # A metadata-only copy can win or disappear when a sibling
                # changes its title. Its eligibility needs the full inventory.
                if brain.name in seen and not (seen[brain.name] and transcript):
                    return None
                seen[brain.name] = transcript
    except OSError:
        return None
    return tuple(entries)


def database_misses(conn: sqlite3.Connection, ids: set[str], needle: bytes) -> set[str]:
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
    sources = {
        "message": ("session_id", "message NOT INDEXED"),
        "part": ("m.session_id", "part AS p NOT INDEXED JOIN message m ON p.message_id=m.id"),
        "session_message": ("session_id", "session_message NOT INDEXED"),
        "session_part": ("session_id", "session_part NOT INDEXED"),
    }
    misses = ids.copy()
    for name, (owner, source) in sources.items():
        if name not in tables:
            continue
        if tables[name] != "table":
            raise sqlite3.DatabaseError("nonstandard history source")
        data = "p.data" if name == "part" else "data"
        sql = (f"SELECT {owner}, CAST({data} AS BLOB), "
               f"typeof({data})='text' AND json_valid({data}) FROM {source}")
        for sid, raw, valid in conn.execute(sql):
            if sid in misses and (not valid or possible(raw, needle) or _uncertain(raw)):
                misses.remove(sid)
    return misses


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
