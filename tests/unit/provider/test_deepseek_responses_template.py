"""Template contract for the DeepSeek Responses preset."""

from astrbot.core.config.defaults.provider_templates_chat import (
    PROVIDER_TEMPLATES_CHAT,
)


def test_deepseek_responses_template_keeps_fork_responses_fields() -> None:
    template = PROVIDER_TEMPLATES_CHAT["DeepSeek Responses"]

    assert template["id"] == "deepseek-responses"
    assert template["provider"] == "deepseek"
    assert template["type"] == "openai_responses"
    assert template["provider_type"] == "chat_completion"
    assert template["api_base"] == "https://api.deepseek.com/v1"
    assert template["timeout"] == 120
    assert template["responses_state_mode"] == "stateless"
    assert template["store"] is False
    assert template["responses_background"] is False
    assert template["web_search"]["enable"] is False
    assert template["proxy_mode"] == "inherit"
    assert template["proxy_url"] == ""
    assert template["custom_headers"] == {}
    assert "proxy" not in template
