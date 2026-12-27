import pytest

from ai_r.events._common import _sha256
from ai_r.events.model import _messages_to_events
from ai_r.origin import classify_origin
from ai_r.parsers.claude import _message_from_record
from ai_r.parsers.models import Message


@pytest.mark.parametrize(("text", "extra", "origin"), [
    ("hello", {}, "human"),
    ("<task-notification> done", {}, "harness"),
    ("<USER_REQUEST>hi</USER_REQUEST>", {}, "human"),
    ("generated summary", {"semantics": {"origin": "agent_runtime"}}, "harness"),
    ("<command-name>x", {"origin": "human"}, "ambiguous"),
    ("unmarked", {"origin": "harness"}, "harness"),
])
def test_classify(text, extra, origin):
    assert classify_origin(Message(role="user", text=text, extra=extra)) == origin


@pytest.mark.parametrize(("kind", "text", "origin"), [
    ("human", "hello", "human"),
    ("task-notification", "generated summary", "harness"),
    ("human", "<task-notification> text", "ambiguous"),
])
def test_claude_raw_origin_keeps_historical_hash(kind, text, origin):
    msg = _message_from_record({"type": "user", "origin": {"kind": kind},
                                "message": {"role": "user", "content": text}})
    event, = _messages_to_events([msg], session_id="s", agent="claude", session_ts=None)
    assert {"origin": origin} in event.refs
    assert event.id == "s:0"
    assert event.sha256 == _sha256("user_turn", text, ())


def test_zcode_preserves_previous_origin_hash_on_conflict():
    text = "<command-name>clear"
    msg = Message(role="user", text=text, extra={"origin": "human"})
    event, = _messages_to_events([msg], session_id="z", agent="zcode", session_ts=None)
    assert event.refs == ({"origin": "ambiguous"},)
    assert event.sha256 == _sha256("user_turn", text, ({"origin": "human"},))


def test_standalone_workspace_rules_preserve_text_without_inventing_human_provenance():
    rules = "# AGENTS.md instructions for /repo\n\n<INSTRUCTIONS>\nOK\n</INSTRUCTIONS>"
    messages = [Message(role="user", text=text) for text in (
        rules, rules + "\nPlease explain", "# AGENTS.md instructions for /repo",
    )]
    events = _messages_to_events(messages, session_id="s", agent="codex", session_ts=None)
    assert [e.id for e in events] == ["s:0", "s:1", "s:2"]
    assert events[0].text == rules
    assert events[0].sha256 == _sha256("user_turn", rules, ())
    assert [classify_origin(m) for m in messages] == ["ambiguous", "human", "human"]
    assert {"origin": "ambiguous"} in events[0].refs


def test_archived_codex_context_keeps_positions_without_attributing_rules_to_user():
    rules = "# AGENTS.md instructions\n\n<INSTRUCTIONS>\nOK\n</INSTRUCTIONS>"
    envelope = rules + "\n<environment_context>\n  <cwd>/work</cwd>\n</environment_context>"
    texts = [envelope, rules, envelope + "\nPlease explain", rules + "\nPlease explain",
             "# AGENTS.md instructions", "Proceed"]
    messages = [Message(role="user", text=text) for text in texts]
    events = _messages_to_events(messages, session_id="s", agent="codex", session_ts=None)
    assert [e.id for e in events] == [f"s:{i}" for i in range(len(texts))]
    assert [e.sha256 for e in events] == [_sha256("user_turn", t, ()) for t in texts]
    assert [e.refs[-1]["origin"] for e in events] == ["ambiguous"] * 2 + ["human"] * 4
