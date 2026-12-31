from astrbot.core.config import AstrBotConfig
from astrbot.core.platform.astr_message_event import AstrMessageEvent

from . import HandlerFilter


class CallbackFilter(HandlerFilter):
    """Match a platform-native interaction callback event.

    Adapters declare callback identity through ``AstrMessageEvent.is_callback_event``
    and ``get_callback_data``. When ``value`` is given, the callback payload must
    equal it exactly; otherwise any callback payload matches.
    """

    def __init__(self, value: str | None = None) -> None:
        self.value = value

    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        del cfg
        if not event.is_callback_event():
            return False
        if self.value is None:
            return True
        return event.get_callback_data() == self.value


__all__ = ["CallbackFilter"]
