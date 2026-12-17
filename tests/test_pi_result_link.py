from ai_r.parsers import pi, AgentName
from ai_r.outcome import ERROR_FLAG_RELIABLE_AGENTS


def test_pi_result_link():
    call = pi._pi_extract_message(
        {"role": "assistant", "content": [{"type": "toolCall", "id": "x", "name": "read"}]}
    )
    result = pi._pi_extract_message(
        {
            "role": "toolResult",
            "toolCallId": "x",
            "isError": True,
            "content": [{"type": "text", "text": "one"}, {"type": "text", "text": "two"}],
        }
    )
    assert call.tool_use[0]["tool_use_id"] == "x"
    assert result.tool_result == ({"tool_use_id": "x", "is_error": True, "content": "one\ntwo"},)
    assert AgentName.PI in ERROR_FLAG_RELIABLE_AGENTS
