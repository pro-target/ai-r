"""Exercise shell redirects against isolated Antigravity and Pi histories."""

import json
from pathlib import Path

import pytest

from ai_r.find_file_edits import find_file_edits
from ai_r.session_diff import session_diff

TARGET = "/repo/lab/report.txt"
SESSION = "12345678-1234-4234-8234-123456789abc"


@pytest.fixture
def shell_history(
    fake_antigravity_brain_with_transcript: Path, fake_pi_session_with_tools: Path
) -> None:
    brain = fake_antigravity_brain_with_transcript
    brain = brain.rename(brain.with_name(SESSION))
    transcript = brain / ".system_generated/logs/transcript_full.jsonl"
    calls = [
        (
            "run_command",
            {"CommandLine": json.dumps(rf'echo x > "file\" backup"; echo "first" > {TARGET}')},
        ),
        ("run_command", {"CommandLine": f"cat {TARGET}"}),
        ("run_command", {"CommandLine": f"echo 'example > {TARGET}'"}),
        ("run_command", {"CommandLine": f"cat {TARGET} # example > {TARGET}"}),
        ("run_command", {"CommandLine": rf"echo \> {TARGET}"}),
        ("run_command", {"CommandLine": f'echo x > {TARGET}".bak"'}),
        ("run_command", {"CommandLine": f"echo x > '{TARGET}''.bak'"}),
        ("run_command", {"CommandLine": rf"echo x > {TARGET}\ backup"}),
        (
            "run_command",
            {"CommandLine": f"cat <<'EOF'\nx > {TARGET}\nEOF\necho more >> '{TARGET}'"},
        ),
        (
            "run_command",
            {"CommandLine": f"cat {TARGET} >/dev/null; echo x >/dev/stdout; echo y >/dev/stderr"},
        ),
        ("write_to_file", {"TargetFile": "/repo/other.txt", "CodeContent": "ok"}),
    ]
    with transcript.open("a") as stream:
        for i, (name, args) in enumerate(calls, 2):
            row = {
                "step_index": i,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": f"2026-06-14T10:00:{10 + i}Z",
                "tool_calls": [{"name": name, "args": args}],
            }
            stream.write(json.dumps(row) + "\n")

    with fake_pi_session_with_tools.open("a") as stream:
        stream.write(
            json.dumps(
                {
                    "type": "message",
                    "message": {
                        "role": "assistant",
                        "timestamp": 1_718_360_010_000,
                        "content": [
                            {
                                "type": "toolCall",
                                "name": "write",
                                "arguments": {"path": "/other/report.txt", "content": "other"},
                            }
                        ],
                    },
                }
            )
            + "\n"
        )


def test_search_distinguishes_redirects_from_mentions(shell_history: None) -> None:
    hits = find_file_edits(path="report.txt")["records"]
    assert any(r["file"] == "/other/report.txt" and r["session_uuid"] == "pi-tools-1" for r in hits)
    rows = find_file_edits(path=TARGET)["records"]
    assert sorted((r["session_uuid"], r["file"], r["input"]["edit"]) for r in rows) == [
        (SESSION, TARGET, "append"),
        (SESSION, TARGET, "write"),
    ]


def test_session_diff_keeps_redirects_and_structured_writes(shell_history: None) -> None:
    files = session_diff(SESSION, "antigravity")["files"]
    assert [f["file"] for f in files] == [TARGET, "/repo/other.txt"]
    assert [e["hunks"][0]["mode"] for e in files[0]["edits"]] == ["write", "append"]
