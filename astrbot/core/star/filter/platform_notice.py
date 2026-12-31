from astrbot.core.config import AstrBotConfig
from astrbot.core.platform.astr_message_event import AstrMessageEvent

from . import HandlerFilter


class PlatformNoticeFilter(HandlerFilter):
    """Match a non-message platform notification event.

    Notification events carry a synthetic message string and never start a
    command or LLM turn. Handlers must opt in with this filter; ordinary
    message handlers are not activated for them.
    """

    def __init__(self, event_type: str | None = None) -> None:
        self.event_type = event_type

    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        if not event.get_extra("platform_notice_event"):
            return False
        if self.event_type is None:
            return True
        return event.get_extra("lark_event_type") == self.event_type


__all__ = ["PlatformNoticeFilter"]
