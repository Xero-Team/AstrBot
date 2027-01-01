import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast, override
from urllib.parse import unquote

from fastapi.responses import Response as FastAPIResponse
from requests import Response
from wechatpy.enterprise import WeChatClient, parse_message
from wechatpy.enterprise.crypto import WeChatCrypto
from wechatpy.enterprise.messages import ImageMessage, TextMessage, VoiceMessage
from wechatpy.exceptions import InvalidSignatureException
from wechatpy.messages import BaseMessage

from astrbot import logger
from astrbot.core.message.components import (
    ButtonInteraction,
    File,
    Image,
    Plain,
    Record,
)
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform import (
    AstrBotMessage,
    MessageMember,
    MessageType,
    Platform,
    PlatformMetadata,
)
from astrbot.core.platform.astr_message_event import MessageSession
from astrbot.core.platform.button_interaction import decode_button_callback
from astrbot.core.platform.message_protocol import MessageDeliveryCapabilities
from astrbot.core.platform.register import register_platform_adapter
from astrbot.core.platform.send_result import PlatformSendResult
from astrbot.core.platform.webhook_server import FastAPIWebhookServer
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.utils.media_utils import (
    MEDIA_MIME_EXTENSIONS,
    detect_image_mime_type_async,
)
from astrbot.core.utils.webhook_utils import log_webhook_info

from .wecom_event import WecomPlatformEvent
from .wecom_kf import WeChatKF
from .wecom_kf_message import WeChatKFMessage


def _extract_wecom_media_filename(disposition: str | None) -> str | None:
    if not disposition:
        return None

    fallback_filename: str | None = None
    for part in disposition.split(";"):
        token = part.strip()
        token_lower = token.lower()
        if token_lower.startswith("filename*="):
            value = token.split("=", 1)[1].strip().strip('"')
            if value.lower().startswith("utf-8''"):
                value = value[7:]
            filename = Path(unquote(value).replace("\\", "/")).name
            return filename or None
        if token_lower.startswith("filename="):
            value = token.split("=", 1)[1].strip().strip('"')
            filename = Path(value.replace("\\", "/")).name
            fallback_filename = filename or None

    return fallback_filename


class WecomServer:
    def __init__(self, event_queue: asyncio.Queue, config: dict) -> None:
        self.server = FastAPIWebhookServer("wecom-webhook")
        self.port = int(cast(str, config.get("port")))
        self.callback_server_host = config.get("callback_server_host", "127.0.0.1")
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
        self.event_queue = event_queue

        self.crypto = WeChatCrypto(
            config["token"].strip(),
            config["encoding_aes_key"].strip(),
            config["corpid"].strip(),
        )

        self.callback: Callable[[BaseMessage], Awaitable[None]] | None = None
        self.shutdown_event = asyncio.Event()
        self._callback_tasks: set[asyncio.Task[None]] = set()

    async def verify(self, request):
        """内部服务器的 GET 验证入口"""
        return await self.handle_verify(request)

    async def handle_verify(self, request) -> FastAPIResponse:
        """处理验证请求，可被统一 webhook 入口复用

        Args:
            request: FastAPI webhook request 对象

        Returns:
            验证响应
        """
        logger.info(f"验证请求有效性: {request.args}")
        args = request.args
        try:
            echo_str = self.crypto.check_signature(
                args.get("msg_signature"),
                args.get("timestamp"),
                args.get("nonce"),
                args.get("echostr"),
            )
            logger.info("验证请求有效性成功。")
            return FastAPIResponse(content=echo_str, media_type="text/plain")
        except InvalidSignatureException:
            logger.error("验证请求有效性失败，签名异常，请检查配置。")
            raise

    async def callback_command(self, request):
        """内部服务器的 POST 回调入口"""
        return await self.handle_callback(request)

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
        else:
            msg = cast(BaseMessage, parse_message(xml))
            logger.debug("解析成功: type=%s", msg.type)

            if self.callback:
                self._start_callback_task(self.callback(msg))

        return "success"

    async def start_polling(self) -> None:
        logger.info(
            f"将在 {self.callback_server_host}:{self.port} 端口启动 企业微信 适配器。",
        )
        await self.server.run_task(
            host=self.callback_server_host,
            port=self.port,
            shutdown_trigger=self.shutdown_trigger,
        )

    async def shutdown_trigger(self) -> None:
        await self.shutdown_event.wait()

    def _start_callback_task(self, coro: Awaitable[None]) -> None:
        async def _run_callback_task() -> None:
            await coro

        task = asyncio.create_task(_run_callback_task(), name="wecom:webhook-callback")
        self._callback_tasks.add(task)
        task.add_done_callback(self._on_callback_task_done)

    def _on_callback_task_done(self, task: asyncio.Task[None]) -> None:
        self._callback_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("企业微信 webhook 回调任务失败: %s", exc, exc_info=exc)


