import copy
from collections.abc import Iterable
from sys import maxsize

import astrbot.api.message_components as Comp
from astrbot import logger
from astrbot.api import star
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.platform import MessageType
from astrbot.api.provider import ProviderRequest
from astrbot.core.pipeline.turn_router import (
    llm_access_from_config,
    longest_prefix_match,
)
from astrbot.core.utils.string_utils import to_halfwidth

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
            # Ignore empty text segments for detection without changing the event.
            messages = [
                message
                for message in event.get_messages()
                if not (isinstance(message, Comp.Plain) and not message.text.strip())
            ]
            cfg = self.context.config.get(umo=event.unified_msg_origin)
            p_settings = cfg["platform_settings"]
            command_prefixes = cfg.get("command_prefixes", [])
            if len(messages) != 1:
                return
            if not p_settings.get("empty_mention_waiting", True):
                return

            first_message = messages[0]
            if not isinstance(first_message, Comp.Plain):
                return
            bare_prefix = first_message.text.strip()
            normalized_prefixes = {
                to_halfwidth(prefix) for prefix in command_prefixes if prefix
            }
            if to_halfwidth(bare_prefix) not in normalized_prefixes:
                return

            access = llm_access_from_config(cfg)
            mode = access.private if event.is_private_chat() else access.group
            if mode == "off":
                return
            # A bare command prefix only greets when the active LLM access
            # policy admits it; in prefix mode it must also be an LLM prefix.
            wake_prefix_matches = (
                mode == "open"
                or longest_prefix_match(bare_prefix, access.prefixes) is not None
            )

            messages_i18n = MESSAGES.get(
                await self.context.get_locale(event.unified_msg_origin),
                MESSAGES["zh-CN"],
            )
            should_reply = (
                bool(p_settings.get("empty_mention_waiting_need_reply", True))
                and wake_prefix_matches
            )
            prepare_group_context = (
                should_reply
                and self.group_chat_context is not None
                and self.group_context_enabled(event)
                and event.get_message_type() == MessageType.GROUP_MESSAGE
            )
            group_context_recorded = False
            pending_follow_up: AstrMessageEvent | None = None

            async def prefix_only_waiter(
                controller,
                follow_event: AstrMessageEvent,
            ) -> None:
                nonlocal pending_follow_up
                if not follow_event.message_str or not follow_event.message_str.strip():
                    return
                new_event = copy.copy(follow_event)
                # Route the follow-up as an explicit turn on its second pass.
                new_event.is_wake = False
                new_event._extras = dict(follow_event.get_extra())
                new_event.set_extra("explicit_surface", True)
                if prepare_group_context:
                    pending_follow_up = new_event
                else:
                    self.context.messages.submit(new_event)
                follow_event.stop_event()
                controller.stop()

            wait = None
            try:
                wait = self.context.messages.start_wait(
                    event,
                    prefix_only_waiter,
                    timeout_seconds=60,
                )
                # A queued follow-up can run during greeting preparation.
                if should_reply:
                    try:
                        # Record the bare prefix before newer group messages can
                        # be recorded ahead of it.
                        if prepare_group_context and self.group_chat_context:
                            try:
                                await self.group_chat_context.handle_message(event)
                                group_context_recorded = True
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
                            await self.context.conversations.create(
                                event.unified_msg_origin,
                                platform_id=event.get_platform_id(),
                            )
                        request = event.request_llm(
                            prompt=messages_i18n["empty_mention_prompt"],
                            contexts=[],
                            system_prompt="",
                            conversation=conversation,
                        )
                        if group_context_recorded and self.group_chat_context:
                            try:
                                # Snapshot the greeting's history before the
                                # follow-up can record newer group messages.
                                await self.group_chat_context.on_req_llm(event, request)
                                event.set_extra("_empty_mention_context_prepared", True)
                            except Exception as e:
                                logger.error(f"group chat context: {e}")
                        reply = request
                    except Exception as e:
                        logger.error(f"LLM response failed: {e!s}")
                        reply = event.plain_result(messages_i18n["empty_mention"])
                    finally:
                        prepare_group_context = False
                        if pending_follow_up is not None:
                            self.context.messages.submit(pending_follow_up)
                    yield reply
                await wait.future
            except TimeoutError:
                # The 60s follow-up window elapsed without another message.
                pass
            except Exception as e:
                yield event.plain_result(messages_i18n["error"].format(detail=str(e)))
            finally:
                if wait is not None:
                    wait.close()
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
        if event.get_extra("_empty_mention_context_prepared", False):
            return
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
