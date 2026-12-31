import json
import typing as T
from datetime import datetime

from sqlalchemy import Text, case, cast, literal, not_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer
from sqlmodel import col, delete, desc, func, or_, select, update

from astrbot.core.db.po import (
    ConversationCompressionSnapshot,
    ConversationV2,
    PlatformSession,
    Preference,
    Prompt,
)
from astrbot.core.db.stores.mixin import DatabaseStoreMixin, store_session


def _escape_like(value: str) -> str:
    """Escape a literal inside a LIKE pattern with a backslash escape character."""
    return value.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")


def _ilike_pattern(value: str) -> str:
    return f"%{_escape_like(value)}%"


def _webchat_session_title_match(keyword: str):
    """Build a correlated EXISTS condition matching WebChat session titles.

    WebChat conversation rows keep the session id at the end of their UMO as
    ``!<session_id>``, so the suffix matches literally even when the session
    id contains LIKE wildcard characters.
    """
    suffix = literal("!").concat(col(PlatformSession.session_id))
    return (
        select(1)
        .where(col(PlatformSession.platform_id) == "webchat")
        .where(
            col(PlatformSession.display_name).ilike(
                _ilike_pattern(keyword), escape="\\"
            )
        )
        .where(func.substr(col(ConversationV2.user_id), -func.length(suffix)) == suffix)
        .where(col(ConversationV2.platform_id) == "webchat")
        .exists()
    )


