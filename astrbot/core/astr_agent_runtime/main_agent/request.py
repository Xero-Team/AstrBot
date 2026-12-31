"""Request collection, reminders and loop context preparation."""

import datetime
import zoneinfo
from copy import deepcopy
from typing import TYPE_CHECKING

from astrbot import logger
from astrbot.core import agent_media
from astrbot.core.agent.chat_model import ChatModel
from astrbot.core.agent.context.round_utils import split_into_rounds
from astrbot.core.agent.llm_types import ProviderRequest
from astrbot.core.agent.message import TextPart
from astrbot.core.conversation_mgr import (
    DIALOGUE_LOOP_SCOPE,
    WORK_LOOP_SCOPE,
    load_sanitized_history,
)
from astrbot.core.conversation_models import Conversation
from astrbot.core.message.components import Reply
from astrbot.core.message.json_card import coalesce_prompt_with_json_cards
from astrbot.core.message.mention_render import supplement_mention_display
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.utils.string_utils import (
    interpolate_placeholders,
    normalize_and_dedupe_strings,
)

from . import (
    computer_use,
    config,
    knowledge_base,
    persona,
    providers,
    web_search,
    workspace,
)

if TYPE_CHECKING:
    from astrbot.core.execution_context import CoreExecutionContext

WEEKDAY_NAMES = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)


async def _get_session_conv(
    event: AstrMessageEvent,
    plugin_context: CoreExecutionContext,
    scope: str = DIALOGUE_LOOP_SCOPE,
) -> Conversation:
    """Resolve the conversation a loop owns, creating it on first use.

    Args:
        event: The message event being processed.
        plugin_context: Runtime services providing the conversation manager.
        scope: The owning loop. The dialogue loop uses its session's current
            conversation; the work loop owns a separate conversation so the
            two loops never write one history.

    Returns:
        The conversation this loop reads and writes.

    Raises:
        RuntimeError: The conversation could not be created.
    """
    conv_mgr = plugin_context.conversation_manager
    umo = event.unified_msg_origin
    cid = await conv_mgr.get_curr_conversation_id(umo, scope)
    if not cid:
        cid = await conv_mgr.new_conversation(umo, event.get_platform_id(), scope=scope)
    conversation = await conv_mgr.get_conversation(umo, cid)
    if not conversation:
        cid = await conv_mgr.new_conversation(umo, event.get_platform_id(), scope=scope)
        conversation = await conv_mgr.get_conversation(umo, cid)
    if not conversation:
        raise RuntimeError("无法创建新的对话。")
    return conversation


_LOOP_HANDOFF_TURNS = 4


async def _prepare_loop_contexts(
    event: AstrMessageEvent,
    plugin_context: CoreExecutionContext,
    conversation: Conversation,
    *,
    is_work_run: bool,
    dual_loop_enabled: bool,
) -> list[dict]:
    """Return the provider contexts for one loop's run.

    The two loops keep separate histories.  A work run starts from none: the
    conversation loop hands it the task through the work tool, so its stored
    history never feeds back into later work.  A conversation run keeps its
    own history and additionally receives the work loop's recent complete
    turns as provider-only context, so the chat can refer to what the work
    loop produced.  Handed over turns carry ``_no_save`` and are never written
    into either history; they are reduced to their text roles, because tool
    calls would otherwise arrive without the results their provider requires.

    Args:
        event: The message event being processed.
        plugin_context: Runtime services providing the conversation manager.
        conversation: The conversation this loop owns.
        is_work_run: Whether this run belongs to the BTW work loop.
        dual_loop_enabled: Whether this profile enables BTW and its work loop.

    Returns:
        Provider contexts, oldest first.
    """
    if is_work_run:
        return []
    contexts = load_sanitized_history(conversation.history)
    if not dual_loop_enabled:
        return contexts
    conv_mgr = plugin_context.conversation_manager
    work_cid = await conv_mgr.get_curr_conversation_id(
        event.unified_msg_origin, WORK_LOOP_SCOPE
    )
    if not work_cid:
        return contexts
    if work_cid == conversation.cid:
        # The two loops can now commit to the same conversation. Preserve
        # any work accepted between this read and the chat receipt.
        event.set_extra("_history_merge_base", deepcopy(contexts))
        return contexts
    work_conversation = await conv_mgr.get_conversation(
        event.unified_msg_origin, work_cid
    )
    if work_conversation is None:
        return contexts
    return contexts + _provider_only_turns(
        load_sanitized_history(work_conversation.history)
    )


