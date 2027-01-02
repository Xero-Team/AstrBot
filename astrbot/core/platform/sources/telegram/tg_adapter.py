import asyncio
import math
import re
import secrets
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Coroutine, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any, ClassVar, cast, override

import httpx
from apscheduler.events import EVENT_JOB_ERROR
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
    Update,
)
from telegram.constants import ChatType
from telegram.error import (
    BadRequest,
    Conflict,
    Forbidden,
    InvalidToken,
    NetworkError,
    RetryAfter,
)
from telegram.ext import ApplicationBuilder, CallbackQueryHandler, ContextTypes, filters
from telegram.ext import MessageHandler as TelegramMessageHandler
from telegram.request import HTTPXRequest

import astrbot.core.message.components as Comp
from astrbot import logger
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform import (
    AstrBotMessage,
    Group,
    MessageMember,
    MessageType,
    Platform,
    PlatformMetadata,
)
from astrbot.core.platform.astr_message_event import MessageSession
from astrbot.core.platform.button_interaction import (
    BUTTON_ACTION_EXPIRED_MESSAGE,
    BUTTON_CALLBACK_PREFIX,
    ButtonActionExpiredError,
    decode_button_callback_async,
)
from astrbot.core.platform.contracts.onebot import OneBotActionValidationError
from astrbot.core.platform.contracts.telegram import (
    TELEGRAM_CALLBACK_DATA_LIMIT,
    TELEGRAM_CALLBACK_PREFIX,
    TELEGRAM_CAPABILITIES,
    TELEGRAM_CAPABILITY_NAME,
    TelegramButton,
    TelegramCallbackEvent,
    TelegramDeliveryReceipt,
)
from astrbot.core.platform.register import register_platform_adapter
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.star_handler import EventType
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.utils.proxy_route import (
    destination_host_from_url,
    resolve_proxy_route,
)
from astrbot.utils.http_ssl_common import build_ssl_context_with_certifi

from .rate_limit import TelegramDeliveryLimiter
from .tg_event import (
    TelegramPlatformEvent,
    format_telegram_target,
    normalize_telegram_thread_id,
    resolve_telegram_api_target,
)

TELEGRAM_ALLOWED_UPDATES = (
    "message",
    "channel_post",
    "business_message",
    "callback_query",
)
TELEGRAM_MESSAGE_UPDATES = TELEGRAM_ALLOWED_UPDATES[:3]


@dataclass(frozen=True, slots=True)
class _TelegramCallbackBinding:
    value: str
    target: str
    chat_id: str
    message_thread_id: str | None
    business_connection_id: str | None
    bot_id: str
    message_id: int | None
    allowed_user_ids: frozenset[str]
    allowed_roles: frozenset[str]
    expires_at: float


def _telegram_message(update: Update) -> Message | None:
    """Select only updates with a supported AstrBot message/reply contract."""
    for field in TELEGRAM_MESSAGE_UPDATES:
        message = getattr(update, field, None)
        if message is not None:
            if field == "business_message" and (
                not message.business_connection_id
                or message.chat.type != ChatType.PRIVATE
                or message.sender_business_bot is not None
                or message.from_user is None
                or message.from_user.id != message.chat.id
            ):
                # Business ingestion is for incoming customer messages, not
                # account-owner sends or bot-generated outgoing echoes.
                return None
            return message
    return None


def _telegram_location_component(
    location: object,
    *,
    title: str | None = None,
    address: str | None = None,
) -> Comp.Location | None:
    latitude = getattr(location, "latitude", None)
    longitude = getattr(location, "longitude", None)
    if isinstance(latitude, bool) or not isinstance(latitude, (int, float)):
        return None
    if isinstance(longitude, bool) or not isinstance(longitude, (int, float)):
        return None
    return Comp.Location(
        lat=float(latitude),
        lon=float(longitude),
        title=title or "",
        content=address or "",
    )


def _telegram_member_role(status: object) -> str:
    value = str(getattr(status, "value", status) or "").strip().lower()
    return {
        "creator": "owner",
        "group_owner": "owner",
        "owner": "owner",
        "administrator": "admin",
        "admin": "admin",
        "restricted": "member",
        "member": "member",
    }.get(value, "unknown")


def _telegram_member_target(raw_message: object) -> tuple[int, int] | None:
    """Extract the group chat and sender ids for a member-role lookup."""
    if raw_message is None:
        return None
    telegram_message = _telegram_message(cast(Update, raw_message))
    if telegram_message is None:
        return None
    chat = getattr(telegram_message, "chat", None)
    from_user = getattr(telegram_message, "from_user", None)
    chat_id = getattr(chat, "id", None)
    user_id = getattr(from_user, "id", None)
    if type(chat_id) is not int or type(user_id) is not int:
        return None
    return chat_id, user_id


