"""System-originated Antigravity notices must survive mailbox filtering."""

import json

from ai_r.parsers import antigravity


def test_subagent_error_envelopes(tmp_path):
    intro = (
        "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
        "It is provided by the system as important information to pay attention to."
    )

    def notice(sender, body):
        return {
            "type": "SYSTEM_MESSAGE",
            "source": "SYSTEM",
            "status": "DONE",
            "content": f"{intro}\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=now "
            f"sender={sender} priority=MESSAGE_PRIORITY_HIGH content={body}\n</SYSTEM_MESSAGE>",
        }

    records = [
        notice("system", "The subagent reviewer encountered an error: code 429"),
        notice("system", "The subagent reviewer has stalled."),
        notice("peer", "The subagent reviewer has stalled."),
        notice("system", "Task completed successfully."),
    ]
    path = tmp_path / "transcript_full.jsonl"
    path.write_text("\n".join(map(json.dumps, records)))
    messages = antigravity._extract_messages_from_transcript(path)
    assert [message.text for message in messages] == [r["content"] for r in records[:2]]
