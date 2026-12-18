"""Count publication risks in explicitly selected local UTF-8 material."""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import stat
from typing import Callable, Iterator

from .redact import redact_text

_LIMIT = 1024 * 1024
_HOME = re.compile(
    r"(?<![\w/])(?:"
    r"(?:file://)?/(?:home|Users)/[^/\s]+"
    r"|(?:file:///)?[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s]+)",
    re.I,
)
_ROLE = re.compile(r"(?:^|(?<=\r))[ \t]*(?:user|assistant|system)[ \t]*:[ \t]*\S", re.I | re.M)


@dataclass
class ScanResult:
    """Aggregate results suitable for printing even on incomplete scans."""

    files_scanned: int = 0
    findings: Counter[str] = field(default_factory=Counter)
    incomplete: Counter[str] = field(default_factory=Counter)

    @property
    def code(self) -> int:
        return 2 if self.incomplete else int(bool(self.findings))


@contextmanager
def _parent(path: Path) -> Iterator[tuple[int, str]]:
    """Anchor every component using a directory descriptor without following links."""
    path = path.absolute()
    if ".git" in path.parts:
        raise ValueError("excluded")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, path.name or "."
    finally:
        os.close(fd)


class _Skip(Exception):
    """Static reason for an unreadable input."""


def _read(fd: int, name: str, limit: int) -> tuple[str, tuple[int, int]]:
    before = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode):
        raise _Skip("non_regular")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not os.path.samestat(before, info):
            raise _Skip("changed")
        if info.st_size > limit:
            raise _Skip("too_large")
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        if len(data) > limit:
            raise _Skip("too_large")
        if after.st_mtime_ns != info.st_mtime_ns or after.st_size != info.st_size:
            raise _Skip("changed")
    if b"\0" in data:
        raise _Skip("non_text")
    try:
        return data.decode("utf-8-sig"), (info.st_dev, info.st_ino)
    except UnicodeDecodeError:
        raise _Skip("non_text") from None


def scan(path: Path, terms_file: Path | None = None) -> ScanResult:
    """Inspect a file or directory, accumulating counts without storing examples."""
    result = ScanResult()
    if not all(hasattr(os, name) for name in ("fwalk", "O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK")):
        result.incomplete["unsupported_platform"] += 1
        return result
    terms: set[str] = set()
    excluded = None
    if terms_file is not None:
        try:
            with _parent(terms_file) as (fd, name):
                content, excluded = _read(fd, name, 65536)
            terms = {line.strip().casefold() for line in content.splitlines() if line.strip()}
            if not 1 <= len(terms) <= 256:
                raise ValueError
        except (OSError, ValueError, _Skip):
            result.incomplete["terms_file"] += 1
            return result

    def inspect(fd: int, name: str) -> None:
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (info.st_dev, info.st_ino) == excluded:
                return
            text, identity = _read(fd, name, _LIMIT)
            if identity == excluded:
                return
            _, counts = redact_text(text)
            result.findings.update(counts)
            folded = text.casefold() if terms else ""
            for key, count in (("HOME_PATH", sum(1 for _ in _HOME.finditer(text))),
                               ("TRANSCRIPT_ROLE", sum(1 for _ in _ROLE.finditer(text))),
                               ("PRIVATE_TERM", sum(folded.count(term) for term in terms))):
                if count:
                    result.findings[key] += count
            result.files_scanned += 1
        except _Skip as error:
            result.incomplete[str(error)] += 1
        except OSError:
            result.incomplete["unreadable"] += 1

    _scan_tree(path, result, inspect)
    if not result.files_scanned and not result.incomplete:
        result.incomplete["no_files"] += 1
    return result


def _scan_tree(path: Path, result: ScanResult, inspect: Callable[[int, str], None]) -> None:
    def walk_error(_error: OSError) -> None:
        result.incomplete["unreadable"] += 1

    try:
        with _parent(path) as (fd, name):
            if stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                root = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    for _, dirs, files, base in os.fwalk(".", dir_fd=root, onerror=walk_error):
                        for child in dirs.copy():
                            if child == ".git" or stat.S_ISLNK(os.stat(child, dir_fd=base, follow_symlinks=False).st_mode):
                                dirs.remove(child)
                                if child != ".git":
                                    result.incomplete["non_regular"] += 1
                        for child in files:
                            if child != ".git":
                                inspect(base, child)
                finally:
                    os.close(root)
            else:
                inspect(fd, name)
    except (OSError, ValueError, RecursionError):
        result.incomplete["unreadable"] += 1
