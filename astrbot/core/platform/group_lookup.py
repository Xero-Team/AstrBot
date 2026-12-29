"""Shared assembly for platform ``get_group`` lookups.

Adapters keep their protocol-specific requests and response parsing. This
module owns the steps every adapter repeats: resolving the requested group ID,
copying inbound group data through ``Group.from_inbound``, reading
``extra.guild_id`` from dict- or attribute-shaped raw payloads, and returning
the basic group when a lookup fails.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING

from astrbot import logger
from astrbot.core.platform.astrbot_message import Group
from astrbot.core.utils.error_redaction import safe_error

if TYPE_CHECKING:
    from astrbot.core.platform.astr_message_event import AstrMessageEvent

GroupFetcher = Callable[[Group, str], Awaitable[Group | None]]


def resolve_group_id(group_id: object, current_group_id: str | None) -> str | None:
    """Resolve the requested group identifier or fall back to the event group.

    Args:
        group_id: Explicit identifier supplied by the caller, if any.
        current_group_id: Identifier of the event's own group, if any.

    Returns:
        The resolved identifier as a string, or ``None`` when neither source
        provides one.
    """
    resolved = group_id or current_group_id
    if not resolved:
        return None
    return str(resolved)


def raw_message_extra_guild_id(raw_message: object) -> str | None:
    """Read ``extra.guild_id`` from a dict- or attribute-shaped raw message.

    Args:
        raw_message: Platform payload attached to the inbound message.

    Returns:
        The guild identifier as a string, or ``None`` when the payload has no
        ``extra.guild_id`` value.
    """
    if isinstance(raw_message, Mapping):
        extra = raw_message.get("extra") or {}
        value = extra.get("guild_id") if isinstance(extra, Mapping) else None
    else:
        extra = getattr(raw_message, "extra", None)
        value = getattr(extra, "guild_id", None)
    return str(value) if value else None


async def assemble_group(
    event: AstrMessageEvent,
    group_id: object,
    *,
    fetch: GroupFetcher,
    failure_label: str,
) -> Group | None:
    """Assemble the normalized group for an event from one adapter lookup.

    Args:
        event: Inbound platform event carrying the message group.
        group_id: Explicit group identifier, or ``None`` to use the event's own
            group identifier.
        fetch: Adapter callback that receives the normalized group copy and the
            resolved identifier, enriches the group, and returns it.
        failure_label: Lookup description used for the debug log when ``fetch``
            raises, formatted as ``"<failure_label> failed for <id>: <error>"``.

    Returns:
        The enriched group, or ``None`` when neither ``group_id`` nor the event
        provides a group identifier.
    """
    resolved_group_id = resolve_group_id(group_id, event.get_group_id())
    if resolved_group_id is None:
        return None
    group = Group.from_inbound(
        getattr(event.message_obj, "group", None), resolved_group_id
    )
    try:
        fetched_group = await fetch(group, resolved_group_id)
    except Exception as exc:
        logger.debug(
            "%s failed for %s: %s",
            failure_label,
            resolved_group_id,
            safe_error("", exc),
            exc_info=True,
        )
        return group
    return fetched_group if fetched_group is not None else group
