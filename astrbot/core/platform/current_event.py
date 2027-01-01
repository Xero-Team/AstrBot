"""Ambient current-event context shared by event-scoped lookups."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Protocol


class CurrentEvent(Protocol):
    """Event surface used by modules that cannot import AstrMessageEvent."""

    _execution_active: bool
    _media: Any
    trace: Any

    @property
    def unified_msg_origin(self) -> str: ...

    def track_temporary_local_file(
        self, path: str, *, own_media: bool = True
    ) -> None: ...

    def _outline_chain(self, chain: list[Any] | None) -> str: ...


current_message_event: ContextVar[CurrentEvent | None] = ContextVar(
    "current_message_event", default=None
)
