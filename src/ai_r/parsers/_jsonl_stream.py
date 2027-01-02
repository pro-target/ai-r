"""Stream plain and compressed JSONL with per-read archive accounting."""
from __future__ import annotations

import codecs
import importlib
import io
import logging
import shutil
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from typing import IO, cast


# A link can be retargeted just for open(), even when pre- and post-read
# path stats agree. Check the actual opened descriptor before consuming it.
expected_files: ContextVar[dict[Path, tuple] | None] = ContextVar("expected_files", default=None)


def check_opened_file(path: Path, stream: IO) -> None:
    from ._history import file_stamp

    expected = expected_files.get()
    if expected is not None and file_stamp(stream.fileno()) != expected.get(path):
        raise OSError("Transcript changed during metadata lookup")


class MissingDecoder(OSError):
    pass


class InvalidArchive(OSError):
    pass


def report_archive_error(exc: OSError) -> None:
    reason = "source unavailable"
    if isinstance(exc, MissingDecoder):
        reason = "Zstandard decoding requires compression.zstd or the zstd executable"
    elif isinstance(exc, InvalidArchive):
        reason = "invalid or truncated archive"
    logging.getLogger(__name__).warning("Zstandard JSONL read incomplete: %s", reason)


# An archive's on-disk byte count can drastically underestimate the size of
# parsed messages. Charge its decompressed source bytes during cache fills.
_archive_read_sizes: ContextVar[dict[str, int] | None] = ContextVar(
    "archive_read_sizes", default=None
)


@contextmanager
def _zstd_reader(path: Path) -> Iterator[Callable[[int], bytes]]:
    """Read one decompressed chunk at a time and release the decoder on early exit."""
    try:
        zstd = importlib.import_module("compression.zstd")
    except ImportError:
        zstd = None
    if zstd is not None:
        try:
            with path.open("rb") as source:
                check_opened_file(path, source)
                with zstd.open(source, "rb") as stream:
                    yield stream.read1
        except (zstd.ZstdError, EOFError) as exc:
            raise InvalidArchive from exc
        return

    executable = shutil.which("zstd")
    if executable is None:
        raise MissingDecoder
    with path.open("rb") as source:
        check_opened_file(path, source)
        with subprocess.Popen(
            [executable, "-q", "-d", "-c"], stdin=source,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        ) as process:
            assert process.stdout is not None
            stdout = cast(io.BufferedReader, process.stdout)

            def read(size: int) -> bytes:
                chunk = stdout.read1(size)
                if not chunk and process.wait():
                    raise InvalidArchive
                return chunk

            try:
                yield read
            finally:
                if process.poll() is None:
                    process.kill()


@contextmanager
def jsonl_reader(
    path: Path, errors: str, source: Callable[[int], bytes] | None = None,
) -> Iterator[Callable[[int], str]]:
    if source is None and not path.name.endswith(".jsonl.zst"):
        with path.open("r", encoding="utf-8", errors=errors) as fh:
            check_opened_file(path, fh)
            yield fh.read
        return

    decoder = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8")(errors), True)
    sizes = _archive_read_sizes.get()
    key = str(path)
    with (_zstd_reader(path) if source is None else nullcontext(source)) as raw_read:
        def read(size: int) -> str:
            while True:
                data = raw_read(size)
                if sizes is not None and key in sizes:
                    sizes[key] += len(data)
                text = decoder.decode(data, final=not data)
                if data == b"" or text:
                    return text
        yield read


@contextmanager
def decoded_sizes(path: str) -> Iterator[dict[str, int]]:
    sizes = {path: 0} if path.endswith(".jsonl.zst") else {}
    token = _archive_read_sizes.set(sizes) if sizes else None
    try:
        yield sizes
    finally:
        if token is not None:
            _archive_read_sizes.reset(token)
