from sqlmodel import Field, SQLModel, Text


class InteractiveViewRecord(SQLModel, table=True):
    """A durable snapshot of one plugin-owned interactive message view."""

    __tablename__ = "interactive_views"  # type: ignore

    id: str = Field(primary_key=True, max_length=32)
    owner: str = Field(nullable=False, max_length=255)
    session_id: str = Field(nullable=False, max_length=255)
    platform_id: str = Field(nullable=False, max_length=255)
    history_platform_id: str = Field(nullable=False, max_length=255)
    module: str = Field(nullable=False, max_length=255)
    name: str = Field(nullable=False, max_length=64)
    version: int = Field(nullable=False)
    revision: int = Field(nullable=False, default=1)
    data: str = Field(nullable=False, sa_type=Text)
    text: str = Field(nullable=False, sa_type=Text)
    message_id: str | None = Field(default=None, max_length=255)
    run_id: str = Field(nullable=False, max_length=255)


class InteractiveViewActionRecord(SQLModel, table=True):
    """A reserved or completed view action keyed by its interaction ID."""

    __tablename__ = "interactive_view_actions"  # type: ignore

    view_id: str = Field(primary_key=True, max_length=32)
    id: str = Field(primary_key=True, max_length=100)
    request: str = Field(nullable=False, sa_type=Text)
    started: float = Field(nullable=False)
    status: str = Field(nullable=False, max_length=32)
    result: str | None = Field(default=None, sa_type=Text)
