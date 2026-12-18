import copy
from collections.abc import Iterable
from sys import maxsize

import astrbot.api.message_components as Comp
from astrbot import logger
from astrbot.api import star
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest

from .group_chat_context import GroupChatContext
from .i18n import MESSAGES


def _iter_message_components(event: AstrMessageEvent):
    messages = getattr(getattr(event, "message_obj", None), "message", None)
    if not isinstance(messages, Iterable) or isinstance(messages, (str, bytes)):
        return ()
    return tuple(messages)


class Main(star.Star):
    def __init__(self, context: star.PluginContext) -> None:
        super().__init__(context)
        self.group_chat_context = None
        self._unregister_conversation_cleanup = None
        try:
            self.group_chat_context = GroupChatContext(self.context)
            if self.group_chat_context:
                self._unregister_conversation_cleanup = (
                    self.context.conversations.on_deleted(
                        current=self.group_chat_context.clear_session,
                        platform=self.group_chat_context.clear_platform,
                    )
                )
        except Exception as e:
            logger.error(f"group chat context init failed: {e}")

    async def terminate(self) -> None:
        unregister = self._unregister_conversation_cleanup
        if unregister is not None:
            unregister()
            self._unregister_conversation_cleanup = None

    @filter.event_message_type(filter.EventMessageType.ALL, priority=maxsize - 1)
    async def handle_empty_mention(self, event: AstrMessageEvent):
        """Wait for the next message when the user sent only a command prefix."""
        try:
            messages = event.get_messages()
            cfg = self.context.config.get(umo=event.unified_msg_origin)
            p_settings = cfg["platform_settings"]
            command_prefixes = cfg.get("command_prefixes", [])
            if len(messages) != 1:
                return
            if not p_settings.get("empty_mention_waiting", True):
                return

            is_command_prefix_only = (
                isinstance(messages[0], Comp.Plain)
                and messages[0].text.strip() in command_prefixes
            )
            if not is_command_prefix_only:
                return

            llm_access = cfg.get("llm_access") or {}
            mode = llm_access.get(
                "private" if event.is_private_chat() else "group",
                "prefix",
            )
            if mode not in {"open", "prefix", "off"}:
                mode = "prefix"
            if mode == "off":
                return

            messages_i18n = MESSAGES.get(
                await self.context.get_locale(event.unified_msg_origin),
                MESSAGES["zh-CN"],
            )
            if p_settings.get("empty_mention_waiting_need_reply", True):
                try:
                    # This handler stops the event before on_message runs, so a
                    # bare @ is never recorded. Record it before the awaits below:
                    # a group message arriving meanwhile would otherwise be
                    # recorded ahead of the mention and be wrongly included in
                    # this reply.
                    if self.group_chat_context and self.group_context_enabled(event):
                        try:
                            await self.group_chat_context.handle_message(event)
                        except Exception as e:
                            logger.error(f"group chat context: {e}")

                    curr_cid = await self.context.conversations.current_id(
                        event.unified_msg_origin,
                    )
                    conversation = None

                    if curr_cid:
                        conversation = await self.context.conversations.get(
                            event.unified_msg_origin,
                            curr_cid,
                        )
                    else:
                        curr_cid = await self.context.conversations.create(
                            event.unified_msg_origin,
                            platform_id=event.get_platform_id(),
                        )

                    yield event.request_llm(
                        prompt=(
                            "注意，你正在社交媒体上中与用户进行聊天，用户只发送了指令前缀，尚未输入内容，他可能会在接下来一条发送他想发送的内容。"
                            "你友好地询问用户想要聊些什么或者需要什么帮助，回复要符合人设，不要太过机械化。"
                            "请注意，你仅需要输出要回复用户的内容，不要输出其他任何东西"
                        ),
                        session_id=curr_cid,
                        contexts=[],
                        system_prompt="",
                        conversation=conversation,
                    )
                except Exception as e:
                    logger.error(f"LLM response failed: {e!s}")
                    yield event.plain_result(messages_i18n["empty_mention"])

            async def prefix_only_waiter(
                controller,
                event: AstrMessageEvent,
            ) -> None:
                if not event.message_str or not event.message_str.strip():
                    return
                new_event = copy.copy(event)
                new_event.set_extra("explicit_surface", True)
                self.context.messages.submit(new_event)
                event.stop_event()
                controller.stop()

            try:
                await self.context.messages.wait_for(
                    event,
                    prefix_only_waiter,
                    timeout_seconds=60,
                )
            except TimeoutError:
                pass
            except Exception as e:
                yield event.plain_result(messages_i18n["error"].format(detail=str(e)))
            finally:
                event.stop_event()
        except Exception as e:
            logger.error("handle_empty_mention error: " + str(e))

    def group_context_enabled(self, event: AstrMessageEvent):
        group_context_settings = self.context.config.get(umo=event.unified_msg_origin)[
            "provider_ltm_settings"
        ]
        return group_context_settings["group_icl_enable"]

    @filter.platform_adapter_type(filter.PlatformAdapterType.ALL)
    async def on_message(self, event: AstrMessageEvent) -> None:
        """群聊上下文感知"""
        message_components = _iter_message_components(event)
        has_context_content = False
        for comp in message_components:
            if isinstance(comp, Comp.Plain | Comp.Image | Comp.Json):
                has_context_content = True
                break

        group_context_enabled = False
        if self.group_chat_context:
            try:
                group_context_enabled = self.group_context_enabled(event)
            except Exception as e:
                logger.error(f"group chat context: {e}")

        if (
            not group_context_enabled
            or not self.group_chat_context
            or not has_context_content
        ):
            return
        # Skip recording if a command handler matched (e.g. /conversation reset,
        # /help, /conversation create). Slash commands are bot instructions, not group
        # chat context that should be injected into future LLM requests.
        if event.get_extra("handlers_parsed_params", {}):
            return
        try:
            await self.group_chat_context.handle_message(event)
        except Exception as e:
            logger.error(e)

    @filter.on_llm_request()
    async def decorate_llm_req(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """在请求 LLM 前注入提示词信息、Identifier、时间、回复内容等 System Prompt"""
        if self.group_chat_context and self.group_context_enabled(event):
            try:
                await self.group_chat_context.on_req_llm(event, req)
            except Exception as e:
                logger.error(f"group chat context: {e}")

    @filter.after_message_sent()
    async def after_message_sent(self, event: AstrMessageEvent) -> None:
        """消息发送后处理"""
        if self.group_chat_context and self.group_context_enabled(event):
            try:
                clean_session = event.get_extra("_clean_group_context_session", False)
                if clean_session:
                    await self.group_chat_context.remove_session(event)
            except Exception as e:
                logger.error(f"group chat context: {e}")