@register_platform_adapter("telegram", "telegram 适配器")
class TelegramPlatformAdapter(Platform):
    PLATFORM_CAPABILITIES: ClassVar = TELEGRAM_CAPABILITIES
    _TELEGRAM_COMMAND_LIMIT = 100
    _FORUM_TOPIC_NAME_CACHE_MAX_SIZE = 1000
    _POLL_TIMEOUT = 10
    _POLL_WATCHDOG_TIMEOUT = 45.0
    _BOOTSTRAP_TIMEOUT = 30.0
    _SHUTDOWN_BUDGET = 9.0
    _CONFLICT_BACKOFF_MAX = 30.0
    _MEDIA_GROUP_MAX_ACTIVE = 128
    _MEDIA_GROUP_MAX_ITEMS = 10
    _MEDIA_GROUP_PROCESS_TIMEOUT = 60.0
    _UPDATE_REPLAY_CACHE_SIZE = 4096
    _MEMBER_ROLE_CACHE_MAX_SIZE = 4096
    _MEMBER_ROLE_TTL_SECONDS = 300.0
    _CALLBACK_BINDING_MAX_SIZE = 2048
    _CALLBACK_DEFAULT_TTL = 300.0
    _CALLBACK_MAX_TTL = 3600.0

    def __init__(
        self,
        platform_config: dict,
        platform_settings: dict,
        event_queue: asyncio.Queue,
    ) -> None:
        super().__init__(platform_config, event_queue)
        self.settings = platform_settings

        base_url = self.config.get(
            "telegram_api_base_url",
            "https://api.telegram.org/bot",
        )
        if not base_url:
            base_url = "https://api.telegram.org/bot"

        file_base_url = self.config.get(
            "telegram_file_base_url",
            "https://api.telegram.org/file/bot",
        )
        if not file_base_url:
            file_base_url = "https://api.telegram.org/file/bot"

        self.base_url = base_url
        self.file_base_url = file_base_url

        self.enable_command_register = self.config.get(
            "telegram_command_register",
            True,
        )
        self.enable_command_refresh = self.config.get(
            "telegram_command_auto_refresh",
            True,
        )
        self._last_command_snapshot: tuple[tuple[str, str], ...] | None = None
        self._command_refresh_lock = asyncio.Lock()
        self._delivery_limiter = TelegramDeliveryLimiter.from_config(self.config)

        self.scheduler = AsyncIOScheduler()
        self.scheduler.add_listener(
            lambda ev: logger.error(
                "Scheduled job %s raised: %s",
                ev.job_id,
                ev.exception,
                exc_info=ev.exception,
            ),
            EVENT_JOB_ERROR,
        )
        self._terminating = False
        self._stop_event = asyncio.Event()
        self._next_update_id: int | None = None
        self._allow_final_ack = True
        raw_delay = self.config.get("telegram_polling_restart_delay", 5.0)
        try:
            delay = float(raw_delay)
        except TypeError, ValueError:
            logger.warning(
                "Invalid 'telegram_polling_restart_delay' value %r in config, "
                "falling back to default 5.0s",
                raw_delay,
            )
            delay = 5.0

        if delay < 0.1:
            logger.warning(
                "Configured 'telegram_polling_restart_delay' (%s) is too small; "
                "enforcing minimum of 0.1s to avoid tight restart loops",
                delay,
            )
            delay = 0.1
        self._polling_restart_delay = delay
        self._polling_recovery_threshold = 3
        self._polling_failure_window = 60.0
        self._drop_pending_updates = True
        self._active_poll_task: asyncio.Task[Any] | None = None
        self._shutdown_task: asyncio.Task[None] | None = None
        self._seen_update_ids: OrderedDict[int, None] = OrderedDict()
        self._callback_bindings: OrderedDict[str, _TelegramCallbackBinding] = (
            OrderedDict()
        )
        self._forum_topic_names: dict[tuple[str, int | None], str] = {}
        self._member_roles: OrderedDict[tuple[int, int], tuple[float, str]] = (
            OrderedDict()
        )
        self._build_application()

        # Media groups own their asyncio tasks. Command menu refresh intentionally
        # remains on ``scheduler`` because either menu setting may be disabled.
        self.media_group_cache: dict[str, dict] = {}
        self._media_group_tasks: dict[str, asyncio.Task[None]] = {}
        self._accept_media_groups = True
        self.media_group_timeout = self._media_group_duration(
            "telegram_media_group_timeout", 2.5
        )
        self.media_group_max_wait = self._media_group_duration(
            "telegram_media_group_max_wait", 10.0
        )

    def _media_group_duration(self, key: str, default: float) -> float:
        raw_value = self.config.get(key, default)
        if isinstance(raw_value, bool):
            raw_value = default
        try:
            value = float(raw_value)
        except TypeError, ValueError:
            value = default

        if not math.isfinite(value) or value <= 0:
            logger.warning("Invalid '%s' value; using %.1fs", key, default)
            return default
        return value

    def _build_application(self) -> None:
        api_host = destination_host_from_url(self.base_url)
        api_route = resolve_proxy_route(
            local_config=self.config,
            destination_host=api_host,
        )
        file_host = destination_host_from_url(self.file_base_url)
        file_route = resolve_proxy_route(
            local_config=self.config,
            destination_host=file_host,
        )
        ssl_context = build_ssl_context_with_certifi()
        bot_httpx_kwargs = {
            "trust_env": api_route.trust_env,
            "verify": ssl_context,
        }
        if file_host and file_route.httpx_proxy != api_route.httpx_proxy:
            bot_httpx_kwargs["mounts"] = {
                f"all://{file_host}": httpx.AsyncHTTPTransport(
                    proxy=file_route.httpx_proxy,
                    verify=ssl_context,
                )
            }

        self._api_request = HTTPXRequest(
            connection_pool_size=256,
            proxy=api_route.httpx_proxy,
            httpx_kwargs=bot_httpx_kwargs,
        )
        self._polling_request = HTTPXRequest(
            connection_pool_size=1,
            proxy=api_route.httpx_proxy,
            httpx_kwargs={
                "trust_env": api_route.trust_env,
                "verify": ssl_context,
            },
        )
        builder = ApplicationBuilder()
        builder.request(self._api_request)
        builder.get_updates_request(self._polling_request)
        builder.job_queue(None)
        builder.updater(None)
        self.application = (
            builder.token(self.config["telegram_token"])
            .base_url(self.base_url)
            .base_file_url(self.file_base_url)
            .build()
        )
        callback_handler = CallbackQueryHandler(self.callback_query_handler)
        self.application.add_handler(callback_handler)
        message_handler = TelegramMessageHandler(
            filters=(
                filters.UpdateType.MESSAGE
                | filters.UpdateType.CHANNEL_POST
                | filters.UpdateType.BUSINESS_MESSAGE
            ),
            callback=self.message_handler,
        )
        self.application.add_handler(message_handler)
        self.client = self.application.bot
        logger.debug(f"Telegram base url: {self.client.base_url}")
        self._application_initialized = False
        self._application_started = False
        self._webhook_deleted = False

    @staticmethod
    def _consume_task_exception(task: asyncio.Task[Any]) -> None:
        if not task.cancelled():
            with suppress(Exception):
                task.exception()

    @classmethod
    async def _await_bounded(
        cls,
        coro: Coroutine[Any, Any, Any],
        timeout: float,  # noqa: ASYNC109
    ) -> bool:
        if timeout <= 0:
            coro.close()
            return False
        task = asyncio.create_task(coro)
        task.add_done_callback(cls._consume_task_exception)
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if task in done:
            with suppress(Exception):
                task.result()
            return True
        task.cancel()
        return False

    async def _close_clients(self, deadline: float | None = None) -> None:
        loop = asyncio.get_running_loop()

        def budget() -> float:
            return 2.0 if deadline is None else max(deadline - loop.time(), 0.0)

        if hasattr(self.client, "shutdown"):
            await self._await_bounded(self.client.shutdown(), budget())
        for req in (self._polling_request, self._api_request):
            await self._await_bounded(req.shutdown(), budget())

    async def _run_cancellable[T](
        self,
        coro: Coroutine[Any, Any, T],
        *,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> T:
        if self._terminating:
            coro.close()
            raise asyncio.CancelledError
        task = asyncio.create_task(coro)
        task.add_done_callback(self._consume_task_exception)
        stop_wait = asyncio.create_task(self._stop_event.wait())
        self._active_poll_task = task
        try:
            done, _ = await asyncio.wait(
                {task, stop_wait}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if task in done:
                return task.result()
            task.cancel()
            await asyncio.wait({task}, timeout=min(1.0, self._SHUTDOWN_BUDGET * 0.2))
            if stop_wait in done or self._terminating:
                raise asyncio.CancelledError
            raise TimeoutError
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            raise
        finally:
            stop_wait.cancel()
            if self._active_poll_task is task:
                self._active_poll_task = None

    async def _sleep_if_running(self, delay: float) -> None:
        if not self._terminating and delay > 0:
            try:
                await self._run_cancellable(asyncio.sleep(delay))
            except asyncio.CancelledError:
                if not self._terminating:
                    raise

    async def _shutdown_application(self) -> None:
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(self._do_shutdown())
        await asyncio.shield(self._shutdown_task)

    async def _do_shutdown(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._SHUTDOWN_BUDGET
        close_reserve = min(1.5, self._SHUTDOWN_BUDGET * 0.3)

        def remaining() -> float:
            return max(deadline - loop.time(), 0.0)

        if self.scheduler.running:
            with suppress(Exception):
                self.scheduler.shutdown(wait=False)
        with suppress(Exception):
            await self._cleanup_media_groups()

        poll_task = self._active_poll_task
        if poll_task is not None and not poll_task.done():
            poll_task.cancel()
            await asyncio.wait(
                {poll_task}, timeout=min(1.0, self._SHUTDOWN_BUDGET * 0.2)
            )

        graceful = True
        if self._application_started:
            self._application_started = False
            stop_limit = min(4.0, max(remaining() - close_reserve, 0.0))
            if not await self._await_bounded(self.application.stop(), stop_limit):
                graceful = False
                logger.warning(
                    "Telegram application.stop() timed out; forcing shutdown."
                )
                fetcher = getattr(
                    self.application, "_Application__update_fetcher_task", None
                )
                if isinstance(fetcher, asyncio.Task) and not fetcher.done():
                    fetcher.cancel()
                    await asyncio.wait(
                        {fetcher},
                        timeout=min(0.5, max(remaining() - close_reserve, 0.0)),
                    )

        if graceful and self._application_initialized:
            if (
                self._allow_final_ack
                and self._next_update_id is not None
                and remaining() > 2.5
            ):
                await self._await_bounded(
                    self.client.get_updates(
                        offset=self._next_update_id,
                        timeout=0,
                        read_timeout=1,
                        connect_timeout=1,
                        write_timeout=1,
                        pool_timeout=0.5,
                        allowed_updates=TELEGRAM_ALLOWED_UPDATES,
                    ),
                    min(1.0, remaining() - 2.0),
                )
            if self._terminating and self.enable_command_register and remaining() > 2.0:
                await self._await_bounded(
                    self.client.delete_my_commands(), min(1.0, remaining() - 1.5)
                )

        self._application_initialized = False
        if hasattr(self.application, "shutdown"):
            await self._await_bounded(self.application.shutdown(), remaining())
        await self._close_clients(deadline)

    def _start_command_scheduler(self) -> None:
        if not self.enable_command_refresh or not self.enable_command_register:
            return
        if self.scheduler.running:
            return

        self.scheduler.add_job(
            self.register_commands,
            "interval",
            seconds=self.config.get("telegram_command_register_interval", 300),
            id="telegram_command_register",
            misfire_grace_time=60,
            kwargs={"reconcile": True},
        )
        self.scheduler.start()

    @override
    async def send_by_session(
        self,
        session: MessageSession,
        message_chain: MessageChain,
    ):
        from_username = session.session_id
        result = await TelegramPlatformEvent.send_with_client(
            self.client,
            message_chain,
            from_username,
            getattr(self, "_delivery_limiter", None),
            platform_id=self.meta().id,
        )
        if result.success:
            self._schedule_metric(
                name=f"metric:send-by-session:{self.meta().name}",
            )
        return result

    @override
    async def invoke_capability(
        self,
        capability_name: str,
        action_name: str,
        **kwargs: Any,
    ) -> object:
        if capability_name != TELEGRAM_CAPABILITY_NAME:
            raise OneBotActionValidationError(
                "Unsupported Telegram capability",
                action=action_name,
            )
        descriptor = TELEGRAM_CAPABILITIES[0]
        action = descriptor.action(action_name)
        if action is None:
            raise OneBotActionValidationError(
                "Telegram action is not registered",
                action=action_name,
            )
        try:
            validated_kwargs = action.input_model.validate(kwargs)
        except OneBotActionValidationError as exc:
            raise OneBotActionValidationError(exc.message, action=action_name) from exc
        if action_name == "send_interactive":
            return await self._send_interactive(**validated_kwargs)
        return await self._answer_callback(**validated_kwargs)

    @staticmethod
    def _normalize_buttons(value: object) -> list[list[TelegramButton]]:
        if not isinstance(value, Sequence) or isinstance(value, str | bytes):
            raise OneBotActionValidationError(
                "Telegram buttons must be a sequence of rows",
                action="send_interactive",
            )
        rows: list[list[TelegramButton]] = []
        for row in value:
            if not isinstance(row, Sequence) or isinstance(row, str | bytes):
                raise OneBotActionValidationError(
                    "Telegram button rows must be sequences",
                    action="send_interactive",
                )
            normalized_row: list[TelegramButton] = []
            for item in row:
                if isinstance(item, TelegramButton):
                    button = item
                elif isinstance(item, Mapping):
                    try:
                        button = TelegramButton(
                            item["text"],
                            value=item.get("value"),
                            url=item.get("url"),
                        )
                    except (KeyError, TypeError, ValueError) as exc:
                        raise OneBotActionValidationError(
                            "Telegram buttons require text and one of value or url",
                            action="send_interactive",
                        ) from exc
                else:
                    raise OneBotActionValidationError(
                        "Telegram buttons require text and one of value or url",
                        action="send_interactive",
                    )
                normalized_row.append(button)
            if not normalized_row:
                raise OneBotActionValidationError(
                    "Telegram button rows must not be empty",
                    action="send_interactive",
                )
            rows.append(normalized_row)
        if not rows:
            raise OneBotActionValidationError(
                "Telegram buttons must not be empty",
                action="send_interactive",
            )
        return rows

    @classmethod
    def _normalize_ttl(cls, value: object) -> float:
        if value is None:
            return cls._CALLBACK_DEFAULT_TTL
        if isinstance(value, bool):
            raise OneBotActionValidationError(
                "Telegram callback TTL must be numeric",
                action="send_interactive",
            )
        try:
            ttl = float(str(value))
        except (TypeError, ValueError, OverflowError) as exc:
            raise OneBotActionValidationError(
                "Telegram callback TTL must be numeric",
                action="send_interactive",
            ) from exc
        if not 1 <= ttl <= cls._CALLBACK_MAX_TTL:
            raise OneBotActionValidationError(
                f"Telegram callback TTL must be between 1 and {cls._CALLBACK_MAX_TTL:.0f} seconds",
                action="send_interactive",
            )
        return ttl

    @staticmethod
    def _normalize_allowed_users(value: object) -> frozenset[str]:
        if value is None:
            return frozenset()
        if isinstance(value, str | bytes) or not isinstance(value, Sequence):
            raise OneBotActionValidationError(
                "Telegram allowed_user_ids must be a sequence",
                action="send_interactive",
            )
        users: set[str] = set()
        for item in value:
            if isinstance(item, bool) or not isinstance(item, (str, int)):
                raise OneBotActionValidationError(
                    "Telegram allowed_user_ids must contain string or integer IDs",
                    action="send_interactive",
                )
            normalized = str(item).strip()
            if not normalized:
                raise OneBotActionValidationError(
                    "Telegram allowed_user_ids must contain non-empty IDs",
                    action="send_interactive",
                )
            users.add(normalized)
        return frozenset(users)

    @staticmethod
    def _normalize_allowed_roles(value: object) -> frozenset[str]:
        if value is None:
            return frozenset()
        if isinstance(value, str | bytes) or not isinstance(value, Sequence):
            raise OneBotActionValidationError(
                "Telegram allowed_roles must be a sequence",
                action="send_interactive",
            )
        roles: set[str] = set()
        for item in value:
            if not isinstance(item, str):
                raise OneBotActionValidationError(
                    "Telegram allowed_roles must contain text roles",
                    action="send_interactive",
                )
            normalized = item.strip().lower()
            if not normalized or normalized not in {
                "creator",
                "administrator",
                "member",
            }:
                raise OneBotActionValidationError(
                    "Telegram allowed_roles contains an unsupported role",
                    action="send_interactive",
                )
            roles.add(normalized)
        return frozenset(roles)

    def _prune_callback_bindings(self) -> None:
        now = time.monotonic()
        expired = [
            token
            for token, binding in self._callback_bindings.items()
            if binding.expires_at <= now
        ]
        for token in expired:
            self._callback_bindings.pop(token, None)

    def _new_callback_token(self) -> str:
        self._prune_callback_bindings()
        while True:
            token = TELEGRAM_CALLBACK_PREFIX + secrets.token_urlsafe(24)
            if token not in self._callback_bindings:
                return token

    async def _send_interactive(
        self,
        *,
        target: str,
        text: str,
        buttons: object,
        allowed_user_ids: object = None,
        allowed_roles: object = None,
        ttl_seconds: object = None,
    ) -> TelegramDeliveryReceipt:
        rows = self._normalize_buttons(buttons)
        users = self._normalize_allowed_users(allowed_user_ids)
        roles = self._normalize_allowed_roles(allowed_roles)
        ttl = self._normalize_ttl(ttl_seconds)
        route_target = str(target)
        try:
            chat_id, message_thread_id, business_connection_id = (
                resolve_telegram_api_target(route_target)
            )
        except (TypeError, ValueError) as exc:
            raise OneBotActionValidationError(
                "Telegram target is invalid",
                action="send_interactive",
            ) from exc
        api_chat_id: str | int = (
            int(chat_id) if chat_id.lstrip("-").isdigit() else chat_id
        )
        button_count = sum(len(row) for row in rows)
        if button_count > self._CALLBACK_BINDING_MAX_SIZE:
            raise OneBotActionValidationError(
                "Telegram interactive message has too many buttons",
                action="send_interactive",
            )
        tokens: list[str] = []
        now = time.monotonic()
        keyboard: list[list[InlineKeyboardButton]] = []
        for row in rows:
            keyboard_row: list[InlineKeyboardButton] = []
            for button in row:
                if button.value is None:
                    keyboard_row.append(
                        InlineKeyboardButton(
                            text=button.text,
                            url=str(button.url),
                        )
                    )
                    continue
                token = self._new_callback_token()
                if len(token.encode("utf-8")) > TELEGRAM_CALLBACK_DATA_LIMIT:
                    raise OneBotActionValidationError(
                        "Telegram callback token exceeds the Bot API limit",
                        action="send_interactive",
                    )
                self._callback_bindings[token] = _TelegramCallbackBinding(
                    value=button.value,
                    target=route_target,
                    chat_id=chat_id,
                    message_thread_id=message_thread_id,
                    business_connection_id=business_connection_id,
                    bot_id=str(self.client.id),
                    message_id=None,
                    allowed_user_ids=users,
                    allowed_roles=roles,
                    expires_at=now + ttl,
                )
                tokens.append(token)
                keyboard_row.append(
                    InlineKeyboardButton(text=button.text, callback_data=token)
                )
            keyboard.append(keyboard_row)
        while len(self._callback_bindings) > self._CALLBACK_BINDING_MAX_SIZE:
            self._callback_bindings.popitem(last=False)

        payload: dict[str, Any] = {
            "chat_id": api_chat_id,
            "text": text,
            "reply_markup": InlineKeyboardMarkup(keyboard),
        }
        if message_thread_id is not None:
            payload["message_thread_id"] = message_thread_id
        if business_connection_id:
            payload["business_connection_id"] = business_connection_id
        try:
            result = await self.client.send_message(**payload)
        except asyncio.CancelledError:
            for token in tokens:
                self._callback_bindings.pop(token, None)
            raise
        except Exception:
            for token in tokens:
                self._callback_bindings.pop(token, None)
            logger.warning("[Telegram] Interactive message submission failed")
            return TelegramDeliveryReceipt(
                status="failed",
                platform_id=self.meta().id,
                target=route_target,
            )
        raw_message_id = getattr(result, "message_id", None)
        if raw_message_id is None:
            for token in tokens:
                self._callback_bindings.pop(token, None)
            logger.warning("[Telegram] Interactive send returned no message ID")
            return TelegramDeliveryReceipt(
                status="failed",
                platform_id=self.meta().id,
                target=route_target,
            )
        try:
            message_id = int(raw_message_id)
        except TypeError, ValueError, OverflowError:
            for token in tokens:
                self._callback_bindings.pop(token, None)
            logger.warning("[Telegram] Interactive send returned an invalid message ID")
            return TelegramDeliveryReceipt(
                status="failed",
                platform_id=self.meta().id,
                target=route_target,
            )
        for token in tokens:
            binding = self._callback_bindings.get(token)
            if binding is not None:
                self._callback_bindings[token] = replace(
                    binding,
                    message_id=int(message_id),
                )
        return TelegramDeliveryReceipt(
            status="accepted",
            platform_id=self.meta().id,
            target=route_target,
            message_ids=(str(message_id),),
        )

    async def _answer_callback(
        self,
        *,
        callback_id: str,
        text: str | None = None,
        show_alert: bool = False,
    ) -> bool:
        payload: dict[str, Any] = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text
        if show_alert:
            payload["show_alert"] = True
        try:
            await self.client.answer_callback_query(**payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            return False
        return True

    async def _ack_callback(self, query: object, *, text: str | None = None) -> None:
        callback_id = getattr(query, "id", None)
        if callback_id is None:
            return
        await self._answer_callback(callback_id=str(callback_id), text=text)

    async def callback_query_handler(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        query = getattr(update, "callback_query", None)
        if query is None:
            return
        if update.update_id in self._seen_update_ids:
            await self._ack_callback(query, text="This action is no longer available.")
            return
        self._seen_update_ids[update.update_id] = None
        if len(self._seen_update_ids) > self._UPDATE_REPLAY_CACHE_SIZE:
            self._seen_update_ids.popitem(last=False)

        data = getattr(query, "data", None)
        token = str(data) if isinstance(data, str) else ""
        if token.startswith(BUTTON_CALLBACK_PREFIX):
            await self._handle_portable_button_callback(update, context, query, token)
            return
        self._prune_callback_bindings()
        binding = self._callback_bindings.get(token)
        if binding is None or not token.startswith(TELEGRAM_CALLBACK_PREFIX):
            await self._ack_callback(query, text="This action is no longer available.")
            return
        # Acknowledge before role lookup or event processing to stop Telegram's
        # client-side spinner even when downstream work is slow.
        await self._ack_callback(query)

        message = getattr(query, "message", None)
        actor = getattr(query, "from_user", None)
        chat = getattr(message, "chat", None)
        actor_id = str(getattr(actor, "id", ""))
        bot_id = str(getattr(context.bot, "id", self.client.id))
        message_id = getattr(message, "message_id", None)
        if (
            binding.bot_id != bot_id
            or message is None
            or chat is None
            or actor is None
            or message_id is None
            or (binding.allowed_user_ids and actor_id not in binding.allowed_user_ids)
        ):
            return

        raw_thread_id = (
            getattr(message, "message_thread_id", None)
            if getattr(message, "is_topic_message", False) is True
            else None
        )
        is_forum = getattr(chat, "is_forum", False) is True
        callback_target = format_telegram_target(
            chat.id,
            raw_thread_id,
            getattr(message, "business_connection_id", None),
            is_forum=is_forum,
        )
        legacy_callback_target = format_telegram_target(
            chat.id,
            raw_thread_id,
            getattr(message, "business_connection_id", None),
        )
        if (
            binding.target not in (callback_target, legacy_callback_target)
            or binding.message_id != message_id
        ):
            return

        role = "member"
        if binding.allowed_roles:
            if getattr(chat, "type", None) == ChatType.PRIVATE:
                role = "member"
            else:
                try:
                    member = await self.client.get_chat_member(
                        chat_id=chat.id,
                        user_id=getattr(actor, "id"),
                    )
                    role = str(
                        getattr(getattr(member, "status", None), "value", "member")
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    return
            if role not in binding.allowed_roles:
                return

        if self._callback_bindings.pop(token, None) is not binding:
            # Another update for the same token was handled while this one was
            # awaiting role lookup. Keep the binding single-use.
            await self._ack_callback(query, text="This action is no longer available.")
            return

        abm = AstrBotMessage()
        is_private = getattr(chat, "type", None) == ChatType.PRIVATE
        abm.type = (
            MessageType.FRIEND_MESSAGE if is_private else MessageType.GROUP_MESSAGE
        )
        abm.session_id = callback_target
        abm.message_id = str(message_id)
        abm.self_id = bot_id
        abm.sender = MessageMember(
            actor_id,
            getattr(actor, "username", None) or getattr(actor, "full_name", None),
        )
        abm.message = []
        abm.message_str = ""
        if not is_private:
            group_id = str(chat.id)
            thread_id = normalize_telegram_thread_id(
                raw_thread_id,
                is_forum=is_forum,
            )
            if thread_id is not None:
                group_id += f"#{thread_id}"
            abm.group = Group(
                group_id=group_id, group_name=getattr(chat, "title", None)
            )
        abm.raw_message = update
        event = self.create_event(abm)
        callback = TelegramCallbackEvent(
            callback_id=str(getattr(query, "id", "")),
            data=binding.value,
            user_id=actor_id,
            bot_id=bot_id,
            chat_id=str(chat.id),
            message_id=str(message_id),
            session_id=callback_target,
            message_thread_id=(
                str(raw_thread_id) if raw_thread_id is not None else None
            ),
            business_connection_id=getattr(message, "business_connection_id", None),
            actor_role=role,
        )
        event.set_extra("telegram_callback", callback)
        event.set_extra("explicit_surface", True)
        event.set_platform_member_role(role, source="callback")
        self.commit_event(event)

    async def _handle_portable_button_callback(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        query: object,
        token: str,
    ) -> None:
        """Dispatch a portable button callback as a normalized button event."""
        try:
            action_id, data = await decode_button_callback_async(token)
        except ButtonActionExpiredError:
            await self._answer_callback(
                callback_id=str(getattr(query, "id", "")),
                text=BUTTON_ACTION_EXPIRED_MESSAGE,
                show_alert=True,
            )
            return
        except ValueError:
            await self._ack_callback(query, text="This action is no longer available.")
            return
        await self._ack_callback(query)

        source_message = getattr(query, "message", None)
        actor = getattr(query, "from_user", None)
        chat = getattr(source_message, "chat", None) or getattr(
            update, "effective_chat", None
        )
        if chat is None or actor is None:
            logger.warning(
                "Received a Telegram button callback without a chat or sender."
            )
            return
        raw_thread_id = (
            getattr(source_message, "message_thread_id", None)
            if source_message is not None
            and getattr(source_message, "is_topic_message", False) is True
            else None
        )
        is_forum = getattr(chat, "is_forum", False) is True
        business_connection_id = (
            getattr(source_message, "business_connection_id", None)
            if source_message is not None
            else None
        )
        chat_id = str(chat.id)
        abm = AstrBotMessage()
        if getattr(chat, "type", None) == ChatType.PRIVATE:
            abm.type = MessageType.FRIEND_MESSAGE
            abm.session_id = format_telegram_target(
                chat_id, raw_thread_id, business_connection_id
            )
        else:
            abm.type = MessageType.GROUP_MESSAGE
            thread_id = normalize_telegram_thread_id(raw_thread_id, is_forum=is_forum)
            group_id = f"{chat_id}#{thread_id}" if thread_id is not None else chat_id
            abm.session_id = group_id if thread_id is not None else chat_id
            abm.group = Group(
                group_id=group_id,
                group_name=getattr(chat, "title", None),
            )
        raw_source_id = (
            getattr(source_message, "message_id", None)
            if source_message is not None
            else None
        )
        abm.message_id = str(getattr(query, "id", ""))
        abm.self_id = str(getattr(context.bot, "id", self.client.id))
        abm.sender = MessageMember(
            str(getattr(actor, "id", "")),
            getattr(actor, "username", None)
            or getattr(actor, "full_name", None)
            or "Unknown",
        )
        abm.raw_message = update
        abm.message_str = action_id
        abm.message = [
            Comp.ButtonInteraction(
                action_id=action_id,
                data=data,
                interaction_id=str(getattr(query, "id", "")),
                source_message_id=(
                    str(raw_source_id) if raw_source_id is not None else None
                ),
                callback_data=token,
            )
        ]
        await self.handle_msg(abm)

    @override
    def meta(self) -> PlatformMetadata:
        id_ = self.config.get("id") or "telegram"
        return PlatformMetadata(name="telegram", description="telegram 适配器", id=id_)

    @override
    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        failures = 0
        last_failure_at = 0.0
        backoff = 1.0
        try:
            while not self._terminating:
                try:
                    if not self._application_initialized:
                        await self._run_cancellable(
                            self.application.initialize(),
                            timeout=self._BOOTSTRAP_TIMEOUT,
                        )
                        if self._terminating:
                            break
                        self._application_initialized = True
                    if not self._application_started:
                        if self._terminating:
                            break
                        await self.application.start()
                        self._application_started = True
                        self._accept_media_groups = True
                        if self.enable_command_register:
                            await self._run_cancellable(self.register_commands())
                        if self._terminating:
                            break
                        self._start_command_scheduler()
                    if not self._webhook_deleted:
                        await self._run_cancellable(
                            self.client.delete_webhook(
                                drop_pending_updates=self._drop_pending_updates
                            ),
                            timeout=self._BOOTSTRAP_TIMEOUT,
                        )
                        self._drop_pending_updates = False
                        self._webhook_deleted = True
                        logger.info("Telegram Platform Adapter is running.")

                    if self._terminating:
                        break
                    await self._polling_request.initialize()
                    updates = await self._run_cancellable(
                        self.client.get_updates(
                            offset=self._next_update_id,
                            timeout=self._POLL_TIMEOUT,
                            allowed_updates=TELEGRAM_ALLOWED_UPDATES,
                        ),
                        timeout=self._POLL_WATCHDOG_TIMEOUT,
                    )
                except asyncio.CancelledError:
                    if self._terminating:
                        break
                    raise
                except Forbidden, InvalidToken:
                    self._allow_final_ack = False
                    msg = "Telegram token is invalid or unauthorized. Polling stopped."
                    logger.error(msg)
                    self.record_error(msg)
                    break
                except RetryAfter as e:
                    self._allow_final_ack = False
                    failures, last_failure_at = 0, 0.0
                    delay = e.retry_after
                    if isinstance(delay, timedelta):
                        delay = delay.total_seconds()
                    wait_s = max(float(delay), 0.0) + 0.5
                    logger.warning(
                        "Telegram rate-limited polling; sleeping %.1fs.", wait_s
                    )
                    await self._sleep_if_running(wait_s)
                    continue
                except (Conflict, BadRequest) as e:
                    if isinstance(e, Conflict):
                        self._allow_final_ack = False
                    failures, last_failure_at = 0, 0.0
                    logger.error(f"Telegram polling error: {type(e).__name__}: {e}")
                    await self._sleep_if_running(backoff)
                    backoff = min(self._CONFLICT_BACKOFF_MAX, backoff * 2)
                    continue
                except (NetworkError, TimeoutError) as e:
                    if not self._webhook_deleted:
                        logger.warning(
                            "Telegram startup failed (%s: %s); retrying in %ss.",
                            type(e).__name__,
                            e,
                            self._polling_restart_delay,
                        )
                        if not self._application_initialized:
                            await self._close_clients()
                        await self._sleep_if_running(self._polling_restart_delay)
                        continue
                    now = loop.time()
                    if (
                        last_failure_at
                        and now - last_failure_at > self._polling_failure_window
                    ):
                        failures = 0
                    last_failure_at, failures = now, failures + 1
                    logger.warning(
                        "Telegram polling failure %s/%s: %s: %s",
                        failures,
                        self._polling_recovery_threshold,
                        type(e).__name__,
                        e,
                        exc_info=e if failures == 1 else False,
                    )
                    if failures < self._polling_recovery_threshold:
                        await self._sleep_if_running(min(float(failures), 2.0))
                        continue
                    logger.warning(
                        "Telegram polling hit %s consecutive network failures; "
                        "recycling polling HTTP client.",
                        failures,
                    )
                    await self._await_bounded(self._polling_request.shutdown(), 2.0)
                    if not self._terminating:
                        try:
                            await self._polling_request.initialize()
                        except Exception:
                            logger.warning(
                                "Failed to reinitialize Telegram polling HTTP client.",
                                exc_info=True,
                            )
                        else:
                            failures, last_failure_at = 0, 0.0
                    await self._sleep_if_running(self._polling_restart_delay)
                    continue
                except Exception as e:
                    logger.exception(
                        "Telegram polling crashed (%s: %s); retrying in %ss.",
                        type(e).__name__,
                        e,
                        self._polling_restart_delay,
                    )
                    if not self._application_initialized:
                        await self._close_clients()
                    await self._sleep_if_running(self._polling_restart_delay)
                    continue

                self._allow_final_ack = True
                backoff, failures, last_failure_at = 1.0, 0, 0.0
                if updates and not self._terminating:
                    for update in updates:
                        await self.application.update_queue.put(update)
                    self._next_update_id = updates[-1].update_id + 1
        finally:
            await self._shutdown_application()

    async def register_commands(self, *, reconcile: bool = False) -> None:
        """收集所有注册的指令并注册到 Telegram"""
        async with self._command_refresh_lock:
            try:
                commands = self.collect_commands()
                snapshot = tuple((cmd.command, cmd.description) for cmd in commands)
                if not reconcile and snapshot == self._last_command_snapshot:
                    return
                if commands:
                    await self.client.set_my_commands(commands)
                else:
                    await self.client.delete_my_commands()
                self._last_command_snapshot = snapshot

            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"向 Telegram 注册指令时发生错误: {e!s}")

    @override
    async def refresh_registered_commands(self) -> None:
        if (
            self.enable_command_register
            and self._application_started
            and self.client is not None
        ):
            await self.register_commands()

    def collect_commands(self) -> list[BotCommand]:
        """从注册的处理器中收集所有指令"""
        command_dict: dict[str, tuple[str, bool]] = {}
        skip_commands = {"start"}

        for handler_md in self.get_handler_registry().get_handlers_by_event_type(
            EventType.AdapterMessageEvent,
            only_activated=False,
        ):
            plugin = self.get_plugin_registry().get_by_module(
                handler_md.handler_module_path,
            )
            if plugin is None or not plugin.activated:
                continue
            handler_metadata = handler_md
            for event_filter in handler_metadata.event_filters:
                cmd_info_list = self._extract_command_info(
                    event_filter,
                    handler_metadata,
                    skip_commands,
                )
                if cmd_info_list:
                    if isinstance(event_filter, CommandFilter):
                        primary_names = {event_filter.command_name}
                    elif isinstance(event_filter, CommandGroupFilter):
                        primary_names = {event_filter.group_name}
                    else:
                        primary_names = set()
                    for cmd_name, description in cmd_info_list:
                        is_alias = cmd_name not in primary_names
                        if cmd_name in command_dict:
                            logger.warning(
                                f"命令名 '{cmd_name}' 重复注册，将使用首次注册的定义: "
                                f"'{command_dict[cmd_name][0]}'"
                            )
                            if not is_alias and command_dict[cmd_name][1]:
                                command_dict[cmd_name] = (
                                    command_dict[cmd_name][0],
                                    False,
                                )
                        else:
                            command_dict[cmd_name] = (description, is_alias)

        commands_a = sorted(
            command_dict,
            key=lambda command: (command_dict[command][1], command),
        )
        omitted_count = max(0, len(commands_a) - self._TELEGRAM_COMMAND_LIMIT)
        if omitted_count:
            logger.warning(
                "Telegram command menu limit reached; omitted %d commands "
                "after the first %d sorted entries (first omitted: %s).",
                omitted_count,
                self._TELEGRAM_COMMAND_LIMIT,
                commands_a[self._TELEGRAM_COMMAND_LIMIT],
            )
            commands_a = commands_a[: self._TELEGRAM_COMMAND_LIMIT]
        return [BotCommand(cmd, command_dict[cmd][0]) for cmd in commands_a]

    @staticmethod
    def _extract_command_info(
        event_filter,
        handler_metadata,
        skip_commands: set,
    ) -> list[tuple[str, str]] | None:
        """从事件过滤器中提取指令信息，包括所有别名"""
        cmd_names = []
        is_group = False
        if isinstance(event_filter, CommandFilter) and event_filter.command_name:
            if (
                event_filter.parent_command_names
                and event_filter.parent_command_names != [""]
            ):
                return None
            # 收集主命令名和所有别名
            cmd_names = [event_filter.command_name]
            if event_filter.alias:
                cmd_names.extend(sorted(event_filter.alias))
        elif isinstance(event_filter, CommandGroupFilter):
            if event_filter.parent_group:
                return None
            cmd_names = [event_filter.group_name, *sorted(event_filter.alias)]
            is_group = True

        result = []
        for cmd_name in cmd_names:
            if not cmd_name or cmd_name in skip_commands:
                continue
            if not re.match(r"^[a-z0-9_]+$", cmd_name) or len(cmd_name) > 32:
                continue

            # Build description.
            description = handler_metadata.desc or (
                f"Command group: {cmd_name}" if is_group else f"Command: {cmd_name}"
            )
            if len(description) > 30:
                description = description[:30] + "..."
            result.append((cmd_name, description))

        return result if result else None

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = _telegram_message(update)
        if message is None:
            return
        message_thread_id = (
            message.message_thread_id if message.is_topic_message is True else None
        )
        chat_id, api_thread_id, business_connection_id = resolve_telegram_api_target(
            format_telegram_target(
                message.chat.id, message_thread_id, message.business_connection_id
            )
        )
        api_chat_id: str | int = chat_id
        if chat_id.lstrip("-").isdigit():
            api_chat_id = int(chat_id)
        payload = {
            "chat_id": api_chat_id,
            "text": self.config["start_message"],
        }
        if api_thread_id is not None:
            payload["message_thread_id"] = api_thread_id
        if business_connection_id:
            payload["business_connection_id"] = business_connection_id
        limiter = getattr(self, "_delivery_limiter", None)
        if limiter is None:
            await context.bot.send_message(**payload)
        else:
            await limiter.call(
                str(api_chat_id),
                lambda: context.bot.send_message(**payload),
                retryable=False,
            )

    async def message_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        telegram_message = _telegram_message(update)
        if telegram_message is None:
            return
        if update.update_id in self._seen_update_ids:
            return
        self._seen_update_ids[update.update_id] = None
        if len(self._seen_update_ids) > self._UPDATE_REPLAY_CACHE_SIZE:
            self._seen_update_ids.popitem(last=False)
        logger.debug("Telegram message update: %s", update.update_id)

        # Handle media group messages.
        if telegram_message.media_group_id:
            await self.handle_media_group_message(update, context)
            return

        # Handle regular messages
        abm = await self.convert_message(update, context)
        if abm:
            await self.handle_msg(abm)

    @staticmethod
    async def _resolve_telegram_attachment_file_path(attachment) -> str | None:
        fetched = await attachment.get_file()
        file_path = getattr(fetched, "file_path", None)
        if not file_path:
            logger.warning("Telegram attachment file_path is None.")
            return None
        return str(file_path)

    @staticmethod
    def _parse_text_entities(
        text: str,
        entities: Sequence[MessageEntity] | None,
        bot_username: str,
        bot_id: int,
        *,
        strip_self_mention: bool = False,
    ) -> tuple[str, list[Comp.Plain | Comp.Mention]]:
        """Build command text and an ordered message chain from Telegram entities.

        Args:
            text: Original message body or media caption.
            entities: Telegram entities with UTF-16 offsets into the text.
            bot_username: Bot username used to identify self mentions.
            bot_id: Bot numeric id used for self mention targets.
            strip_self_mention: Remove self mentions from command text.

        Returns:
            Command text and the ordered text and mention components.
        """
        # Telegram offsets count UTF-16 code units, not Python code points.
        boundaries = {0: 0}
        offset = 0
        for index, char in enumerate(text):
            offset += 2 if ord(char) > 0xFFFF else 1
            boundaries[offset] = index + 1

        mentions: list[tuple[int, int, Comp.Mention, bool]] = []
        seen_mentions: set[tuple[int, int]] = set()
        insertions: dict[int, list[str]] = {}
        for entity in entities or ():
            entity_offset = getattr(entity, "offset", None)
            entity_length = getattr(entity, "length", None)
            if (
                type(entity_offset) is not int
                or type(entity_length) is not int
                or entity_length <= 0
            ):
                continue
            start = boundaries.get(entity_offset)
            end = boundaries.get(entity_offset + entity_length)
            if start is None or end is None or start >= end:
                continue
            value = text[start:end]
            entity_type = getattr(entity, "type", None)
            if entity_type == "text_link":
                # Telegram hides the URL behind the linked text; keep it visible.
                url = getattr(entity, "url", None)
                if isinstance(url, str) and url:
                    insertions.setdefault(end, []).append(f" ({url})")
                continue
            if entity_type == "mention":
                if re.fullmatch(r"@[A-Za-z0-9_]+", value) is None:
                    continue
                name = value[1:]
                is_self = name.lower() == bot_username.lower()
                target = str(bot_id) if is_self else name
                mention = Comp.Mention(target=target, name=name)
            elif entity_type == "text_mention":
                user = getattr(entity, "user", None)
                user_id = getattr(user, "id", None)
                if type(user_id) is not int:
                    continue
                name = value
                is_self = user_id == bot_id
                mention = Comp.Mention(target=str(user_id), name=name)
            else:
                continue
            if (start, end) in seen_mentions:
                continue
            seen_mentions.add((start, end))
            mentions.append((start, end, mention, is_self))

        mentions.sort(key=lambda item: (item[0], item[1]))
        mention_starts: dict[int, list[Comp.Mention]] = {}
        plain_skip: set[int] = set()
        command_skip: set[int] = set()
        for start, end, mention, is_self in mentions:
            mention_starts.setdefault(start, []).append(mention)
            plain_skip.update(range(start, end))
            if is_self and strip_self_mention:
                command_skip.update(range(start, end))

        components: list[Comp.Plain | Comp.Mention] = []
        plain_parts: list[str] = []
        command_parts: list[str] = []

        def flush_plain() -> None:
            if plain_parts:
                components.append(Comp.Plain("".join(plain_parts)))
                plain_parts.clear()

        length = len(text)
        for index in range(length + 1):
            for insertion in insertions.get(index, ()):
                plain_parts.append(insertion)
                command_parts.append(insertion)
            if index in mention_starts:
                flush_plain()
                components.extend(mention_starts[index])
            if index == length:
                break
            if index not in plain_skip:
                plain_parts.append(text[index])
            if index not in command_skip:
                command_parts.append(text[index])
        flush_plain()
        return "".join(command_parts), components

    @staticmethod
    def _apply_quote_hidden_links(telegram_message, quote_text: str) -> str:
        """Recover link URLs inside a Telegram partial quote.

        Telegram omits ``text_link`` entities from the quote payload, so the
        URLs are re-inserted by matching the quote against its source message
        using UTF-16 offsets.
        """
        original = telegram_message.reply_to_message
        position = getattr(getattr(telegram_message, "quote", None), "position", None)
        if original is None or type(position) is not int:
            return quote_text
        quote_utf16 = quote_text.encode("utf-16-le")
        original_utf16 = (original.text or original.caption or "").encode("utf-16-le")
        start = position * 2
        end = start + len(quote_utf16)
        if original_utf16[start:end] != quote_utf16:
            return quote_text
        for entity in reversed(original.entities or original.caption_entities or ()):
            link_start = entity.offset * 2
            link_end = (entity.offset + entity.length) * 2
            if (
                entity.type == "text_link"
                and entity.url
                and link_start < end
                and link_end > start
            ):
                offset = min(link_end, end) - start
                quote_utf16 = (
                    quote_utf16[:offset]
                    + f" ({entity.url})".encode("utf-16-le")
                    + quote_utf16[offset:]
                )
        return quote_utf16.decode("utf-16-le")

    @staticmethod
    def _telegram_media_metadata(
        media,
    ) -> dict[str, str | int | float | None] | None:
        """Copy stable Telegram media metadata without forcing a download."""
        metadata: dict[str, str | int | float | None] = {}
        for name in (
            "file_id",
            "file_unique_id",
            "mime_type",
            "duration",
            "file_size",
            "width",
            "height",
        ):
            value = getattr(media, name, None)
            total_seconds = getattr(value, "total_seconds", None)
            if name == "duration" and callable(total_seconds):
                value = int(cast(Callable[[], float], total_seconds)())
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                metadata[name] = value
        file_name = getattr(media, "file_name", None)
        if isinstance(file_name, str) and file_name:
            metadata["file_name"] = file_name
        return metadata or None

    def _apply_telegram_caption(
        self,
        message: AstrBotMessage,
        telegram_message,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        if telegram_message.caption:
            message.message_str, components = self._parse_text_entities(
                telegram_message.caption,
                telegram_message.caption_entities,
                context.bot.username,
                context.bot.id,
                strip_self_mention=True,
            )
            message.message.extend(components)

    async def _populate_telegram_message_content(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        message: AstrBotMessage,
    ) -> bool:
        """Populate text or media components; return False for /start."""
        telegram_message = _telegram_message(update)
        if telegram_message is None:
            return True

        if telegram_message.text:
            plain_text, components = self._parse_text_entities(
                telegram_message.text,
                telegram_message.entities,
                context.bot.username,
                context.bot.id,
                strip_self_mention=True,
            )

            # 群聊场景命令特殊处理
            if plain_text.startswith("/"):
                command_parts = plain_text.split(" ", 1)
                if "@" in command_parts[0]:
                    command, bot_name = command_parts[0].split("@")
                    if bot_name == self.client.username:
                        plain_text = command + (
                            f" {command_parts[1]}" if len(command_parts) > 1 else ""
                        )
                        for component in components:
                            if isinstance(component, Comp.Plain):
                                if component.text.startswith(command_parts[0]):
                                    component.text = (
                                        command
                                        + component.text[len(command_parts[0]) :]
                                    )
                                break

            message.message.extend(components)
            message.message_str = plain_text
            if message.message_str.strip() == "/start":
                await self.start(update, context)
                return False
            return True

        if telegram_message.voice:
            voice = telegram_message.voice
            record = Comp.Record(file="", metadata=self._telegram_media_metadata(voice))
            record.set_source_resolver(
                lambda voice=voice: self._resolve_telegram_attachment_file_path(voice)
            )
            message.message.append(record)
            self._apply_telegram_caption(message, telegram_message, context)
        elif telegram_message.audio:
            audio = telegram_message.audio
            record = Comp.Record(file="", metadata=self._telegram_media_metadata(audio))
            record.set_source_resolver(
                lambda audio=audio: self._resolve_telegram_attachment_file_path(audio)
            )
            message.message.append(record)
            self._apply_telegram_caption(message, telegram_message, context)
        elif telegram_message.animation:
            animation = telegram_message.animation
            image = Comp.Image(
                file="",
                _type="animation",
                metadata=self._telegram_media_metadata(animation),
            )
            image.set_source_resolver(
                lambda animation=animation: self._resolve_telegram_attachment_file_path(
                    animation
                )
            )
            message.message.append(image)
            self._apply_telegram_caption(message, telegram_message, context)
        elif telegram_message.photo:
            photo = telegram_message.photo[-1]
            image = Comp.Image(file="", metadata=self._telegram_media_metadata(photo))
            image.set_source_resolver(
                lambda photo=photo: self._resolve_telegram_attachment_file_path(photo)
            )
            message.message.append(image)
            self._apply_telegram_caption(message, telegram_message, context)
        elif telegram_message.sticker:
            sticker = telegram_message.sticker
            sticker_attachment = sticker
            if getattr(sticker, "is_animated", False) or getattr(
                sticker, "is_video", False
            ):
                sticker_attachment = getattr(sticker, "thumbnail", None)
            if sticker_attachment is not None:
                image = Comp.Image(file="")
                image.set_source_resolver(
                    lambda sticker=sticker_attachment: (
                        self._resolve_telegram_attachment_file_path(sticker)
                    )
                )
                message.message.append(image)
            if sticker.emoji:
                sticker_text = f"Sticker: {sticker.emoji}"
                message.message_str = sticker_text
                message.message.append(Comp.Plain(sticker_text))
        elif telegram_message.document:
            document = telegram_message.document
            file_name = document.file_name or uuid.uuid4().hex
            if str(
                getattr(document, "mime_type", "")
            ).lower() == "image/gif" or file_name.lower().endswith(".gif"):
                image = Comp.Image(
                    file="",
                    _type="animation",
                    metadata=self._telegram_media_metadata(document),
                )
                image.set_source_resolver(
                    lambda document=document: (
                        self._resolve_telegram_attachment_file_path(document)
                    )
                )
                message.message.append(image)
            else:
                file_component = Comp.File(name=file_name)
                file_component.set_url_resolver(
                    lambda document=document, file_name=file_name: (
                        self._resolve_telegram_document_url(document, file_name)
                    )
                )
                message.message.append(file_component)
            self._apply_telegram_caption(message, telegram_message, context)
        elif telegram_message.video:
            video = Comp.Video(
                file="", metadata=self._telegram_media_metadata(telegram_message.video)
            )
            video.set_source_resolver(
                lambda video=telegram_message.video: (
                    self._resolve_telegram_attachment_file_path(video)
                )
            )
            message.message.append(video)
            self._apply_telegram_caption(message, telegram_message, context)
        elif telegram_message.video_note:
            video_note = telegram_message.video_note
            video = Comp.Video(file="")
            video.set_source_resolver(
                lambda video_note=video_note: (
                    self._resolve_telegram_attachment_file_path(video_note)
                )
            )
            message.message.append(video)
        elif telegram_message.venue:
            venue = telegram_message.venue
            location = getattr(venue, "location", None) or telegram_message.location
            component = _telegram_location_component(
                location,
                title=getattr(venue, "title", None),
                address=getattr(venue, "address", None),
            )
            if component is not None:
                message.message.append(component)
        elif telegram_message.location:
            component = _telegram_location_component(telegram_message.location)
            if component is not None:
                message.message.append(component)
        elif telegram_message.dice:
            dice = telegram_message.dice
            if isinstance(getattr(dice, "emoji", None), str) and isinstance(
                getattr(dice, "value", None), int
            ):
                message.message.append(Comp.Dice())
        return True

    async def convert_message(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        get_reply=True,
    ) -> AstrBotMessage | None:
        """转换 Telegram 的消息对象为 AstrBotMessage 对象。

        @param update: Telegram 的 Update 对象。
        @param context: Telegram 的 Context 对象。
        @param get_reply: 是否获取回复消息。这个参数是为了防止多个回复嵌套。
        """
        telegram_message = _telegram_message(update)
        if telegram_message is None:
            return None

        message = AstrBotMessage()
        chat_id = str(telegram_message.chat.id)
        raw_thread_id = (
            telegram_message.message_thread_id
            if telegram_message.is_topic_message is True
            else None
        )
        message.session_id = chat_id

        # 获得是群聊还是私聊
        if telegram_message.chat.type == ChatType.PRIVATE:
            message.type = MessageType.FRIEND_MESSAGE
            message.session_id = format_telegram_target(
                chat_id, raw_thread_id, telegram_message.business_connection_id
            )
        else:
            message.type = MessageType.GROUP_MESSAGE
            group_id = chat_id
            is_forum = getattr(telegram_message.chat, "is_forum", False) is True
            thread_id = normalize_telegram_thread_id(
                raw_thread_id,
                is_forum=is_forum,
            )
            if thread_id is not None:
                # Telegram Topic Group: include thread id to isolate per-topic sessions.
                group_id += "#" + str(thread_id)
                message.session_id = group_id

            chat_title = getattr(telegram_message.chat, "title", None)
            group_name = chat_title if isinstance(chat_title, str) else None
            topic_name = None
            topic_created = getattr(telegram_message, "forum_topic_created", None)
            topic_edited = getattr(telegram_message, "forum_topic_edited", None)
            discovered_topic_name = getattr(topic_created, "name", None)
            if not isinstance(discovered_topic_name, str):
                discovered_topic_name = getattr(topic_edited, "name", None)
            if not isinstance(discovered_topic_name, str):
                reply_message = telegram_message.reply_to_message
                reply_topic_created = getattr(
                    reply_message, "forum_topic_created", None
                )
                discovered_topic_name = getattr(reply_topic_created, "name", None)

            topic_key = None
            if thread_id is not None:
                topic_key = (chat_id, thread_id)
            elif is_forum:
                topic_key = (chat_id, None)

            if topic_key is not None:
                cached_topic_name = self._forum_topic_names.pop(topic_key, None)
                if (
                    isinstance(discovered_topic_name, str)
                    and discovered_topic_name.strip()
                ):
                    cached_topic_name = discovered_topic_name.strip()
                if cached_topic_name:
                    self._forum_topic_names[topic_key] = cached_topic_name
                    if (
                        len(self._forum_topic_names)
                        > self._FORUM_TOPIC_NAME_CACHE_MAX_SIZE
                    ):
                        oldest_topic_key = next(iter(self._forum_topic_names))
                        del self._forum_topic_names[oldest_topic_key]
                topic_name = cached_topic_name

            if group_name and topic_name:
                group_name = f"{group_name}-{topic_name}"
            message.group = Group(
                group_id=group_id,
                group_name=group_name,
            )
            setattr(message, "_telegram_topic_name", topic_name)
        message.message_id = str(telegram_message.message_id)
        sender_chat = telegram_message.sender_chat
        from_user = telegram_message.from_user
        if sender_chat is not None:
            message.sender = MessageMember(
                str(sender_chat.id),
                sender_chat.title or sender_chat.username or "Unknown",
            )
        elif from_user is not None:
            message.sender = MessageMember(
                str(from_user.id), from_user.username or from_user.full_name
            )
        else:
            logger.warning("[Telegram] Received a message without a sender.")
            return None
        message.self_id = str(context.bot.id)
        message.raw_message = update
        message.message_str = ""
        message.message = []

        if (
            get_reply
            and telegram_message.reply_to_message
            and not (
                telegram_message.is_topic_message
                and telegram_message.message_thread_id
                == telegram_message.reply_to_message.message_id
            )
        ):
            # 获取回复消息
            reply_update = Update(
                update_id=1,
                message=telegram_message.reply_to_message,
            )
            reply_abm = await self.convert_message(reply_update, context, False)

            if reply_abm:
                quote_text = getattr(telegram_message.quote, "text", None)
                reply_chain = reply_abm.message
                reply_message_str = reply_abm.message_str
                if isinstance(quote_text, str) and quote_text:
                    quote_text = self._apply_quote_hidden_links(
                        telegram_message, quote_text
                    )
                    reply_chain = [Comp.Plain(quote_text)]
                    reply_message_str = quote_text
                message.message.append(
                    Comp.Reply(
                        id=reply_abm.message_id,
                        chain=reply_chain,
                        sender_id=reply_abm.sender.user_id,
                        sender_nickname=reply_abm.sender.nickname,
                        time=reply_abm.timestamp,
                        message_str=reply_message_str,
                        text=reply_message_str,
                        qq=reply_abm.sender.user_id,
                    ),
                )

        if not await self._populate_telegram_message_content(update, context, message):
            return None

        return message

    @staticmethod
    async def _resolve_telegram_document_url(
        document,
        file_name: str,
    ) -> tuple[str | None, str | None]:
        fetched = await document.get_file()
        file_path = getattr(fetched, "file_path", None)
        if not file_path:
            logger.warning(
                "Telegram document file_path is None, cannot resolve the file %s.",
                file_name,
            )
            return None, file_name
        return str(file_path), file_name

    async def handle_media_group_message(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ):
        """Handle messages that are part of a media group (album).

        Caches incoming messages and schedules delayed processing to collect all
        media items before sending to the pipeline. Uses debounce mechanism with
        a hard cap (max_wait) to prevent indefinite delay.
        """
        telegram_message = _telegram_message(update)
        if telegram_message is None:
            return

        media_group_id = telegram_message.media_group_id
        if not media_group_id:
            return

        target = format_telegram_target(
            telegram_message.chat.id,
            telegram_message.message_thread_id
            if telegram_message.is_topic_message is True
            else None,
            telegram_message.business_connection_id,
        )
        cache_key = f"{target}:{media_group_id}"
        if not self._accept_media_groups:
            return

        loop = asyncio.get_running_loop()
        now = loop.time()
        entry = self.media_group_cache.get(cache_key)
        if entry is None:
            if len(self._media_group_tasks) >= self._MEDIA_GROUP_MAX_ACTIVE:
                logger.warning("Telegram media group capacity reached; dropping album")
                return
            entry = {
                "created_at": now,
                "deadline": now + self.media_group_max_wait,
                "items": [],
                "message_ids": set(),
                "event": asyncio.Event(),
                "processing": False,
            }
            self.media_group_cache[cache_key] = entry
            task = asyncio.create_task(
                self._wait_for_media_group(cache_key, media_group_id, entry),
                name=f"telegram-media-group-{media_group_id}",
            )
            self._media_group_tasks[cache_key] = task
            logger.debug("Created Telegram media group cache: %s", media_group_id)

        if entry["processing"]:
            return

        message_id = telegram_message.message_id
        message_ids: set[int | None] = entry["message_ids"]
        if message_id in message_ids:
            return
        if len(entry["items"]) >= self._MEDIA_GROUP_MAX_ITEMS:
            logger.warning("Telegram media group item capacity reached; dropping item")
            return

        message_ids.add(message_id)
        entry["items"].append((update, context))
        logger.debug(
            f"Add message to media group {media_group_id}, "
            f"currently has {len(entry['items'])} items.",
        )

        entry["deadline"] = min(
            now + self.media_group_timeout,
            entry["created_at"] + self.media_group_max_wait,
        )
        entry["event"].set()

    async def _wait_for_media_group(
        self, cache_key: str, media_group_id: str, entry: dict
    ) -> None:
        try:
            while True:
                remaining = entry["deadline"] - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                event: asyncio.Event = entry["event"]
                event.clear()
                try:
                    await asyncio.wait_for(event.wait(), timeout=remaining)
                except TimeoutError:
                    break

            entry["processing"] = True
            await asyncio.wait_for(
                self._process_media_group_entry(media_group_id, entry),
                timeout=self._MEDIA_GROUP_PROCESS_TIMEOUT,
            )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            logger.warning("Telegram media group processing timed out")
        except Exception:
            logger.exception("Failed to process Telegram media group")
        finally:
            if self.media_group_cache.get(cache_key) is entry:
                self.media_group_cache.pop(cache_key, None)
            if self._media_group_tasks.get(cache_key) is asyncio.current_task():
                self._media_group_tasks.pop(cache_key, None)

    async def _cleanup_media_groups(self) -> None:
        self._accept_media_groups = False
        tasks = list(self._media_group_tasks.values())
        current_task = asyncio.current_task()
        for task in tasks:
            if task is not current_task:
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.media_group_cache.clear()
        self._media_group_tasks.clear()

    async def _process_media_group_entry(
        self, media_group_id: str, entry: dict
    ) -> None:
        updates_and_contexts = entry["items"]
        if not updates_and_contexts:
            logger.warning(f"Media group {media_group_id} is empty")
            return

        logger.info(
            f"Processing media group {media_group_id}, total {len(updates_and_contexts)} items"
        )

        try:
            # Use the first update to create the base message (with reply, caption, etc.)
            first_update, first_context = updates_and_contexts[0]
            abm = await self.convert_message(first_update, first_context)

            if not abm:
                logger.warning(
                    f"Failed to convert the first message of media group {media_group_id}"
                )
                return

            album_text = [abm.message_str] if abm.message_str else []

            # Add additional media from remaining updates by reusing convert_message
            for update, context in updates_and_contexts[1:]:
                # Convert the message but skip reply chains (get_reply=False)
                extra = await self.convert_message(update, context, get_reply=False)
                if not extra:
                    continue

                # Merge only the message components (keep base session/meta from first)
                abm.message.extend(extra.message)
                if extra.message_str:
                    album_text.append(extra.message_str)
                logger.debug(
                    f"Added {len(extra.message)} components to media group {media_group_id}"
                )

            abm.message_str = "\n".join(album_text)
            # Process the merged message
            await self.handle_msg(abm)
        except Exception:
            logger.error(
                f"Failed to process media group {media_group_id}", exc_info=True
            )

    def create_event(self, message: AstrBotMessage) -> TelegramPlatformEvent:
        """Creates a Telegram message event.

        Args:
            message: AstrBot message object to wrap.

        Returns:
            Created Telegram message event.
        """
        event = TelegramPlatformEvent(
            message_str=message.message_str,
            message_obj=message,
            platform_meta=self.meta(),
            session_id=message.session_id,
            client=self.client,
            limiter=getattr(self, "_delivery_limiter", None),
        )
        if not event.is_private_chat():
            event.set_platform_member_role("unknown", source="adapter")
        return event

    async def handle_msg(self, message: AstrBotMessage) -> None:
        event = self.create_event(message)
        if not event.is_private_chat():
            target = _telegram_member_target(getattr(message, "raw_message", None))
            if target is not None:
                role = await self._resolve_member_role(*target)
                event.set_platform_member_role(
                    role,
                    source="adapter",
                    ttl_seconds=int(self._MEMBER_ROLE_TTL_SECONDS),
                )
        self.commit_event(event)

    async def _resolve_member_role(self, chat_id: int, user_id: int) -> str:
        cache = getattr(self, "_member_roles", None)
        if cache is None:
            cache = OrderedDict()
            self._member_roles = cache
        key = (chat_id, user_id)
        now = time.monotonic()
        cached = cache.get(key)
        if cached is not None:
            expires_at, role = cached
            if expires_at > now:
                cache.move_to_end(key)
                return role
            cache.pop(key, None)
        try:
            member = await self.client.get_chat_member(
                chat_id=chat_id,
                user_id=user_id,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug(
                "[Telegram] get_chat_member failed for chat %s: %s",
                chat_id,
                safe_error("", exc),
            )
            return "unknown"
        role = _telegram_member_role(getattr(member, "status", None))
        cache[key] = (now + self._MEMBER_ROLE_TTL_SECONDS, role)
        cache.move_to_end(key)
        while len(cache) > self._MEMBER_ROLE_CACHE_MAX_SIZE:
            cache.popitem(last=False)
        return role

    async def terminate(self) -> None:
        try:
            self._terminating = True
            self._stop_event.set()
            await self._shutdown_application()

            logger.info("Telegram adapter has been closed.")
        except Exception as e:
            logger.error(f"Error occurred while closing Telegram adapter: {e}")