def _wecom_message_send_time(item: dict) -> int:
    try:
        return int(item.get("send_time", 0))
    except OverflowError, TypeError, ValueError:
        return 0


def _wecom_event_since(item: dict) -> int:
    """Return the lower bound for the first kefu sync pull."""
    try:
        create_time = int(item.get("CreateTime", 0))
    except OverflowError, TypeError, ValueError:
        create_time = 0
    if create_time <= 0:
        # A callback token is valid for ten minutes; bound replay when the
        # event omits CreateTime.
        return int(time.time()) - 600
    return create_time - 60


@register_platform_adapter("wecom", "wecom 适配器", support_streaming_message=False)
class WecomPlatformAdapter(Platform):
    WECHAT_KF_TEXT_CONTENT_DEDUP_TTL_SECONDS = 15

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
            "https://qyapi.weixin.qq.com/cgi-bin/",
        )
        self.unified_webhook_mode = platform_config.get("unified_webhook_mode", False)

        if not self.api_base_url:
            self.api_base_url = "https://qyapi.weixin.qq.com/cgi-bin/"

        self.api_base_url = self.api_base_url.removesuffix("/")
        if not self.api_base_url.endswith("/cgi-bin"):
            self.api_base_url += "/cgi-bin"

        if not self.api_base_url.endswith("/"):
            self.api_base_url += "/"

        self.server = WecomServer(self._event_queue, self.config)
        self.agent_id: str | None = None
        self._wechat_kf_seen_text_messages: dict[str, float] = {}
        self._wechat_kf_cursors: dict[str, str] = {}
        self._wechat_kf_lock = asyncio.Lock()

        self.client = WeChatClient(
            self.config["corpid"].strip(),
            self.config["secret"].strip(),
        )

        # 微信客服
        self.kf_name = self.config.get("kf_name", None)
        if self.kf_name:
            # inject
            self.wechat_kf_api = WeChatKF(client=self.client)
            self.wechat_kf_message_api = WeChatKFMessage(self.client)
            self.client.__setattr__("kf", self.wechat_kf_api)
            self.client.__setattr__("kf_message", self.wechat_kf_message_api)

        self.client.__setattr__("API_BASE_URL", self.api_base_url)

        async def callback(msg: BaseMessage) -> None:
            if (
                msg.type == "unknown"
                and msg._data.get("Event") == "kf_msg_or_event"
                and hasattr(self, "wechat_kf_api")
            ):
                token = msg._data.get("Token")
                kfid = msg._data.get("OpenKfId")
                if not token or not kfid:
                    logger.warning("微信客服事件缺少 Token 或 OpenKfId，已忽略")
                    return
                since = _wecom_event_since(msg._data)
                # Serialize pulls so overlapping callbacks do not both replay
                # the same cursor window.
                async with self._wechat_kf_lock:
                    msg_items = await asyncio.get_running_loop().run_in_executor(
                        None,
                        self._latest_wechat_kf_messages,
                        token,
                        kfid,
                        since,
                    )
                    for msg_new in msg_items:
                        await self.convert_wechat_kf_message(msg_new)
                return
            await self.convert_message(msg)

        self.server.callback = callback

    def _latest_wechat_kf_messages(
        self,
        token: str,
        kfid: str,
        since: int | None = None,
    ) -> list[dict]:
        cursor = self._wechat_kf_cursors.get(kfid, "")
        first_pull = not cursor
        collected: list[dict] = []
        while True:
            ret = self.wechat_kf_api.sync_msg(token, kfid, cursor)
            if not isinstance(ret, dict):
                return collected
            collected.extend(ret.get("msg_list") or [])
            next_cursor = ret.get("next_cursor") or cursor
            if not ret.get("has_more") or not next_cursor or next_cursor == cursor:
                # Advance only after every page was fetched, so a transient
                # failure does not skip the pages collected before it.
                if next_cursor:
                    self._wechat_kf_cursors[kfid] = next_cursor
                break
            cursor = next_cursor

        if not first_pull:
            return collected
        # An empty cursor starts three days back. On the first pull only keep
        # messages around the callback event instead of replaying that window.
        if since is not None:
            return [
                item for item in collected if _wecom_message_send_time(item) >= since
            ]
        return collected

    def _is_duplicate_wechat_kf_text_message(self, session_id: str, text: str) -> bool:
        normalized_text = text.strip()
        if not normalized_text:
            return False

        now = time.monotonic()
        expired_keys = [
            key
            for key, expires_at in self._wechat_kf_seen_text_messages.items()
            if expires_at <= now
        ]
        for key in expired_keys:
            self._wechat_kf_seen_text_messages.pop(key, None)

        dedup_key = f"{session_id}:{normalized_text}"
        if dedup_key in self._wechat_kf_seen_text_messages:
            return True
        self._wechat_kf_seen_text_messages[dedup_key] = (
            now + self.WECHAT_KF_TEXT_CONTENT_DEDUP_TTL_SECONDS
        )
        return False

    async def _download_wecom_media_response(self, media_id: str) -> Response:
        return await asyncio.get_running_loop().run_in_executor(
            None,
            self.client.media.download,
            media_id,
        )

    async def _write_wecom_temp_media(
        self,
        *,
        file_name: str,
        content: bytes,
    ) -> str:
        temp_dir = Path(get_astrbot_temp_path())
        temp_dir.mkdir(parents=True, exist_ok=True)
        file_path = temp_dir / file_name
        await asyncio.to_thread(file_path.write_bytes, content)
        return str(file_path)

    def message_capabilities(
        self, session: MessageSession | None = None
    ) -> MessageDeliveryCapabilities:
        return replace(
            super().message_capabilities(session),
            proactive=not hasattr(self.client, "kf_message") and bool(self.agent_id),
        )

    @override
    async def send_by_session(
        self,
        session: MessageSession,
        message_chain: MessageChain,
    ):
        # 企业微信客服不支持主动发送
        if hasattr(self.client, "kf_message"):
            raise Exception("企业微信客服模式不支持 send_by_session 主动发送。")
        if not self.agent_id:
            raise Exception(
                f"send_by_session 失败：无法为会话 {session.session_id} 推断 agent_id。",
            )

        message_obj = AstrBotMessage()
        message_obj.self_id = self.agent_id
        message_obj.session_id = session.session_id
        message_obj.type = session.message_type
        message_obj.sender = MessageMember(session.session_id, session.session_id)
        message_obj.message = []
        message_obj.message_str = ""
        message_obj.message_id = uuid.uuid4().hex
        message_obj.raw_message = {"_proactive_send": True}

        event = self.create_event(message_obj)
        result = await event.send(message_chain)
        fallback = await super().send_by_session(session, message_chain)
        return result if isinstance(result, PlatformSendResult) else fallback

    @override
    def meta(self) -> PlatformMetadata:
        return PlatformMetadata(
            "wecom",
            "wecom 适配器",
            id=self.config.get("id", "wecom"),
            support_streaming_message=False,
            support_proactive_message=True,
        )

    @override
    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        if self.kf_name:
            try:
                acc_list = (
                    await loop.run_in_executor(
                        None,
                        self.wechat_kf_api.get_account_list,
                    )
                ).get("account_list", [])
                logger.debug(f"获取到微信客服列表: {acc_list!s}")
                for acc in acc_list:
                    name = acc.get("name", None)
                    if name != self.kf_name:
                        continue
                    open_kfid = acc.get("open_kfid", None)
                    if not open_kfid:
                        logger.error("获取微信客服失败，open_kfid 为空。")
                        continue
                    logger.debug(f"Found open_kfid: {open_kfid!s}")
                    kf_url = (
                        await loop.run_in_executor(
                            None,
                            self.wechat_kf_api.add_contact_way,
                            open_kfid,
                            "astrbot_placeholder",
                        )
                    ).get("url", "")
                    logger.info(
                        f"请打开以下链接，在微信扫码以获取客服微信: https://api.cl2wm.cn/api/qrcode/code?text={kf_url}",
                    )
                    break
            except Exception as e:
                logger.error(e)

        # 如果启用统一 webhook 模式，则不启动独立服务器
        webhook_uuid = self.config.get("webhook_uuid")
        if self.unified_webhook_mode and webhook_uuid:
            log_webhook_info(f"{self.meta().id}(企业微信)", webhook_uuid)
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

    async def convert_message(self, msg: BaseMessage) -> AstrBotMessage | None:
        abm = AstrBotMessage()
        setattr(abm, "temporary_file_paths", [])
        if isinstance(msg, TextMessage):
            abm.message_str = msg.content
            abm.self_id = str(msg.agent)
            abm.message = [Plain(msg.content)]
            abm.type = MessageType.FRIEND_MESSAGE
            abm.sender = MessageMember(
                cast(str, msg.source),
                cast(str, msg.source),
            )
            abm.message_id = str(msg.id)
            abm.timestamp = int(cast(int | str, msg.time))
            abm.session_id = abm.sender.user_id
            abm.raw_message = msg
        elif isinstance(msg, ImageMessage):
            abm.message_str = "[图片]"
            abm.self_id = str(msg.agent)
            abm.message = [Image(file=msg.image, url=msg.image)]
            abm.type = MessageType.FRIEND_MESSAGE
            abm.sender = MessageMember(
                cast(str, msg.source),
                cast(str, msg.source),
            )
            abm.message_id = str(msg.id)
            abm.timestamp = int(cast(int | str, msg.time))
            abm.session_id = abm.sender.user_id
            abm.raw_message = msg
        elif isinstance(msg, VoiceMessage):
            abm.message_str = ""
            abm.self_id = str(msg.agent)
            record = Record(file="")

            async def _resolve_voice_file() -> str | None:
                resp = await self._download_wecom_media_response(msg.media_id)
                path = await self._write_wecom_temp_media(
                    file_name=f"wecom_{msg.media_id}.amr",
                    content=resp.content,
                )
                cast(list[str], getattr(abm, "temporary_file_paths", [])).append(path)
                return path

            record.set_source_resolver(_resolve_voice_file)
            abm.message = [record]
            abm.type = MessageType.FRIEND_MESSAGE
            abm.sender = MessageMember(
                cast(str, msg.source),
                cast(str, msg.source),
            )
            abm.message_id = str(msg.id)
            abm.timestamp = int(cast(int | str, msg.time))
            abm.session_id = abm.sender.user_id
            abm.raw_message = msg
        elif msg.type == "unknown" and msg._data.get("Event") == "template_card_event":
            callback_payload = msg._data.get("EventKey")
            if not isinstance(callback_payload, str):
                logger.debug("Ignored a WeCom template card callback without EventKey.")
                return
            try:
                action_id, data = decode_button_callback(
                    callback_payload, allow_expired=True
                )
            except ValueError:
                logger.debug("Ignored a template card callback not created by AstrBot.")
                return

            sender_id = str(msg._data.get("FromUserName", ""))
            if not sender_id:
                logger.debug("Ignored a WeCom template card callback without a sender.")
                return
            response_code = str(msg._data.get("ResponseCode") or "")
            task_id = str(msg._data.get("TaskId") or "")
            interaction_id = response_code or task_id or uuid.uuid4().hex
            abm.message_str = action_id
            abm.self_id = str(msg._data.get("AgentID", ""))
            abm.message = [
                ButtonInteraction(
                    action_id=action_id,
                    data=data,
                    interaction_id=interaction_id,
                    source_message_id=task_id or None,
                    callback_data=callback_payload,
                )
            ]
            abm.type = MessageType.FRIEND_MESSAGE
            abm.sender = MessageMember(sender_id, sender_id)
            abm.message_id = interaction_id
            create_time = msg._data.get("CreateTime")
            if create_time:
                abm.timestamp = int(cast(int | str, create_time))
            abm.session_id = sender_id
            abm.raw_message = msg
        else:
            logger.warning(f"暂未实现的事件: {msg.type}")
            return

        self.agent_id = abm.self_id
        logger.debug("Converted WeCom message type=%s", abm.type)
        await self.handle_msg(abm)

    async def convert_wechat_kf_message(self, msg: dict) -> AstrBotMessage | None:
        msgtype = msg.get("msgtype")
        external_userid = cast(str, msg.get("external_userid"))
        abm = AstrBotMessage()
        abm.raw_message = msg
        abm.raw_message["_wechat_kf_flag"] = None  # 方便处理
        setattr(abm, "temporary_file_paths", [])
        abm.self_id = msg.get("open_kfid") or msg.get("OpenKfId") or ""
        abm.sender = MessageMember(external_userid, external_userid)
        abm.session_id = external_userid
        abm.type = MessageType.FRIEND_MESSAGE
        abm.message_id = msg.get("msgid", uuid.uuid4().hex[:8])
        abm.message_str = ""
        if msgtype == "text":
            text_data = msg.get("text", {})
            text = text_data.get("content", "").strip()
            menu_id = text_data.get("menu_id")
            if isinstance(menu_id, str) and menu_id:
                try:
                    action_id, data = decode_button_callback(
                        menu_id, allow_expired=True
                    )
                except ValueError:
                    if menu_id.startswith("astrbot:"):
                        logger.debug(
                            "Ignored an expired or invalid AstrBot menu action."
                        )
                        return None
                    logger.debug(
                        "Treating an unrecognized WeCom customer-service menu "
                        "callback as a regular text message."
                    )
                else:
                    abm.message = [
                        ButtonInteraction(
                            action_id=action_id,
                            data=data,
                            interaction_id=abm.message_id,
                            source_message_id=None,
                            callback_data=menu_id,
                        )
                    ]
                    abm.message_str = action_id
                    await self.handle_msg(abm)
                    return None
            if self._is_duplicate_wechat_kf_text_message(abm.session_id, text):
                logger.debug(
                    "忽略 15 秒内重复微信客服文本消息 session_id=%s text=%s",
                    abm.session_id,
                    text,
                )
                return None
            abm.message = [Plain(text=text)]
            abm.message_str = text
        elif msgtype == "image":
            media_id = msg.get("image", {}).get("media_id", "")
            image = Image(file="")

            async def _resolve_kf_image() -> str | None:
                resp = await self._download_wecom_media_response(media_id)
                mime_type = await detect_image_mime_type_async(
                    resp.content,
                    default_mime_type=None,
                )
                suffix = MEDIA_MIME_EXTENSIONS.get(mime_type or "", ".jpg")
                path = await self._write_wecom_temp_media(
                    file_name=f"weixinkefu_{media_id}{suffix}",
                    content=resp.content,
                )
                cast(list[str], getattr(abm, "temporary_file_paths", [])).append(path)
                return path

            image.set_source_resolver(_resolve_kf_image)
            abm.message = [image]
        elif msgtype == "voice":
            media_id = msg.get("voice", {}).get("media_id", "")
            record = Record(file="")

            async def _resolve_kf_voice() -> str | None:
                resp = await self._download_wecom_media_response(media_id)
                path = await self._write_wecom_temp_media(
                    file_name=f"weixinkefu_{media_id}.amr",
                    content=resp.content,
                )
                cast(list[str], getattr(abm, "temporary_file_paths", [])).append(path)
                return path

            record.set_source_resolver(_resolve_kf_voice)
            abm.message = [record]
        elif msgtype == "file":
            media_id = msg.get("file", {}).get("media_id", "")
            if not media_id:
                logger.warning(f"微信客服文件消息缺少 media_id: {msg}")
                return
            file_component = File(name=f"weixinkefu_{media_id}.bin")

            async def _resolve_kf_file() -> str | None:
                resp = await self._download_wecom_media_response(media_id)
                file_name = (
                    _extract_wecom_media_filename(
                        resp.headers.get("Content-Disposition"),
                    )
                    or f"weixinkefu_{media_id}.bin"
                )
                file_component.name = file_name
                path = await self._write_wecom_temp_media(
                    file_name=f"weixinkefu_{uuid.uuid4().hex}_{file_name}",
                    content=resp.content,
                )
                cast(list[str], getattr(abm, "temporary_file_paths", [])).append(path)
                return path

            file_component.set_file_resolver(_resolve_kf_file)
            abm.message = [file_component]
        else:
            logger.warning(f"未实现的微信客服消息事件: {msg}")
            return
        await self.handle_msg(abm)

    def create_event(self, message: AstrBotMessage) -> WecomPlatformEvent:
        """Creates a WeCom message event.

        Args:
            message: AstrBot message object to wrap.

        Returns:
            Created WeCom message event.
        """
        return WecomPlatformEvent(
            message_str=message.message_str,
            message_obj=message,
            platform_meta=self.meta(),
            session_id=message.session_id,
            client=self.client,
        )

    async def handle_msg(self, message: AstrBotMessage) -> None:
        self.commit_event(self.create_event(message))

    async def terminate(self) -> None:
        self.server.shutdown_event.set()
        callback_tasks = list(getattr(self.server, "_callback_tasks", set()))
        if callback_tasks:
            await asyncio.gather(*callback_tasks, return_exceptions=True)
        try:
            await self.server.server.shutdown()
        except Exception as exc:
            # Shutdown is best-effort; the webhook server may already be down.
            logger.debug("企业微信 webhook 关闭失败: %s", safe_error("", exc))
        logger.info("企业微信 适配器已被关闭")
