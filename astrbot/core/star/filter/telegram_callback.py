from astrbot.core.config import AstrBotConfig
from astrbot.core.platform.astr_message_event import AstrMessageEvent

from .callback import CallbackFilter


class TelegramCallbackFilter(CallbackFilter):
    """Match a normalized Telegram callback event value."""

    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        if event.get_platform_name() != "telegram":
            return False
        return super().filter(event, cfg)


__all__ = ["TelegramCallbackFilter"]