def _coerce_tool_history_int(value: object, *, default: int, minimum: int) -> int:
    """Return a bounded positive integer setting for tool history projection."""
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value if value >= minimum else minimum


def _provider_only_turns(history: list[dict]) -> list[dict]:
    """Return the trailing complete turns of ``history``, marked provider-only."""
    complete: list[list[dict]] = []
    for group in reversed(split_into_rounds(history)):
        # Check completion before projecting away the tools. An explanation
        # accompanying a tool call does not finish the turn.
        last = next(
            (
                item
                for item in reversed(group)
                if isinstance(item, dict) and item.get("role") != "_checkpoint"
            ),
            None,
        )
        if (
            not last
            or last.get("role") != "assistant"
            or last.get("tool_calls")
            or not last.get("content")
        ):
            continue
        turn: list[dict] = []
        for message in group:
            if not isinstance(message, dict) or message.get("role") not in {
                "user",
                "assistant",
            }:
                continue
            if not message.get("content"):
                continue
            item = {
                "role": message["role"],
                "content": message["content"],
                "_no_save": True,
            }
            if message.get("_turn_continuation"):
                item["_turn_continuation"] = True
            turn.append(item)
        if (
            turn
            and turn[0]["role"] == "user"
            and not turn[0].get("_turn_continuation")
            and turn[-1]["role"] == "assistant"
        ):
            complete.append(turn)
            if len(complete) == _LOOP_HANDOFF_TURNS:
                break
    return [item for turn in reversed(complete) for item in turn]


def _apply_prompt_prefix(req: ProviderRequest, cfg: dict) -> None:
    prefix = cfg.get("prompt_prefix")
    if not prefix:
        return
    prompt = req.prompt or ""
    if "{{prompt}}" in prefix:
        req.prompt = interpolate_placeholders(prefix, {"prompt": prompt})
    else:
        req.prompt = f"{prefix}{prompt}"


def _append_system_reminders(
    event: AstrMessageEvent,
    req: ProviderRequest,
    cfg: dict,
    timezone: str | None,
) -> None:
    persistent_system_parts: list[str] = []
    transient_system_parts: list[str] = []
    if cfg.get("identifier"):
        user_id = event.message_obj.sender.user_id
        user_nickname = event.message_obj.sender.nickname
        persistent_system_parts.append(f"User ID: {user_id}, Nickname: {user_nickname}")

    if cfg.get("group_name_display") and event.message_obj.group_id:
        if not event.message_obj.group:
            logger.error(
                "Group name display enabled but group object is None. Group ID: %s",
                event.message_obj.group_id,
            )
        else:
            group_name = event.message_obj.group.group_name
            if group_name:
                persistent_system_parts.append(f"Group name: {group_name}")

    if cfg.get("datetime_system_prompt"):
        now = None
        if timezone:
            try:
                now = datetime.datetime.now(zoneinfo.ZoneInfo(timezone))
            except Exception as exc:  # noqa: BLE001
                logger.error("时区设置错误: %s, 使用本地时区", exc)
        if now is None:
            now = datetime.datetime.now().astimezone()
        current_time = now.strftime("%Y-%m-%d %H:%M (%Z)")
        weekday = WEEKDAY_NAMES[now.weekday()]
        transient_system_parts.append(
            f"Current datetime: {current_time}, Weekday: {weekday}"
        )

    if persistent_system_parts:
        req.extra_user_content_parts.append(
            TextPart(
                text=(
                    "<system_reminder>"
                    + "\n".join(persistent_system_parts)
                    + "</system_reminder>"
                )
            )
        )
    if transient_system_parts:
        req.extra_user_content_parts.append(
            TextPart(
                text=(
                    "<system_reminder>"
                    + "\n".join(transient_system_parts)
                    + "</system_reminder>"
                )
            ).mark_as_temp()
        )


