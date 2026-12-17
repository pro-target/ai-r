"""Shared CLI and MCP fixtures for reading Claude sessions."""

from pathlib import Path

import pytest


@pytest.fixture(scope="session")
def _first_claude_uuid(real_claude_dir: Path) -> str:
    """Discover one real id once, without sharing mutable parser state."""
    first = next(real_claude_dir.glob("*/*.jsonl"), None)
    if first is None:
        pytest.skip("no real Claude session on this host")
    return first.stem


@pytest.fixture(params=["synthetic", pytest.param("real", marks=pytest.mark.host)])
def claude_read_uuid(request: pytest.FixtureRequest) -> str:
    """Exercise the same read contract in isolation and with host resolution."""
    if request.param == "real":
        request.getfixturevalue("real_claude_home")
        return request.getfixturevalue("_first_claude_uuid")
    return request.getfixturevalue("fake_claude_session").stem
