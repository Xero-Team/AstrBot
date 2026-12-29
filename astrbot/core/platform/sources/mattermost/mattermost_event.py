import asyncio
import re
from collections.abc import AsyncGenerator

from astrbot import logger
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform import Group, MessageMember
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import group_member_lookup_over_cap
from astrbot.core.platform.group_lookup import assemble_group
from astrbot.core.platform.send_result import PlatformSendResult
from astrbot.core.utils.error_redaction import safe_error

from .client import MattermostClient


class MattermostMessageEvent(AstrMessageEvent):
    _FALLBACK_SENTENCE_DELIMITERS = re.compile(r"[。？！~…]+")

    def __init__(
        self,
        message_str,
        message_obj,
        platform_meta,
        session_id,
        client: MattermostClient,
    ) -> None:
        super().__init__(message_str, message_obj, platform_meta, session_id)
        self._client = client

    async def send(self, message: MessageChain) -> PlatformSendResult | None:
        await self._client.send_message_chain(self.get_session_id(), message)
        return await super().send(message)

    async def send_streaming(
        self,
        generator: AsyncGenerator,
        use_fallback: bool = False,
    ):
        return await self.send_non_streaming_response(
            generator,
            use_fallback=use_fallback,
            sentence_delimiter_pattern=self._FALLBACK_SENTENCE_DELIMITERS,
            sleep=asyncio.sleep,
            record_empty=True,
        )

    async def get_group(self, group_id=None, **kwargs):
        """Gets Mattermost channel information and all visible members.

        Args:
            group_id: Optional Mattermost channel identifier.
            **kwargs: Reserved compatibility arguments.

        Returns:
            Enriched channel information, or a basic group if lookup fails.
        """
        return await assemble_group(
            self,
            group_id,
            fetch=self._fetch_group,
            failure_label="Mattermost channel lookup",
        )

    async def _fetch_group(self, group: Group, channel_id: str) -> Group:
        channel = await self._client.get_channel(channel_id)
        group.group_name = (
            channel.get("display_name") or channel.get("name") or group.group_name
        )

        try:
            stats = await self._client.get_channel_stats(channel_id)
            group.member_count = stats.get("member_count")
        except Exception as exc:
            logger.debug(
                "Mattermost channel stats lookup failed for %s: %s",
                channel_id,
                safe_error("", exc),
            )

        memberships = await self._collect_memberships(group, channel_id)
        if memberships is None:
            group.members = None
            return group
        await self._apply_members(group, channel_id, memberships)
        return group

    async def _collect_memberships(
        self,
        group: Group,
        channel_id: str,
    ) -> list[dict] | None:
        memberships: list[dict] = []
        page = 0
        per_page = 200
        try:
            while True:
                if group_member_lookup_over_cap(
                    pages=page + 1,
                    members=len(memberships),
                ):
                    return None
                membership_page = await self._client.get_channel_members(
                    channel_id,
                    page=page,
                    per_page=per_page,
                )
                page_items = list(membership_page)
                if group_member_lookup_over_cap(
                    pages=page + 1,
                    members=len(memberships) + len(page_items),
                ):
                    return None
                memberships.extend(page_items)
                if len(membership_page) < per_page:
                    return memberships
                if group.member_count and len(memberships) >= group.member_count:
                    return memberships
                page += 1
        except Exception as exc:
            logger.debug(
                "Mattermost channel member lookup failed for %s: %s",
                channel_id,
                safe_error("", exc),
            )
            return None

    async def _fetch_users_by_id(
        self,
        channel_id: str,
        user_ids: list[str],
    ) -> dict[str, dict]:
        users_by_id: dict[str, dict] = {}
        for offset in range(0, len(user_ids), 100):
            user_id_batch = user_ids[offset : offset + 100]
            try:
                users = await self._client.get_users_by_ids(user_id_batch)
            except Exception as exc:
                logger.debug(
                    "Mattermost user batch lookup failed for %s: %s",
                    channel_id,
                    safe_error("", exc),
                )
                continue
            for user in users:
                user_id = str(user.get("id") or "")
                if user_id:
                    users_by_id[user_id] = user
        return users_by_id

    async def _apply_members(
        self,
        group: Group,
        channel_id: str,
        memberships: list[dict],
    ) -> None:
        unique_memberships: dict[str, dict] = {}
        for membership in memberships:
            user_id = str(membership.get("user_id") or "")
            if user_id:
                unique_memberships[user_id] = membership

        users_by_id = await self._fetch_users_by_id(
            channel_id,
            list(unique_memberships),
        )
        members: list[MessageMember] = []
        admins: list[str] = []
        for user_id, membership in unique_memberships.items():
            user = users_by_id.get(user_id, {})
            members.append(
                MessageMember(
                    user_id=user_id,
                    nickname=(user.get("nickname") or user.get("username") or user_id),
                ),
            )
            if (
                "channel_admin" in str(membership.get("roles") or "").split()
                or membership.get("scheme_admin") is True
            ):
                admins.append(user_id)

        group.members = members
        group.group_admins = admins
        group.member_count = group.member_count or len(members)