async def _decorate_llm_request(
    event: AstrMessageEvent,
    req: ProviderRequest,
    plugin_context: CoreExecutionContext,
    config: config.MainAgentBuildConfig,
    provider: ChatModel | None = None,
) -> None:
    cfg = config.provider_settings or plugin_context.get_config(
        umo=event.unified_msg_origin
    ).get("provider_settings", {})

    _apply_prompt_prefix(req, cfg)

    main_provider_supports_image = (
        provider is not None
        and providers._provider_supports_modality(provider, "image")
    )
    img_cap_prov_id: str = cfg.get("default_image_caption_provider_id") or ""
    quote_images_already_captioned = False

    if req.conversation:
        await persona._ensure_prompt_and_skills(req, cfg, plugin_context, event)

        if img_cap_prov_id and req.image_urls and not main_provider_supports_image:
            await agent_media._ensure_img_caption(
                event,
                req,
                cfg,
                plugin_context,
                img_cap_prov_id,
            )
            quote_images_already_captioned = True

    quoted_message_settings = agent_media._get_quoted_message_parser_settings(cfg)
    await agent_media._process_quote_message(
        event,
        req,
        img_cap_prov_id,
        plugin_context,
        quoted_message_settings,
        config,
        main_provider_supports_image=main_provider_supports_image,
        skip_quote_image_caption=quote_images_already_captioned,
    )

    tz = config.timezone
    if tz is None:
        tz = plugin_context.get_config().get("timezone")
    _append_system_reminders(event, req, cfg, tz)
    workspace._apply_workspace_extra_prompt(event, req)


async def _prepare_request_for_agent(
    event: AstrMessageEvent,
    req: ProviderRequest,
    plugin_context: CoreExecutionContext,
    config: config.MainAgentBuildConfig,
    provider: ChatModel,
) -> bool:
    """Normalize a request and apply request-scoped capabilities."""
    # Record whether the user actually supplied prompt text before attachment
    # handling and placeholder defaults fill the prompt: the mention display
    # must replace only real user text, never the defaults generated below.
    prompt_has_text = bool((req.prompt or "").strip())
    if isinstance(req.contexts, str):
        req.contexts = load_sanitized_history(req.contexts)
    if thread_selected_text := event.get_extra("thread_selected_text"):
        if isinstance(thread_selected_text, str) and thread_selected_text.strip():
            req.extra_user_content_parts.append(
                TextPart(
                    text=(
                        "The user is asking in a side thread about this selected "
                        "excerpt from the previous assistant answer:\n"
                        f"<selected_excerpt>{thread_selected_text.strip()}</selected_excerpt>"
                    )
                )
            )
    req.image_urls = normalize_and_dedupe_strings(req.image_urls)
    req.audio_urls = normalize_and_dedupe_strings(req.audio_urls)
    tool_history_policy = config.provider_settings.get("tool_history_policy", {})
    if isinstance(tool_history_policy, dict):
        req.tool_history_mode = str(tool_history_policy.get("mode", "full"))
        req.tool_history_placeholder = str(tool_history_policy.get("placeholder", ""))
        req.compress_old_turns = (
            tool_history_policy.get("compress_old_turns", False) is True
        )
        req.compress_keep_recent_turns = _coerce_tool_history_int(
            tool_history_policy.get("keep_recent_turns"),
            default=3,
            minimum=1,
        )
        req.compress_batch_size = _coerce_tool_history_int(
            tool_history_policy.get("compress_batch_size"),
            default=5,
            minimum=1,
        )

    req.prompt = coalesce_prompt_with_json_cards(event, req.prompt)
    has_reply = any(isinstance(comp, Reply) for comp in event.message_obj.message)
    if not req.prompt and not req.image_urls and not req.audio_urls:
        if has_reply or req.extra_user_content_parts:
            req.prompt = "<attachment>"
        else:
            return False

    if event.get_extra("_default_event_prompt"):
        event.set_extra("_default_event_prompt", False)
        supplement_mention_display(event, req, prompt_has_text=prompt_has_text)

    await _decorate_llm_request(event, req, plugin_context, config, provider=provider)
    await knowledge_base._apply_kb(event, req, plugin_context, config)
    req.session_id = req.session_id or event.unified_msg_origin
    web_search._assemble_request_tool_catalog(event, req, plugin_context, config)
    computer_use._apply_btw_work_loop_prompt(req, event, plugin_context, config)
    if config.llm_safety_mode:
        persona._apply_llm_safety_mode(config, req)
    if config.computer_use_runtime == "local":
        computer_use._apply_local_env_tools(req)
    return True
