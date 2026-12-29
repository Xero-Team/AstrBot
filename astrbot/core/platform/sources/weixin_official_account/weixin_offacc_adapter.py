import asyncio
import os
import time
from collections.abc import Callable, Coroutine
from typing import Any, cast, override

from requests import Response
from wechatpy import WeChatClient, create_reply, parse_message
from wechatpy.crypto import WeChatCrypto
from wechatpy.exceptions import InvalidSignatureException
from wechatpy.messages import BaseMessage, ImageMessage, TextMessage, VoiceMessage
from wechatpy.utils import check_signature

from astrbot import logger
from astrbot.core.message.components import Image, Plain, Record
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform import (
    AstrBotMessage,
    MessageMember,
    MessageType,
    Platform,
    PlatformMetadata,
)
from astrbot.core.platform.astr_message_event import MessageSession
from astrbot.core.platform.register import register_platform_adapter
from astrbot.core.platform.webhook_server import FastAPIWebhookServer
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.media_utils import MediaResolver
from astrbot.core.utils.webhook_utils import log_webhook_info

from .weixin_offacc_event import WeixinOfficialAccountPlatformEvent


def _task_exception(task: asyncio.Task | None) -> BaseException | None:
    if task is None or not task.done() or task.cancelled():
        return None
    return task.exception()


class _CallbackOutcome:
    """Diagnostic label recorded while handling one WeChat callback."""

    def __init__(self) -> None:
        self.kind = "success"


