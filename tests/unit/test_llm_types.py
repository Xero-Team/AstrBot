from astrbot.core.agent.llm_types import LLMResponse
from astrbot.core.message.message_event_result import MessageChain


def test_llm_response_preserves_chain_text_when_completion_is_omitted() -> None:
    chain = MessageChain().message("text from chain")

    response = LLMResponse(role="assistant", result_chain=chain)

    assert response.completion_text == "text from chain"


def test_llm_response_applies_explicit_text_to_provided_chain() -> None:
    chain = MessageChain().message("stale text")

    response = LLMResponse(
        role="assistant",
        completion_text="replacement text",
        result_chain=chain,
    )

    assert response.completion_text == "replacement text"


def test_function_tool_calls_preserve_non_ascii_and_escape_lone_surrogates() -> None:
    response = LLMResponse(
        role="assistant",
        tools_call_args=[{"query": "你好"}, {"query": "bad\ud800"}],
        tools_call_name=["search", "search"],
        tools_call_ids=["call-1", "call-2"],
    )

    calls = response.to_function_tool_calls_model()
    assert calls[0].function is not None
    assert calls[0].function.arguments == '{"query": "你好"}'
    assert calls[1].function is not None
    assert calls[1].function.arguments == '{"query": "bad\\ud800"}'
