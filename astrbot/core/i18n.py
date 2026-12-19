"""Localized Core replies, selected by the effective configuration profile."""

from collections.abc import Mapping
from typing import Any

CORE_MESSAGES = {
    "zh-CN": {
        "tool_call": "🔨 调用工具: {name}",
        "tool_call_pending": "🔨 调用工具...",
        "tool_result": "📎 返回结果: {result}",
        "llm_response_error": "LLM 响应错误: {detail}",
        "unknown_error": "未知错误",
        "reasoning": "🤔 思考: {content}\n\n────\n",
        "permission_denied": "您(ID: {sender_id})的权限不足以使用此指令。通过 /session info 获取 ID 并请管理员添加。",
        "plugin_handler_error": ":(\n\n在调用插件 {plugin} 的处理函数 {handler} 时出现异常：{detail}",
        "command_no_params": "无参数指令",
        "command_failed": "指令处理失败，请稍后重试。",
        "kb_context_header": "以下是相关的知识库内容,请参考这些信息回答用户的问题:\n",
        "kb_context_item": "【知识 {index}】\n来源: {kb_name} / {doc_name}\n内容: {content}\n相关度: {score:.2f}\n",
        "dify_image_default_prompt": "请描述这张图片。",
        "gemini_image_fallback": "这是图片",
    },
    "en-US": {
        "tool_call": "🔨 Calling tool: {name}",
        "tool_call_pending": "🔨 Calling tool...",
        "tool_result": "📎 Result: {result}",
        "llm_response_error": "LLM response error: {detail}",
        "unknown_error": "Unknown error",
        "reasoning": "🤔 Thinking: {content}\n\n────\n",
        "permission_denied": "You (ID: {sender_id}) do not have permission to use this command. Use /session info to get your ID and ask an administrator to grant access.",
        "plugin_handler_error": ":(\n\nAn error occurred in handler {handler} of plugin {plugin}: {detail}",
        "command_no_params": "No parameters",
        "command_failed": "Command processing failed. Please try again later.",
        "kb_context_header": "Here is the relevant knowledge base content. Please refer to this information when answering the user's question:\n",
        "kb_context_item": "[Knowledge {index}]\nSource: {kb_name} / {doc_name}\nContent: {content}\nRelevance: {score:.2f}\n",
        "dify_image_default_prompt": "Please describe this image.",
        "gemini_image_fallback": "Here is the image.",
    },
}


def get_config_locale(config: Mapping[str, Any]) -> str:
    """Read the bot reply language from an effective configuration.

    Args:
        config: Default or UMO-resolved configuration profile.

    Returns:
        A supported locale, defaulting to Chinese for missing or invalid values.
    """
    platform_settings = config.get("platform_settings")
    locale = (
        platform_settings.get("locale", "zh-CN")
        if isinstance(platform_settings, Mapping)
        else "zh-CN"
    )
    return locale if isinstance(locale, str) and locale in CORE_MESSAGES else "zh-CN"


def translate(key: str, locale: str = "zh-CN", **params: Any) -> str:
    """Format a built-in reply in the requested language.

    Args:
        key: Core message key.
        locale: Bot reply locale; unsupported locales fall back to Chinese.
        **params: Values interpolated into the translated message.

    Returns:
        The formatted reply.

    Raises:
        KeyError: The message key or a required interpolation parameter is missing.
    """
    return CORE_MESSAGES.get(locale, CORE_MESSAGES["zh-CN"])[key].format(**params)


__all__ = ["CORE_MESSAGES", "get_config_locale", "translate"]