class ConversationStoreMixin(DatabaseStoreMixin):
    async def get_conversations(
        self,
        user_id: str | None = None,
        platform_id: str | None = None,
    ) -> list[ConversationV2]:
        async with store_session(self) as session:
            session: AsyncSession
            query = select(ConversationV2)

            if user_id:
                query = query.where(ConversationV2.user_id == user_id)
            if platform_id:
                query = query.where(ConversationV2.platform_id == platform_id)
            # order by
            query = query.order_by(desc(ConversationV2.created_at))
            result = await session.execute(query)

            return list(result.scalars().all())

    async def get_conversation_by_id(
        self,
        cid: str,
        *,
        include_history: bool = True,
    ) -> ConversationV2 | None:
        async with store_session(self) as session:
            session: AsyncSession
            query = select(ConversationV2).where(ConversationV2.conversation_id == cid)
            if not include_history:
                query = query.options(
                    defer(ConversationV2.content)  # type: ignore[arg-type]
                )
            result = await session.execute(query)
            return result.scalar_one_or_none()

    async def get_all_conversations(
        self,
        page: int = 1,
        page_size: int = 20,
    ) -> list[ConversationV2]:
        async with store_session(self) as session:
            session: AsyncSession
            offset = (page - 1) * page_size
            result = await session.execute(
                select(ConversationV2)
                .order_by(desc(ConversationV2.created_at))
                .offset(offset)
                .limit(page_size),
            )
            return list(result.scalars().all())

    async def get_filtered_conversations(
        self,
        page: int = 1,
        page_size: int = 20,
        platform_ids: list[str] | None = None,
        search_query: str = "",
        include_history: bool = True,
        **kwargs: T.Any,
    ) -> tuple[list[ConversationV2], int]:
        async with store_session(self) as session:
            session: AsyncSession
            base_query = select(ConversationV2)
            conditions = []
            # SQLAlchemy 2.1 rejects operators outside a type's operator classes;
            # ``content`` is JSON-backed, so cast it to text for LIKE matching.
            content_text = cast(col(ConversationV2.content), Text)

            if platform_ids:
                conditions.append(col(ConversationV2.platform_id).in_(platform_ids))
            if search_query:
                search_pattern = _ilike_pattern(search_query)
                conditions.append(
                    or_(
                        col(ConversationV2.title).ilike(search_pattern, escape="\\"),
                        content_text.ilike(search_pattern, escape="\\"),
                        col(ConversationV2.user_id).ilike(search_pattern, escape="\\"),
                        col(ConversationV2.conversation_id).ilike(
                            search_pattern,
                            escape="\\",
                        ),
                        _webchat_session_title_match(search_query),
                    ),
                )
            keyword_query = str(kwargs.get("keyword_query") or "").strip()
            if keyword_query:
                keyword_pattern = _ilike_pattern(keyword_query)
                json_keyword_pattern = _ilike_pattern(
                    json.dumps(keyword_query, ensure_ascii=True)[1:-1],
                )
                conditions.append(
                    or_(
                        col(ConversationV2.title).ilike(keyword_pattern, escape="\\"),
                        content_text.ilike(
                            keyword_pattern,
                            escape="\\",
                        ),
                        content_text.ilike(
                            json_keyword_pattern,
                            escape="\\",
                        ),
                        _webchat_session_title_match(keyword_query),
                    ),
                )
            message_types = kwargs.get("message_types") or []
            if message_types:
                conditions.append(
                    or_(
                        *(
                            col(ConversationV2.user_id).ilike(f"%:{msg_type}:%")
                            for msg_type in message_types
                        ),
                    ),
                )
            platforms = kwargs.get("platforms") or []
            if platforms:
                conditions.append(col(ConversationV2.platform_id).in_(platforms))
            for exclude_id in kwargs.get("exclude_ids") or []:
                escaped = _escape_like(exclude_id)
                conditions.append(
                    not_(
                        or_(
                            col(ConversationV2.user_id) == exclude_id,
                            col(ConversationV2.user_id).like(
                                f"{escaped}:%",
                                escape="\\",
                            ),
                        ),
                    ),
                )
            exclude_platforms = kwargs.get("exclude_platforms") or []
            if exclude_platforms:
                conditions.append(
                    not_(col(ConversationV2.platform_id).in_(exclude_platforms)),
                )
            umo_query = str(kwargs.get("umo_query") or "").strip()
            if umo_query:
                conditions.append(
                    col(ConversationV2.user_id).ilike(
                        _ilike_pattern(umo_query),
                        escape="\\",
                    ),
                )

            if conditions:
                base_query = base_query.where(*conditions)

            group_by_session = bool(kwargs.get("group_by_session", False))
            session_key = col(ConversationV2.user_id)
            if group_by_session and kwargs.get("group_webchat"):
                session_key = case(
                    (col(ConversationV2.platform_id) == "webchat", "webchat"),
                    else_=literal("umo:").concat(session_key),
                )
            count_target = (
                func.distinct(session_key)
                if group_by_session
                else col(ConversationV2.id)
            )
            count_query = select(func.count(count_target))
            if conditions:
                count_query = count_query.where(*conditions)
            total = (await session.execute(count_query)).scalar_one()

            offset = (page - 1) * page_size
            sort_by = kwargs.get("sort_by", "created_at")
            sort_order = kwargs.get("sort_order", "desc")
            sort_column = (
                col(ConversationV2.updated_at)
                if sort_by == "updated_at"
                else col(ConversationV2.created_at)
            )
            order = sort_column.asc if sort_order == "asc" else sort_column.desc
            tie_breaker = (
                col(ConversationV2.id).asc
                if sort_order == "asc"
                else col(ConversationV2.id).desc
            )
            if group_by_session:
                session_sort = func.max(sort_column).label("session_sort")
                session_tie_breaker = func.max(
                    ConversationV2.id,
                ).label("session_tie_breaker")
                session_query = select(
                    session_key,
                    session_sort,
                    session_tie_breaker,
                )
                if conditions:
                    session_query = session_query.where(*conditions)
                session_order = (
                    session_sort.asc if sort_order == "asc" else session_sort.desc
                )
                session_tie_order = (
                    session_tie_breaker.asc
                    if sort_order == "asc"
                    else session_tie_breaker.desc
                )
                session_rows = await session.execute(
                    session_query.group_by(session_key)
                    .order_by(session_order())
                    .order_by(session_tie_order())
                    .offset(offset)
                    .limit(page_size),
                )
                session_keys = [row[0] for row in session_rows.all()]
                if not session_keys:
                    return [], total
                session_rank = case(
                    {key: index for index, key in enumerate(session_keys)},
                    value=session_key,
                    else_=len(session_keys),
                )
                result_query = (
                    base_query.where(session_key.in_(session_keys))
                    .order_by(session_rank)
                    .order_by(order())
                    .order_by(tie_breaker())
                )
            else:
                result_query = (
                    base_query.order_by(order())
                    .order_by(tie_breaker())
                    .offset(offset)
                    .limit(page_size)
                )
            if not include_history:
                result_query = result_query.options(
                    defer(ConversationV2.content)  # type: ignore[arg-type]
                )
            conversations = list((await session.execute(result_query)).scalars().all())
            return conversations, total

    async def get_conversation_platform_ids(self) -> list[str]:
        """Return distinct platform IDs referenced by conversation history.

        Returns:
            Sorted platform IDs that have at least one conversation.
        """
        async with store_session(self) as session:
            session: AsyncSession
            result = await session.execute(
                select(ConversationV2.platform_id)
                .distinct()
                .order_by(ConversationV2.platform_id),
            )
            return [platform_id for platform_id in result.scalars() if platform_id]

    async def create_conversation(
        self,
        user_id: str,
        platform_id: str,
        content: list[dict] | None = None,
        title: str | None = None,
        prompt_id: str | None = None,
        cid: str | None = None,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
    ) -> ConversationV2:
        kwargs = {}
        if cid:
            kwargs["conversation_id"] = cid
        if created_at:
            kwargs["created_at"] = created_at
        if updated_at:
            kwargs["updated_at"] = updated_at
        async with store_session(self) as session:
            session: AsyncSession
            async with session.begin():
                new_conversation = ConversationV2(
                    user_id=user_id,
                    content=content or [],
                    platform_id=platform_id,
                    title=title,
                    prompt_id=prompt_id,
                    **kwargs,
                )
                session.add(new_conversation)
                return new_conversation

    async def update_conversation(
        self,
        cid: str,
        title: str | None = None,
        prompt_id: str | None = None,
        content: list[dict] | None = None,
        token_usage: int | None = None,
    ) -> ConversationV2 | None:
        async with store_session(self) as session:
            session: AsyncSession
            async with session.begin():
                query = update(ConversationV2).where(
                    col(ConversationV2.conversation_id) == cid,
                )
                values = {}
                if title is not None:
                    values["title"] = title
                if prompt_id is not None:
                    values["prompt_id"] = prompt_id
                if content is not None:
                    values["content"] = content
                if token_usage is not None:
                    values["token_usage"] = token_usage
                if not values:
                    return None
                query = query.values(**values)
                await session.execute(query)
        return await self.get_conversation_by_id(cid)

    async def has_records(
        self,
        *,
        user_id: str,
        cid: str | None = None,
    ) -> bool:
        """Check whether a deletion target still exists without loading history.

        Args:
            user_id: Exact owner of the target records.
            cid: Optional single conversation ID within this origin.

        Returns:
            Whether at least one matching row remains.
        """
        query = (
            select(ConversationV2.id)
            .where(col(ConversationV2.user_id) == user_id)
            .limit(1)
        )
        if cid is not None:
            query = query.where(col(ConversationV2.conversation_id) == cid)
        async with store_session(self) as session:
            return await session.scalar(query) is not None

    async def delete_conversation(self, cid: str) -> None:
        async with store_session(self) as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(ConversationCompressionSnapshot).where(
                        col(ConversationCompressionSnapshot.conversation_id) == cid,
                    ),
                )
                await session.execute(
                    delete(ConversationV2).where(
                        col(ConversationV2.conversation_id) == cid,
                    ),
                )

    async def delete_conversations_by_user_id(self, user_id: str) -> None:
        async with store_session(self) as session:
            session: AsyncSession
            async with session.begin():
                await session.execute(
                    delete(ConversationCompressionSnapshot).where(
                        col(ConversationCompressionSnapshot.user_id) == user_id,
                    ),
                )
                await session.execute(
                    delete(ConversationV2).where(
                        col(ConversationV2.user_id) == user_id
                    ),
                )

    async def save_conversation_compression_snapshot(
        self,
        *,
        conversation_id: str,
        user_id: str,
        history: list[dict],
        source: str = "manual",
        retain: int = 5,
    ) -> ConversationCompressionSnapshot:
        """Save a pre-compression snapshot and bound retained history.

        Args:
            conversation_id: Conversation whose history is being snapshotted.
            user_id: Owner of the conversation.
            history: Persisted message list before compression.
            source: Trigger that produced the snapshot.
            retain: Maximum snapshots kept per conversation.

        Returns:
            The newly saved snapshot.

        Raises:
            ValueError: If the conversation does not belong to ``user_id``.
        """
        async with store_session(self) as session:
            session: AsyncSession
            async with session.begin():
                owner = await session.scalar(
                    select(col(ConversationV2.user_id)).where(
                        col(ConversationV2.conversation_id) == conversation_id,
                    ),
                )
                if owner != user_id:
                    raise ValueError("Conversation not found or inaccessible")
                snapshot = ConversationCompressionSnapshot(
                    conversation_id=conversation_id,
                    user_id=user_id,
                    history=history,
                    source=source,
                )
                session.add(snapshot)
                await session.flush()
                keep = max(1, retain)
                stale_ids = (
                    select(ConversationCompressionSnapshot.id)
                    .where(
                        col(ConversationCompressionSnapshot.conversation_id)
                        == conversation_id,
                    )
                    .order_by(desc(col(ConversationCompressionSnapshot.id)))
                    .offset(keep)
                )
                await session.execute(
                    delete(ConversationCompressionSnapshot).where(
                        col(ConversationCompressionSnapshot.id).in_(stale_ids),
                    ),
                )
        return snapshot

    async def get_conversation_compression_snapshots(
        self,
        *,
        conversation_id: str,
        user_id: str,
        offset: int = 0,
        limit: int | None = None,
    ) -> list[ConversationCompressionSnapshot]:
        """Return newest-first pre-compression snapshots for one conversation."""
        async with store_session(self) as session:
            session: AsyncSession
            query = (
                select(ConversationCompressionSnapshot)
                .where(
                    col(ConversationCompressionSnapshot.conversation_id)
                    == conversation_id,
                    col(ConversationCompressionSnapshot.user_id) == user_id,
                )
                .order_by(desc(col(ConversationCompressionSnapshot.id)))
                .offset(max(0, offset))
            )
            if limit is not None:
                query = query.limit(max(0, limit))
            result = await session.execute(query)
            return list(result.scalars().all())

    async def get_session_conversations(
        self,
        page=1,
        page_size=20,
        search_query=None,
        platform=None,
    ) -> tuple[list[dict], int]:
        """Get paginated session conversations with joined conversation and prompt details."""
        async with store_session(self) as session:
            session: AsyncSession
            offset = (page - 1) * page_size
            conversation_id: T.Any = col(Preference.value)["val"].as_string()

            base_query = (
                # SQLAlchemy's select overloads cannot infer labels built from
                # JSON index expressions.
                select(  # type: ignore[reportCallIssue]
                    col(Preference.scope_id).label("session_id"),
                    conversation_id.label("conversation_id"),
                    col(ConversationV2.prompt_id).label("prompt_id"),
                    col(ConversationV2.title).label("title"),
                    col(Prompt.prompt_id).label("prompt_name"),
                )
                .select_from(Preference)
                .outerjoin(
                    ConversationV2,
                    conversation_id == ConversationV2.conversation_id,
                )
                .outerjoin(
                    Prompt,
                    col(ConversationV2.prompt_id) == Prompt.prompt_id,
                )
                .where(Preference.scope == "umo", Preference.key == "sel_conv_id")
            )

            # 搜索筛选
            if search_query:
                search_pattern = f"%{search_query}%"
                base_query = base_query.where(
                    or_(
                        col(Preference.scope_id).ilike(search_pattern),
                        col(ConversationV2.title).ilike(search_pattern),
                        col(Prompt.prompt_id).ilike(search_pattern),
                    ),
                )

            # 平台筛选
            if platform:
                platform_pattern = f"{platform}:%"
                base_query = base_query.where(
                    col(Preference.scope_id).like(platform_pattern),
                )

            # 排序
            base_query = base_query.order_by(Preference.scope_id)

            # 分页结果
            result_query = base_query.offset(offset).limit(page_size)
            result = await session.execute(result_query)
            rows = result.fetchall()

            # 查询总数（应用相同的筛选条件）
            count_base_query = (
                select(func.count(col(Preference.scope_id)))
                .select_from(Preference)
                .outerjoin(
                    ConversationV2,
                    conversation_id == ConversationV2.conversation_id,
                )
                .outerjoin(
                    Prompt,
                    col(ConversationV2.prompt_id) == Prompt.prompt_id,
                )
                .where(Preference.scope == "umo", Preference.key == "sel_conv_id")
            )

            # 应用相同的搜索和平台筛选条件到计数查询
            if search_query:
                search_pattern = f"%{search_query}%"
                count_base_query = count_base_query.where(
                    or_(
                        col(Preference.scope_id).ilike(search_pattern),
                        col(ConversationV2.title).ilike(search_pattern),
                        col(Prompt.prompt_id).ilike(search_pattern),
                    ),
                )

            if platform:
                platform_pattern = f"{platform}:%"
                count_base_query = count_base_query.where(
                    col(Preference.scope_id).like(platform_pattern),
                )

            total_result = await session.execute(count_base_query)
            total = total_result.scalar() or 0

            sessions_data = [
                {
                    "session_id": row.session_id,
                    "conversation_id": row.conversation_id,
                    "prompt_id": row.prompt_id,
                    "title": row.title,
                    "prompt_name": row.prompt_name,
                }
                for row in rows
            ]
            return sessions_data, total
