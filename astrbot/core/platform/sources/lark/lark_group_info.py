import asyncio
from collections import OrderedDict
from time import monotonic

import lark_oapi as lark
from lark_oapi.api.im.v1 import GetChatRequest, GetChatResponseBody

from astrbot import logger
from astrbot.core.platform import Group
from astrbot.core.utils.error_redaction import safe_error

GROUP_INFO_CACHE_TTL = 3600
GROUP_INFO_FAILURE_TTL = 300
GROUP_INFO_CACHE_MAX_SIZE = 1024
GROUP_INFO_REQUEST_TIMEOUT = 3

_GROUP_INFO_VERSION_ATTR = "_astrbot_group_info_version"


def _group_info_version(bot: lark.Client) -> int:
    return int(getattr(bot, _GROUP_INFO_VERSION_ATTR, 0) or 0)


async def get_lark_chat_data(
    bot: lark.Client, chat_id: str
) -> GetChatResponseBody | None:
    """Load cached Lark chat details without requesting its member list.

    Cache entries belong to the API client. Successful names live for one hour;
    failed or nameless lookups live for five minutes. Concurrent cache misses
    share a client lock, while hits do not wait for unrelated requests.

    An invalidation bumps a per-client version. A request that was already in
    flight when the version changed is returned only to its caller and is not
    written back, so stale chat details cannot repopulate the cache.

    Args:
        bot: Authenticated Lark API client used to query the chat.
        chat_id: Chat whose details should be loaded.

    Returns:
        The cached or fetched chat response body, or None if unavailable.
    """
    if not chat_id or bot.im is None:
        return None

    cache = getattr(bot, "_astrbot_group_info_cache", None)
    if cache is None:
        cache = OrderedDict()
        setattr(bot, "_astrbot_group_info_cache", cache)
    lock = getattr(bot, "_astrbot_group_info_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        setattr(bot, "_astrbot_group_info_lock", lock)

    cached = cache.get(chat_id)
    if cached is None or cached[0] <= monotonic():
        async with lock:
            cached = cache.get(chat_id)
            if cached is None or cached[0] <= monotonic():
                version = _group_info_version(bot)
                chat_data = None
                try:
                    request = (
                        GetChatRequest.builder()
                        .chat_id(chat_id)
                        .user_id_type("open_id")
                        .build()
                    )
                    response = await asyncio.wait_for(
                        bot.im.v1.chat.aget(request),
                        timeout=GROUP_INFO_REQUEST_TIMEOUT,
                    )
                    if response.success() and response.data is not None:
                        chat_data = response.data
                    else:
                        logger.warning(
                            "[Lark] Failed to get chat details for %s (%s): %s",
                            chat_id,
                            response.code,
                            response.msg,
                        )
                except Exception as exc:
                    logger.warning(
                        "[Lark] Failed to get chat details for %s: %s",
                        chat_id,
                        safe_error("", exc),
                    )
                if _group_info_version(bot) != version:
                    logger.debug(
                        "[Lark] Discarding stale chat details for %s after cache invalidation",
                        chat_id,
                    )
                    return chat_data
                ttl = (
                    GROUP_INFO_CACHE_TTL
                    if chat_data and chat_data.name
                    else GROUP_INFO_FAILURE_TTL
                )
                cached = (monotonic() + ttl, chat_data)
                cache[chat_id] = cached
                if len(cache) > GROUP_INFO_CACHE_MAX_SIZE:
                    cache.popitem(last=False)

    cache.move_to_end(chat_id)
    return cached[1]


async def get_lark_group(bot: lark.Client, group: Group) -> Group | None:
    """Load cached Lark group details without requesting its member list.

    Args:
        bot: Authenticated Lark API client used to query the group.
        group: Incoming group to enrich, preserving unavailable fields.

    Returns:
        The enriched incoming group, or None if group details are unavailable.
    """
    chat_data = await get_lark_chat_data(bot, group.group_id)
    if chat_data is None:
        return None
    group.group_name = chat_data.name or group.group_name
    group.group_avatar = chat_data.avatar or group.group_avatar
    group.group_owner = chat_data.owner_id or group.group_owner
    group.group_admins = list(chat_data.user_manager_id_list or [])
    if chat_data.user_count is not None:
        try:
            group.member_count = int(chat_data.user_count)
        except TypeError, ValueError:
            logger.warning(
                "[Lark] Chat %s returned an invalid user count: %r",
                group.group_id,
                chat_data.user_count,
            )
    return group


def invalidate_lark_group_cache(bot: lark.Client, chat_id: str) -> None:
    """Drop a cached Lark chat entry after a chat or membership event.

    Args:
        bot: Authenticated Lark API client that owns the cache.
        chat_id: Chat whose cached details are stale.
    """
    cache = getattr(bot, "_astrbot_group_info_cache", None)
    if cache is not None:
        cache.pop(chat_id, None)
    setattr(bot, _GROUP_INFO_VERSION_ATTR, _group_info_version(bot) + 1)
