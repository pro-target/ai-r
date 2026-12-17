"""Public audit inventory on hermetic transcripts."""
import json

import pytest

from ai_r.dossier import dossier
from ai_r.events import get_body


@pytest.fixture
def transcript(tmp_sessions_dir):
    sid = "dossier-fixture"
    root = tmp_sessions_dir / ".claude/projects/test"
    root.mkdir(parents=True, exist_ok=True)
    secret = "sk-" + "A1" * 20
    records = [
        ("user", "hello " + secret),
        ("assistant", [{"type": "tool_use", "name": "Edit", "id": "edit",
                        "input": {"file_path": "/repo/src/a.py"}}]),
        ("user", "x" * 1000),
    ]
    with (root / (sid + ".jsonl")).open("w") as stream:
        for role, content in records:
            json.dump({"type": role, "cwd": "/repo", "sessionId": sid,
                       "timestamp": "2026-07-01T00:00:00Z",
                       "message": {"role": role, "content": content}}, stream)
            stream.write("\n")
    return sid, secret


def test_dossier_turn_inventory(transcript):
    sid, secret = transcript
    result = dossier(sid, agent="claude", chain_hops=0)
    assert secret not in json.dumps(result)
    assert result["profile"] == "lite"
    block, = result["sessions"]
    assert block["uuid"] == sid
    assert block["repos"]["major"][0]["files"] == ["/repo/src/a.py"]
    assert block["counters"]["raw_user_turns"] == 2
    first, last = block["user_turns"]
    assert first["_body"] == get_body(first["id"], agent="claude")["text"]
    assert last["body_required"] and last["sha256"]
    assert get_body(last["id"], agent="claude")["text"] == "x" * 1000
    assert result == dossier([sid, sid], agent="claude", chain_hops=0)


def test_dossier_tiny_budget_preserves_turn_ids(transcript):
    result = dossier(transcript[0], agent="claude", chain_hops=0, budget_tokens=1)
    assert result["budget"]["over_budget"] and result["dossier_truncated"]
    assert len(result["sessions"][0]["user_turns"]) == 2


@pytest.mark.parametrize("ids,kw", [([], {}), ("x", {"budget_tokens": False}),
                                    ("x", {"chain_hops": -1}), ("x", {"redact": 1})])
def test_invalid_arguments(ids, kw):
    with pytest.raises(ValueError):
        dossier(ids, **kw)


def test_answer_is_attached_to_original_call(transcript, tmp_sessions_dir):
    sid, _ = transcript
    path = next(tmp_sessions_dir.rglob("*.jsonl"))
    calls = [
        ("assistant", [{"type": "tool_use", "id": "ask-17", "name": "AskUserQuestion",
                        "input": {"questions": [{"question": "Which?", "options": []}]}}]),
        ("user", [{"type": "tool_result", "tool_use_id": "ask-17",
                   "content": '"Which?"="blue"'}]),
        ("assistant", [{"type": "tool_use", "id": "spawn", "name": "Task", "input": {}}]),
    ]
    with path.open("a") as stream:
        for role, content in calls:
            print(json.dumps({"type": role, "sessionId": sid, "message": {
                "role": role, "content": content}}), file=stream)
    result = dossier(sid, agent="claude", chain_hops=0)
    block, = result["sessions"]
    answer, = block["ask_pairs"]
    assert answer["_answer_text"] == "blue"
    assert answer["tool_use_id"] == "ask-17"
    assert answer["message_index"] < answer["answer_message_index"]
    assert result["profile"] == "full"
    assert block["subagents"]["roster_mismatch"]
    assert block["subagents"]["raw_spawn_count"] == 1
    assert block["subagents"]["fs_count"] == 0


def test_secret_cut_at_title_boundary(transcript, tmp_sessions_dir):
    sid, _ = transcript
    path = next(tmp_sessions_dir.rglob("*.jsonl"))
    records = [json.loads(line) for line in path.read_text().splitlines()]
    records[0]["message"]["content"] = "p" * 79 + " " + "ghp_" + "A1" * 18
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    child = path.with_suffix("") / "subagents" / "agent-child.jsonl"
    child.parent.mkdir(parents=True)
    child.write_text(path.read_text())
    result = dossier(sid, agent="claude", chain_hops=0)
    assert "ghp_A1" not in json.dumps(result)


def test_relative_edit_leaving_project(transcript, tmp_sessions_dir):
    path = next(tmp_sessions_dir.rglob("*.jsonl"))
    path.write_text(path.read_text().replace("/repo/src/a.py", "../other/a.py"))
    result = dossier(transcript[0], agent="claude", chain_hops=0)
    repos = result["sessions"][0]["repos"]
    assert not repos["major"]
    assert repos["minor"][0]["root"] == "/other"


def test_pretty_printed_budget(transcript):
    result = dossier(transcript[0], agent="claude", chain_hops=0)
    assert result["budget"]["estimated_tokens"] == (len(json.dumps(
        result, ensure_ascii=False, indent=2) + "\n") + 3) // 4


def test_two_asks_in_same_result_message(transcript, tmp_sessions_dir):
    sid, _ = transcript
    path = next(tmp_sessions_dir.rglob("*.jsonl"))
    calls = [{"type": "tool_use", "id": key, "name": "AskUserQuestion",
              "input": {"questions": [{"question": key, "options": []}]}} for key in ("x", "y")]
    answers = [{"type": "tool_result", "tool_use_id": key,
                "content": f'"{key}"="yes"'} for key in ("y", "x")]
    with path.open("a") as stream:
        for role, content in (("assistant", calls), ("user", answers)):
            print(json.dumps({"type": role, "sessionId": sid, "message": {
                "role": role, "content": content}}), file=stream)
    pairs = dossier(sid, agent="claude", chain_hops=0)["sessions"][0]["ask_pairs"]
    assert [(p["question_preview"], p["tool_use_id"]) for p in pairs] == [("y", "y"), ("x", "x")]


def test_colliding_short_ids_have_unique_turn_keys(transcript, tmp_sessions_dir):
    sid, _ = transcript
    path = next(tmp_sessions_dir.rglob("*.jsonl"))
    other = sid + "-other"
    path.with_name(other + ".jsonl").write_text(path.read_text().replace(sid, other))
    blocks = dossier([sid, other], agent="claude", chain_hops=0)["sessions"]
    keys = [t["key"] for block in blocks for t in block["user_turns"]]
    assert len(keys) == len(set(keys))
