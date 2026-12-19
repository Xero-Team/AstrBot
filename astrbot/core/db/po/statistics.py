from datetime import UTC, datetime

from sqlalchemy import DateTime
from sqlmodel import Field, SQLModel, UniqueConstraint


class PlatformStat(SQLModel, table=True):
    """This class represents the statistics of bot usage across different platforms.

    Note: In astrbot v4, we moved `platform` table to here.
    """

    __tablename__ = "platform_stats"  # type: ignore

    id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    timestamp: datetime = Field(nullable=False, sa_type=DateTime)
    platform_id: str = Field(nullable=False)
    platform_type: str = Field(nullable=False)  # such as "aiocqhttp", "slack", etc.
    count: int = Field(default=0, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "timestamp",
            "platform_id",
            "platform_type",
            name="uix_platform_stats",
        ),
    )


class ProviderStat(SQLModel, table=True):
    """Deprecated per-turn statistics retained for historical totals and backups.

    ``start_time`` / ``end_time`` / ``time_to_first_token`` are epoch seconds
    used for latency arithmetic, not calendar timestamps.
    """

    __tablename__ = "provider_stats"  # type: ignore

    id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    agent_type: str = Field(default="internal", nullable=False, index=True)
    status: str = Field(default="completed", nullable=False, index=True)
    umo: str = Field(nullable=False, index=True)
    conversation_id: str | None = Field(default=None, index=True)
    provider_id: str = Field(nullable=False, index=True)
    provider_model: str | None = Field(default=None, index=True)
    token_input_other: int = Field(default=0, nullable=False)
    token_input_cached: int = Field(default=0, nullable=False)
    token_output: int = Field(default=0, nullable=False)
    start_time: float = Field(default=0.0, nullable=False)
    end_time: float = Field(default=0.0, nullable=False)
    time_to_first_token: float = Field(default=0.0, nullable=False)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_type=DateTime,
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_type=DateTime,
        sa_column_kwargs={"onupdate": lambda: datetime.now(UTC)},
    )


class ChatRequestStat(SQLModel, table=True):
    """Usage reported for one upstream chat request attempt."""

    __tablename__ = "chat_request_stats"  # type: ignore

    id: int | None = Field(
        default=None,
        primary_key=True,
        sa_column_kwargs={"autoincrement": True},
    )
    created_at: datetime = Field(sa_type=DateTime, index=True)
    provider_id: str = Field(nullable=False)
    provider_model: str = Field(nullable=False)
    umo: str | None = Field(default=None, index=True)
    conversation_id: str | None = Field(default=None, index=True)
    plugin_id: str | None = Field(default=None)
    status: str = Field(nullable=False)
    token_input_other: int | None = Field(default=None)
    token_input_cached: int | None = Field(default=None)
    token_output: int | None = Field(default=None)
    duration: float = Field(nullable=False)
    time_to_first_token: float | None = Field(default=None)
