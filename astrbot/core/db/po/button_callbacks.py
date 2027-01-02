from sqlmodel import Field, SQLModel, Text


class ButtonCallbackRecord(SQLModel, table=True):
    """One portable button callback token and its opaque payload."""

    __tablename__ = "button_callbacks"  # type: ignore

    token: str = Field(primary_key=True, max_length=32)
    payload: str = Field(nullable=False, sa_type=Text)