class WeixinOfficialAccountServer:
    def __init__(
        self,
        event_queue: asyncio.Queue,
        config: dict,
        user_buffer: dict[Any, dict[str, Any]],
    ) -> None:
        self.server = FastAPIWebhookServer("weixin-official-account-webhook")
        self.port = int(cast(int | str, config.get("port")))
        self.callback_server_host = config.get("callback_server_host", "127.0.0.1")
        self.token = config.get("token")
        self.encoding_aes_key = config.get("encoding_aes_key")
        self.appid = config.get("appid")
        self.server.add_url_rule(
            "/callback/command",
            view_func=self.verify,
            methods=["GET"],
        )
        self.server.add_url_rule(
            "/callback/command",
            view_func=self.callback_command,
            methods=["POST"],
        )
        self.crypto = WeChatCrypto(self.token, self.encoding_aes_key, self.appid)

        self.event_queue = event_queue

        self.callback: (
            Callable[[BaseMessage], Coroutine[Any, Any, str | None]] | None
        ) = None
        self.shutdown_event = asyncio.Event()

        self._wx_msg_time_out = 4.0  # 微信服务器要求 5 秒内回复
        self._slow_callback_log_threshold = 0.5
        self.user_buffer: dict[str, dict[str, Any]] = user_buffer  # from_user -> state
        self.active_send_mode = False  # 是否启用主动发送模式，启用后 callback 将直接返回回复内容，无需等待微信回调

    async def verify(self, request):
        """内部服务器的 GET 验证入口"""
        return await self.handle_verify(request)

    async def handle_verify(self, request) -> str:
        """处理验证请求，可被统一 webhook 入口复用

        Args:
            request: FastAPI webhook request 对象

        Returns:
            验证响应
        """
        logger.info(f"验证请求有效性: {request.args}")

        args = request.args
        if not args.get("signature", None):
            logger.error("未知的响应，请检查回调地址是否填写正确。")
            return "err"
        try:
            check_signature(
                self.token,
                args.get("signature"),
                args.get("timestamp"),
                args.get("nonce"),
            )
            logger.info("验证请求有效性成功。")
            return args.get("echostr", "empty")
        except InvalidSignatureException:
            logger.error("验证请求有效性失败，签名异常，请检查配置。")
            return "err"

    async def callback_command(self, request):
        """内部服务器的 POST 回调入口"""
        return await self.handle_callback(request)

    def _maybe_encrypt(self, xml: str, nonce: str | None, timestamp: str | None) -> str:
        if xml and "<Encrypt>" not in xml and nonce and timestamp:
            return self.crypto.encrypt_message(xml, nonce, timestamp)
        return xml or "success"

    def _preview(self, msg: BaseMessage, limit: int = 24) -> str:
        """生成消息预览文本，供占位符使用"""
        if isinstance(msg, TextMessage):
            t = cast(str, msg.content).strip()
            return (t[:limit] + "...") if len(t) > limit else (t or "空消息")
        if isinstance(msg, ImageMessage):
            return "图片"
        if isinstance(msg, VoiceMessage):
            return "语音"
        return getattr(msg, "type", "未知消息")

    def _reply_text(
        self,
        msg: BaseMessage,
        nonce: str | None,
        timestamp: str | None,
        text: str,
    ) -> str:
        """Create and encrypt a passive text reply."""
        reply_obj = create_reply(text, msg)
        reply_xml = reply_obj if isinstance(reply_obj, str) else str(reply_obj)
        return self._maybe_encrypt(reply_xml, nonce, timestamp)

    def _reply_cached(
        self,
        msg: BaseMessage,
        nonce: str | None,
        timestamp: str | None,
        cached: Any,
        *,
        partial: bool,
    ) -> str:
        """Create and encrypt a reply from a buffered callback result."""
        if isinstance(cached, dict) and "xml" in cached:
            # Media replies are already complete XML documents and
            # cannot be wrapped as text or extended with a hint.
            return self._maybe_encrypt(str(cached.get("xml", "")), nonce, timestamp)
        text = str(cached)
        if partial:
            text += "\n【后续消息还在缓冲中，回复任意文字继续获取】"
        return self._reply_text(msg, nonce, timestamp, text)

    async def _handle_buffered_state(
        self,
        state: dict[str, Any],
        msg: BaseMessage,
        from_user: str,
        msg_id: str,
        has_stable_msg_id: bool,
        nonce: str | None,
        timestamp: str | None,
        outcome: _CallbackOutcome,
    ) -> str | None:
        """Handle a callback whose sender already has buffered state.

        Args:
            state: Buffered per-user task and reply state.
            msg: Parsed WeChat message.
            from_user: Sender identifier.
            msg_id: WeChat message identifier.
            has_stable_msg_id: Whether ``msg_id`` can identify a retry.
            nonce: Callback nonce for reply encryption.
            timestamp: Callback timestamp for reply encryption.
            outcome: Diagnostic label holder updated for slow-callback logs.

        Returns:
            The callback response, or ``None`` to start a new trigger.
        """
        logger.debug(f"用户消息缓冲状态: user={from_user} state={state}")
        cached = state.get("cached_xml")
        # Send one cached reply per callback and keep the finished
        # state so a WeChat retry with the same MsgId is a no-op.
        if cached and len(cached) > 0:
            logger.info(f"wx buffer hit on trigger: user={from_user}")
            cached_reply = cached.pop(0)
            if len(cached) == 0:
                outcome.kind = "cached-final"
                return self._reply_cached(
                    msg, nonce, timestamp, cached_reply, partial=False
                )
            outcome.kind = "cached-partial"
            return self._reply_cached(msg, nonce, timestamp, cached_reply, partial=True)

        task: asyncio.Task | None = cast(
            asyncio.Task | None,
            state.get("task"),
        )
        if task and task.done():
            error = _task_exception(task)
            same_message = has_stable_msg_id and (state.get("msg_id") == msg_id)
            if error is not None and same_message:
                logger.error(
                    "wx task failed without a passive reply",
                    exc_info=error,
                )
                outcome.kind = "stale-task-error"
                return self._reply_text(
                    msg, nonce, timestamp, "处理消息失败，请稍后再试。"
                )
            if error is None and same_message:
                logger.info(
                    "wx task finished without a passive reply; ignoring the "
                    "same-message retry: user=%s msg_id=%s",
                    from_user,
                    msg_id,
                )
                outcome.kind = "stale-task-retry"
                return "success"
            self.user_buffer.pop(from_user, None)
            if error is not None:
                logger.error(
                    "wx previous task failed; starting a new trigger",
                    exc_info=error,
                )
            else:
                logger.info(
                    "wx task finished without a passive reply; starting a new trigger"
                )
            # Fall through to the new-trigger path.
            return None

        placeholder = (
            f"【正在思考'{state.get('preview', '...')}'中，已思考"
            f"{int(time.monotonic() - state.get('started_at', time.monotonic()))}s，回复任意文字尝试获取回复】"
        )

        # same msgid => WeChat retry: wait a little; new msgid => user trigger: just placeholder
        if task and has_stable_msg_id and state.get("msg_id") == msg_id:
            done, _ = await asyncio.wait(
                {task},
                timeout=self._wx_msg_time_out,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if done:
                try:
                    cached = state.get("cached_xml")
                    # Send one cached reply per callback and keep the finished
                    # state so a WeChat retry with the same MsgId is a no-op.
                    if cached and len(cached) > 0:
                        logger.info(f"wx buffer hit on retry window: user={from_user}")
                        cached_reply = cached.pop(0)
                        if len(cached) == 0:
                            logger.debug(
                                f"wx finished message sending in passive window: user={from_user} msg_id={msg_id} "
                            )
                            outcome.kind = "retry-window-final"
                            return self._reply_cached(
                                msg, nonce, timestamp, cached_reply, partial=False
                            )
                        logger.debug(
                            f"wx finished message sending in passive window but not final: user={from_user} msg_id={msg_id} "
                        )
                        outcome.kind = "retry-window-partial"
                        return self._reply_cached(
                            msg, nonce, timestamp, cached_reply, partial=True
                        )
                    error = _task_exception(task)
                    if error is not None:
                        logger.error(
                            "wx task failed in passive window",
                            exc_info=error,
                        )
                        outcome.kind = "retry-window-error"
                        return self._reply_text(
                            msg, nonce, timestamp, "处理消息失败，请稍后再试。"
                        )
                    logger.info(
                        f"wx finished in window without a passive reply; keeping state for retries: user={from_user} msg_id={msg_id} "
                    )
                    outcome.kind = "retry-window-empty"
                    return "success"
                except Exception:
                    logger.critical(
                        "wx task failed in passive window",
                        exc_info=True,
                    )
                    self.user_buffer.pop(from_user, None)
                    outcome.kind = "retry-window-error"
                    return self._reply_text(
                        msg, nonce, timestamp, "处理消息失败，请稍后再试。"
                    )

            logger.info(f"wx passive window timeout: user={from_user} msg_id={msg_id}")
            outcome.kind = "retry-window-timeout"
            return self._reply_text(msg, nonce, timestamp, placeholder)

        logger.debug(f"wx trigger while thinking: user={from_user}")
        outcome.kind = "thinking-placeholder"
        return self._reply_text(msg, nonce, timestamp, placeholder)

    async def _start_new_trigger(
        self,
        msg: BaseMessage,
        from_user: str,
        msg_id: str,
        nonce: str | None,
        timestamp: str | None,
        outcome: _CallbackOutcome,
    ) -> str:
        """Create a callback task for a sender without buffered state.

        Args:
            msg: Parsed WeChat message.
            from_user: Sender identifier.
            msg_id: WeChat message identifier.
            nonce: Callback nonce for reply encryption.
            timestamp: Callback timestamp for reply encryption.
            outcome: Diagnostic label holder updated for slow-callback logs.

        Returns:
            The callback response.
        """
        logger.debug(f"wx new trigger: user={from_user} msg_id={msg_id}")
        preview = self._preview(msg)
        placeholder = f"【正在思考'{preview}'中，已思考0s，回复任意文字尝试获取回复】"
        logger.info(
            f"wx start task: user={from_user} msg_id={msg_id} preview={preview}"
        )

        self.user_buffer[from_user] = state = {
            "msg_id": msg_id,
            "preview": preview,
            "task": None,  # set later after task created
            "cached_xml": [],  # for passive reply
            "started_at": time.monotonic(),
        }
        callback = cast(
            Callable[[BaseMessage], Coroutine[Any, Any, str | None]],
            self.callback,
        )
        self.user_buffer[from_user]["task"] = task = asyncio.create_task(callback(msg))

        # immediate return if done
        done, _ = await asyncio.wait(
            {task},
            timeout=self._wx_msg_time_out,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if done:
            try:
                cached = state.get("cached_xml", None)
                # Send one cached reply per callback and keep the finished
                # state so a WeChat retry with the same MsgId is a no-op.
                if cached and len(cached) > 0:
                    logger.info(f"wx buffer hit immediately: user={from_user}")
                    cached_reply = cached.pop(0)
                    if len(cached) == 0:
                        outcome.kind = "first-window-final"
                        return self._reply_cached(
                            msg, nonce, timestamp, cached_reply, partial=False
                        )
                    outcome.kind = "first-window-partial"
                    return self._reply_cached(
                        msg, nonce, timestamp, cached_reply, partial=True
                    )
                error = _task_exception(task)
                if error is not None:
                    logger.error(
                        "wx task failed in first window",
                        exc_info=error,
                    )
                    outcome.kind = "first-window-error"
                    return self._reply_text(
                        msg, nonce, timestamp, "处理消息失败，请稍后再试。"
                    )
                logger.info(
                    f"wx finished in first window without a passive reply; keeping state for retries: user={from_user} msg_id={msg_id} "
                )
                outcome.kind = "first-window-empty"
                return "success"
            except Exception:
                logger.critical("wx task failed in first window", exc_info=True)
                self.user_buffer.pop(from_user, None)
                outcome.kind = "first-window-error"
                return self._reply_text(
                    msg, nonce, timestamp, "处理消息失败，请稍后再试。"
                )

        logger.info(f"wx first window timeout: user={from_user} msg_id={msg_id}")
        outcome.kind = "first-window-timeout"
        return self._reply_text(msg, nonce, timestamp, placeholder)

    async def handle_callback(self, request) -> str:
        """处理回调请求，可被统一 webhook 入口复用

        Args:
            request: FastAPI webhook request 对象

        Returns:
            响应内容
        """
        data = await request.get_data()
        msg_signature = request.args.get("msg_signature")
        timestamp = request.args.get("timestamp")
        nonce = request.args.get("nonce")
        try:
            xml = self.crypto.decrypt_message(data, msg_signature, timestamp, nonce)
        except InvalidSignatureException:
            logger.error("解密失败，签名异常，请检查配置。")
            raise

        msg = parse_message(xml)
        if not msg:
            logger.error("解析失败。msg为None。")
            raise ValueError("Failed to parse WeChat message")
        logger.info(f"解析成功: {msg}")

        if not self.callback:
            return "success"

        callback_started_at = time.monotonic()
        from_user = str(getattr(msg, "source", ""))
        msg_id = str(cast(str | int, getattr(msg, "id", "")))
        # WeChat events carry no MsgId, and wechatpy defaults it to "0".
        # Only a real MsgId identifies a retry; otherwise every later event
        # from the same user would look like a duplicate of the previous one.
        has_stable_msg_id = bool(msg_id) and msg_id != "0"
        outcome = _CallbackOutcome()

        try:
            # by pass passive reply logic and return active reply directly.
            if self.active_send_mode:
                result_xml = await self.callback(msg)
                if not result_xml:
                    outcome.kind = "active-send-empty"
                    return "success"
                if isinstance(result_xml, str):
                    outcome.kind = "active-send-response"
                    return result_xml

            state = self.user_buffer.get(from_user)
            if state:
                buffered = await self._handle_buffered_state(
                    state,
                    msg,
                    from_user,
                    msg_id,
                    has_stable_msg_id,
                    nonce,
                    timestamp,
                    outcome,
                )
                if buffered is not None:
                    return buffered

            return await self._start_new_trigger(
                msg, from_user, msg_id, nonce, timestamp, outcome
            )
        finally:
            elapsed = time.monotonic() - callback_started_at
            if elapsed >= self._slow_callback_log_threshold:
                logger.info(
                    "wx callback handled in %.2fs: user=%s msg_id=%s mode=%s active_send_mode=%s",
                    elapsed,
                    from_user,
                    msg_id,
                    outcome.kind,
                    self.active_send_mode,
                )

    async def start_polling(self) -> None:
        logger.info(
            f"将在 {self.callback_server_host}:{self.port} 端口启动 微信公众平台 适配器。",
        )
        await self.server.run_task(
            host=self.callback_server_host,
            port=self.port,
            shutdown_trigger=self.shutdown_trigger,
        )

    async def shutdown_trigger(self) -> None:
        await self.shutdown_event.wait()


@register_platform_adapter(
    "weixin_official_account", "微信公众平台 适配器", support_streaming_message=False
)
class WeixinOfficialAccountPlatformAdapter(Platform):
    def __init__(
        self,
        platform_config: dict,
        platform_settings: dict,
        event_queue: asyncio.Queue,
    ) -> None:
        super().__init__(platform_config, event_queue)
        self.settingss = platform_settings
        self.api_base_url = platform_config.get(
            "api_base_url",
            "https://api.weixin.qq.com/cgi-bin/",
        )
        self.active_send_mode = self.config.get("active_send_mode", False)
        self.unified_webhook_mode = platform_config.get("unified_webhook_mode", False)

        if not self.api_base_url:
            self.api_base_url = "https://api.weixin.qq.com/cgi-bin/"

        self.api_base_url = self.api_base_url.removesuffix("/")
        if not self.api_base_url.endswith("/cgi-bin"):
            self.api_base_url += "/cgi-bin"

        if not self.api_base_url.endswith("/"):
            self.api_base_url += "/"

        self.user_buffer: dict[str, dict[str, Any]] = {}  # from_user -> state
        self.server = WeixinOfficialAccountServer(
            self._event_queue, self.config, self.user_buffer
        )

        self.client = WeChatClient(
            self.config["appid"].strip(),
            self.config["secret"].strip(),
        )

        self.client.__setattr__("API_BASE_URL", self.api_base_url)

        # 微信公众号必须 5 秒内进行回复，否则会重试 3 次，我们需要对其进行消息排重
        # msgid -> Future
        self.wexin_event_workers: dict[str, asyncio.Future] = {}

        async def callback(msg: BaseMessage):
            try:
                if self.active_send_mode:
                    await self.convert_message(msg, None)
                    return None

                msg_id = str(cast(str | int, msg.id))
                future = self.wexin_event_workers.get(msg_id)
                if future:
                    logger.debug(f"duplicate message id checked: {msg.id}")
                else:
                    future = asyncio.get_running_loop().create_future()
                    self.wexin_event_workers[msg_id] = future
                    await self.convert_message(msg, future)
                # I love shield so much!
                result = await asyncio.wait_for(
                    asyncio.shield(future),
                    180,
                )  # wait for 180s
                logger.debug(f"Got future result: {result}")
                return result
            except TimeoutError:
                logger.info(f"callback 处理消息超时: message_id={msg.id}")
                return create_reply("处理消息超时，请稍后再试。", msg)
            except Exception as e:
                logger.error(f"转换消息时出现异常: {e}")
            finally:
                self.wexin_event_workers.pop(str(cast(str | int, msg.id)), None)

        self.server.callback = callback
        self.server.active_send_mode = self.active_send_mode

    @override
    async def send_by_session(
        self,
        session: MessageSession,
        message_chain: MessageChain,
    ) -> None:
        raise Exception("微信公众号不支持发送主动消息")

    @override
    def meta(self) -> PlatformMetadata:
        return PlatformMetadata(
            "weixin_official_account",
            "微信公众平台 适配器",
            id=self.config.get("id", "weixin_official_account"),
            support_streaming_message=False,
            support_proactive_message=True,
        )

    @override
    async def run(self) -> None:
        # 如果启用统一 webhook 模式，则不启动独立服务器
        webhook_uuid = self.config.get("webhook_uuid")
        if self.unified_webhook_mode and webhook_uuid:
            log_webhook_info(f"{self.meta().id}(微信公众平台)", webhook_uuid)
            # 保持运行状态，等待 shutdown
            await self.server.shutdown_event.wait()
        else:
            await self.server.start_polling()

    async def webhook_callback(self, request: Any) -> Any:
        """统一 Webhook 回调入口"""
        # 根据请求方法分发到不同的处理函数
        if request.method == "GET":
            return await self.server.handle_verify(request)
        else:
            return await self.server.handle_callback(request)

    async def convert_message(
        self,
        msg,
        future: asyncio.Future | None = None,
    ) -> AstrBotMessage | None:
        abm = AstrBotMessage()
        setattr(abm, "temporary_file_paths", [])
        if isinstance(msg, TextMessage):
            abm.message_str = cast(str, msg.content)
            abm.self_id = str(msg.target)
            abm.message = [Plain(cast(str, msg.content))]
            abm.type = MessageType.FRIEND_MESSAGE
            abm.sender = MessageMember(
                cast(str, msg.source),
                cast(str, msg.source),
            )
            abm.message_id = str(cast(str | int, msg.id))
            abm.timestamp = cast(int, msg.time)
            abm.session_id = abm.sender.user_id
        elif msg.type == "image":
            assert isinstance(msg, ImageMessage)
            abm.message_str = "[图片]"
            abm.self_id = str(msg.target)
            abm.message = [Image(file=cast(str, msg.image), url=cast(str, msg.image))]
            abm.type = MessageType.FRIEND_MESSAGE
            abm.sender = MessageMember(
                cast(str, msg.source),
                cast(str, msg.source),
            )
            abm.message_id = str(cast(str | int, msg.id))
            abm.timestamp = cast(int, msg.time)
            abm.session_id = abm.sender.user_id
        elif msg.type == "voice":
            assert isinstance(msg, VoiceMessage)

            abm.message_str = ""
            abm.self_id = str(msg.target)
            record = Record(file="")

            async def _resolve_voice_file() -> str | None:
                resp: Response = await asyncio.get_running_loop().run_in_executor(
                    None,
                    self.client.media.download,
                    msg.media_id,
                )
                temp_dir = get_astrbot_temp_path()
                path = os.path.join(temp_dir, f"weixin_offacc_{msg.media_id}.amr")
                with open(path, "wb") as f:
                    f.write(resp.content)
                cast(list[str], getattr(abm, "temporary_file_paths", [])).append(path)

                try:
                    path_wav = await MediaResolver(
                        path,
                        media_type="audio",
                        default_suffix=".wav",
                    ).to_path(target_format="wav")
                except Exception as e:
                    logger.error(
                        f"转换音频失败: {e}。如果没有安装 ffmpeg 请先安装。",
                    )
                    return path

                cast(list[str], getattr(abm, "temporary_file_paths", [])).append(
                    path_wav
                )
                return path_wav

            record.set_source_resolver(_resolve_voice_file)
            abm.message = [record]
            abm.type = MessageType.FRIEND_MESSAGE
            abm.sender = MessageMember(
                cast(str, msg.source),
                cast(str, msg.source),
            )
            abm.message_id = str(cast(str | int, msg.id))
            abm.timestamp = cast(int, msg.time)
            abm.session_id = abm.sender.user_id
        else:
            logger.warning(f"暂未实现的事件: {msg.type}")
            if future:
                future.set_result(None)
            return
        # 很不优雅 :(
        abm.raw_message = {
            "message": msg,
            "future": future,
            "active_send_mode": self.active_send_mode,
        }
        logger.info(f"abm: {abm}")
        await self.handle_msg(abm)

    def create_event(
        self, message: AstrBotMessage
    ) -> WeixinOfficialAccountPlatformEvent:
        """Creates a Weixin Official Account message event.

        Args:
            message: AstrBot message object to wrap.

        Returns:
            Created Weixin Official Account message event.

        Raises:
            ValueError: If the message output buffer cannot be resolved.
        """
        sender_id = getattr(getattr(message, "sender", None), "user_id", "")
        buffer = self.user_buffer.get(sender_id, None)
        if buffer is None and self.active_send_mode:
            # Active sending bypasses the passive reply cache entirely. Use an
            # isolated buffer so the event still reaches the pipeline.
            buffer = {}
        if buffer is None:
            raise ValueError(
                "User message buffer not found: "
                f"user={sender_id} message_id={message.message_id}"
            )
        return WeixinOfficialAccountPlatformEvent(
            message_str=message.message_str,
            message_obj=message,
            platform_meta=self.meta(),
            session_id=message.session_id,
            client=self.client,
            message_out=buffer,
        )

    async def handle_msg(self, message: AstrBotMessage) -> None:
        try:
            self.commit_event(self.create_event(message))
        except ValueError as e:
            logger.critical("%s", e)

    async def terminate(self) -> None:
        self.server.shutdown_event.set()
        try:
            await self.server.server.shutdown()
        except Exception:
            # Shutdown errors must not block adapter teardown.
            logger.debug("Webhook server shutdown failed", exc_info=True)
        logger.info("微信公众平台 适配器已被关闭")
