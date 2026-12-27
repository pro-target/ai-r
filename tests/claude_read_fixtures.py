"""Shared CLI and MCP fixtures for reading Claude sessions."""

import json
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


def write_claude_edit_session(
    tmp_sessions_dir: Path,
    uuid: str,
    *,
    turns: list[tuple[str, str, str]],
    proj: str = "proj-ss",
    base_ts: str = "2026-06-14T10:0",
) -> None:
    """Write a Claude JSONL of (user_text, tool_name, file_path) edit turns."""
    records: list[dict] = []
    for i, (user_text, tool_name, file_path) in enumerate(turns):
        records.append(
            {
                "type": "user",
                "message": {"role": "user", "content": user_text},
                "timestamp": f"{base_ts}{i}:00Z",
                "sessionId": uuid,
            }
        )
        records.append(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": f"Editing {file_path}."},
                        {
                            "type": "tool_use",
                            "name": tool_name,
                            "input": {
                                "file_path": file_path,
                                "old_string": "a",
                                "new_string": "b",
                            },
                        },
                    ],
                },
                "timestamp": f"{base_ts}{i}:05Z",
                "sessionId": uuid,
            }
        )
    jsonl = tmp_sessions_dir / ".claude" / "projects" / proj / f"{uuid}.jsonl"
    jsonl.parent.mkdir(parents=True, exist_ok=True)
    jsonl.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
