import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from astrbot import logger
from astrbot.core.auth.models import AuthContext, Resource, Subject
from astrbot.core.auth.service import AuthorizationService
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.utils.datetime_utils import to_utc_isoformat
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.webchat.message_parts import (
    build_message_chain_from_payload,
    strip_message_parts_path_fields,
    webchat_message_parts_have_content,
)
from astrbot.core.webchat.request_flags import (
    resolve_webchat_request_flags,
)
from astrbot.core.webchat.result_reducer import (
    BotMessageAccumulator,
    accumulate_plain_result_data,
    collect_plain_text_from_message_parts,
    merge_webchat_refs,
    parse_webchat_attachment,
)
from astrbot.core.webchat.run_coordinator import (
    DuplicateWebChatRunError,
    WebChatRun,
    WebChatRunCoordinator,
)
from astrbot.dashboard.responses import INTERNAL_SERVER_ERROR_MESSAGE
from astrbot.dashboard.services.api_key_service import ApiKeyService

if TYPE_CHECKING:
    from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
    from astrbot.core.config.astrbot_config import AstrBotConfig
    from astrbot.core.platform.manager import PlatformManager
    from astrbot.core.platform_message_history_mgr import PlatformMessageHistoryManager
    from astrbot.core.umop_config_router import UmopConfigRouter

SendJson = Callable[[dict], Awaitable[None]]
ReceiveJson = Callable[[], Awaitable[Any]]
CloseWebSocket = Callable[[int, str], Awaitable[None]]


class OpenApiServiceError(Exception):
    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class OpenApiKeyAuthContext:
    """Trusted capability resolved from one API key for a WebSocket run."""

    key_id: str
    scopes: tuple[str, ...]


@dataclass
class OpenApiWebSocketChatBridge:
    build_user_message_parts: Callable[[object], Awaitable[list]]
    create_attachment_from_file: Callable[..., Awaitable[Any]]
    extract_web_search_refs: Callable[[str, list], dict]
    insert_user_message: Callable[[str, str, list], Awaitable[Any]]
    save_bot_message: Callable[..., Awaitable[Any]]


class OpenApiService:
    def __init__(
        self,
        db: SQLiteDatabase,
        *,
        platform_manager: PlatformManager,
        astrbot_config_mgr: AstrBotConfigManager,
        umop_config_router: UmopConfigRouter,
        astrbot_config: AstrBotConfig,
        platform_message_history_manager: PlatformMessageHistoryManager,
        webchat_run_coordinator: WebChatRunCoordinator,
        authorization: AuthorizationService | None = None,
    ) -> None:
        self.db = db
        self.platform_manager = platform_manager
        self.astrbot_config_mgr = astrbot_config_mgr
        self.umop_config_router = umop_config_router
        self.astrbot_config = astrbot_config
        self.webchat_run_coordinator = webchat_run_coordinator
        self.platform_history_mgr = platform_message_history_manager
        self.authorization = authorization

    @staticmethod
    def chat_user_resource(username: str) -> Resource:
        resource_id = hashlib.sha256(str(username).encode("utf-8")).hexdigest()
        return Resource.named("webchat-user", resource_id)

    async def authorize_declared_chat_user(
        self, *, key_id: str, action: str, username: str
    ) -> bool:
        if self.authorization is None:
            return False
        subject = Subject.api_key(key_id)
        decision = await self.authorization.authorize(
            subject,
            action,
            self.chat_user_resource(username),
            AuthContext(subject=subject, source="api_key", authenticated=True),
        )
        return decision.allowed

    @staticmethod
    def resolve_open_username(
        raw_username: str | None,
    ) -> tuple[str | None, str | None]:
        if raw_username is None:
            return None, "Missing key: username"
        username = str(raw_username).strip()
        if not username:
            return None, "username is empty"
        return username, None

    def get_chat_config_list(self) -> list[dict]:
        conf_list = self.astrbot_config_mgr.get_conf_list()

        result = []
        for conf_info in conf_list:
            conf_id = str(conf_info.get("id", "")).strip()
            result.append(
                {
                    "id": conf_id,
                    "name": str(conf_info.get("name", "")).strip(),
                    "path": str(conf_info.get("path", "")).strip(),
                    "is_default": conf_id == "default",
                }
            )
        return result

    @staticmethod
    def resolve_chat_config_id(
        post_data: dict,
        conf_list: list[dict],
    ) -> tuple[str | None, str | None]:
        raw_config_id = post_data.get("config_id")
        raw_config_name = post_data.get("config_name")
        config_id = str(raw_config_id).strip() if raw_config_id is not None else ""
        config_name = (
            str(raw_config_name).strip() if raw_config_name is not None else ""
        )

        if not config_id and not config_name:
            return None, None

        conf_map = {item["id"]: item for item in conf_list}

        if config_id:
            if config_id not in conf_map:
                return None, f"config_id not found: {config_id}"
            return config_id, None

        if not config_name:
            return None, "config_name is empty"

        matched = [item for item in conf_list if item["name"] == config_name]
        if not matched:
            return None, f"config_name not found: {config_name}"
        if len(matched) > 1:
            return (
                None,
                f"config_name is ambiguous, please use config_id: {config_name}",
            )

        return matched[0]["id"], None

    async def prepare_chat_send(
        self,
        post_data: dict,
        conf_list: list[dict],
    ) -> tuple[str, str, str | None]:
        effective_username, username_err = self.resolve_open_username(
            post_data.get("username")
        )
        if username_err:
            raise OpenApiServiceError(username_err)
        if not effective_username:
            raise OpenApiServiceError("Invalid username")
        raw_session_id = post_data.get("session_id")
        session_id = str(raw_session_id).strip() if raw_session_id is not None else ""
        if not session_id:
            session_id = str(uuid4())
            post_data["session_id"] = session_id

        ensure_session_err = await self.ensure_chat_session(
            effective_username,
            session_id,
        )
        if ensure_session_err:
            raise OpenApiServiceError(ensure_session_err)

        config_id, resolve_err = self.resolve_chat_config_id(post_data, conf_list)
        if resolve_err:
            raise OpenApiServiceError(resolve_err)

        return effective_username, session_id, config_id

    async def ensure_chat_session(
        self,
        username: str,
        session_id: str,
    ) -> str | None:
        session = await self.db.get_platform_session_by_id(session_id)
        if session:
            if session.platform_id != "webchat" or session.creator != username:
                return "session_id belongs to another username"
            return None

        try:
            await self.db.create_platform_session(
                creator=username,
                platform_id="webchat",
                session_id=session_id,
            )
        except Exception as exc:
            existing = await self.db.get_platform_session_by_id(session_id)
            if (
                existing
                and existing.platform_id == "webchat"
                and existing.creator == username
            ):
                return None
            logger.error("Failed to create chat session: %s", safe_error("", exc))
            return "Failed to create session"

        return None

    async def authenticate_api_key(
        self, raw_key: str | None
    ) -> tuple[OpenApiKeyAuthContext | None, str | None]:
        if not raw_key:
            return None, "Missing API key"

        key_hash = ApiKeyService.hash_key(raw_key)
        api_key = await self.db.get_active_api_key_by_hash(key_hash)
        if not api_key:
            return None, "Invalid API key"

        if self.authorization is None:
            return None, "Authorization unavailable"
        subject = Subject.api_key(api_key.key_id)
        decision = await self.authorization.authorize(
            subject,
            "session.read",
            Resource.named("webchat", "socket"),
            AuthContext(subject=subject, source="api_key", authenticated=True),
        )
        if not decision.allowed:
            return None, "Insufficient API key scope"

        await self.db.touch_api_key(api_key.key_id)
        return OpenApiKeyAuthContext(api_key.key_id, ()), None

    @staticmethod
    async def send_chat_ws_error(
        send_json: SendJson,
        message: str,
        code: str,
    ) -> None:
        await send_json(
            {
                "type": "error",
                "code": code,
                "data": message,
            }
        )

    async def run_chat_websocket(
        self,
        *,
        raw_api_key: str | None,
        receive_json: ReceiveJson,
        send_json: SendJson,
        close: CloseWebSocket,
        conf_list: list[dict],
        chat_bridge: OpenApiWebSocketChatBridge,
    ) -> None:
        try:
            auth, auth_err = await self.authenticate_api_key(raw_api_key)
        except Exception as exc:
            logger.error("Open API WS authentication failed: %s", safe_error("", exc))
            await self.send_chat_ws_error(
                send_json,
                INTERNAL_SERVER_ERROR_MESSAGE,
                "PROCESSING_ERROR",
            )
            await close(1011, INTERNAL_SERVER_ERROR_MESSAGE)
            return
        if auth is None:
            message = auth_err or "Unauthorized"
            await self.send_chat_ws_error(send_json, message, "UNAUTHORIZED")
            await close(1008, message)
            return

        # Authenticate the socket itself before accepting any caller-declared
        # username/session payload. API-key scope is a capability check, never
        # an implicit dashboard role.
        if self.authorization is None:
            await self.send_chat_ws_error(
                send_json, "Authorization unavailable", "PROCESSING_ERROR"
            )
            await close(1011, "Authorization unavailable")
            return
        principal = Subject.api_key(auth.key_id)
        socket_context = AuthContext(
            subject=principal,
            source="api_key",
            authenticated=True,
            api_scopes=auth.scopes,
            metadata={"transport": "websocket"},
        )
        decision = await self.authorization.authorize(
            principal,
            "session.read",
            Resource.named("webchat", "socket"),
            socket_context,
        )
        if not decision.allowed:
            await self.send_chat_ws_error(
                send_json, "Insufficient API key scope", "FORBIDDEN"
            )
            await close(1008, "Insufficient API key scope")
            return

        async def send_error(message: str, code: str) -> None:
            await self.send_chat_ws_error(send_json, message, code)

        try:
            while True:
                message = await receive_json()
                if not isinstance(message, dict):
                    await send_error(
                        "message must be an object",
                        "INVALID_MESSAGE",
                    )
                    continue

                msg_type = message.get("t", "send")
                if msg_type == "ping":
                    await send_json({"type": "pong"})
                    continue
                if msg_type != "send":
                    await send_error(
                        f"Unsupported message type: {msg_type}",
                        "INVALID_MESSAGE",
                    )
                    continue

                await self.handle_chat_ws_send(
                    post_data=message,
                    conf_list=conf_list,
                    chat_bridge=chat_bridge,
                    send_json=send_json,
                    send_error=send_error,
                    api_key_principal={
                        "key_id": auth.key_id,
                        "scopes": list(auth.scopes),
                    },
                )
        except Exception as exc:
            logger.debug("Open API WS connection closed: %s", safe_error("", exc))

    async def update_session_config_route(
        self,
        *,
        username: str,
        session_id: str,
        config_id: str | None,
    ) -> str | None:
        if not config_id:
            return None

        umo = f"webchat:FriendMessage:webchat!{username}!{session_id}"
        try:
            if config_id == "default":
                await self.umop_config_router.delete_route(umo)
            else:
                await self.umop_config_router.update_route(umo, config_id)
        except Exception as exc:
            logger.error(
                "Failed to update chat config route: %s",
                safe_error("", exc),
            )
            return "Failed to update chat config route"
        return None

    async def insert_webchat_user_message(
        self,
        *,
        session_id: str,
        effective_username: str,
        message_parts: list,
    ) -> None:
        await self.platform_history_mgr.insert(
            platform_id="webchat",
            user_id=session_id,
            content={"type": "user", "message": message_parts},
            sender_id=effective_username,
            sender_name=effective_username,
        )

    @staticmethod
    def get_chat_send_error_code(message: str) -> str:
        if message in ("Missing key: username", "username is empty"):
            return "BAD_USER"
        if message.startswith("config_"):
            return "CONFIG_ERROR"
        if "session" in message:
            return "SESSION_ERROR"
        return "INVALID_MESSAGE"

    async def _authorize_declared_send(
        self,
        post_data: dict,
        api_key_principal: dict,
        send_error: Callable[[str, str], Awaitable[None]],
    ) -> bool:
        """Authorize the username an API-key caller declared for one send."""

        declared_username, username_err = self.resolve_open_username(
            post_data.get("username")
        )
        if username_err:
            await send_error(username_err, self.get_chat_send_error_code(username_err))
            return False
        if not declared_username:
            await send_error("Invalid username", "BAD_USER")
            return False
        key_id = api_key_principal.get("key_id")
        if not isinstance(key_id, str) or not await self.authorize_declared_chat_user(
            key_id=key_id,
            action="session.manage",
            username=declared_username,
        ):
            await send_error("Authorization denied", "FORBIDDEN")
            return False
        return True

    async def handle_chat_ws_send(
        self,
        *,
        post_data: dict,
        conf_list: list[dict],
        chat_bridge: OpenApiWebSocketChatBridge,
        send_json: SendJson,
        send_error: Callable[[str, str], Awaitable[None]],
        api_key_principal: dict | None = None,
    ) -> None:
        message = post_data.get("message")
        if message is None:
            await send_error("Missing key: message", "INVALID_MESSAGE")
            return

        # Authorize the caller-declared username before prepare_chat_send()
        # creates the platform session, mirroring the HTTP chat route so
        # neither carrier mutates state before the capability check.
        if api_key_principal is not None and not await self._authorize_declared_send(
            post_data,
            api_key_principal,
            send_error,
        ):
            return

        try:
            (
                effective_username,
                session_id,
                config_id,
            ) = await self.prepare_chat_send(
                post_data,
                conf_list,
            )
        except OpenApiServiceError as exc:
            message = str(exc)
            await send_error(message, self.get_chat_send_error_code(message))
            return

        config_err = await self.update_session_config_route(
            username=effective_username,
            session_id=session_id,
            config_id=config_id,
        )
        if config_err:
            await send_error(config_err, "CONFIG_ERROR")
            return

        message_parts = await chat_bridge.build_user_message_parts(message)
        if not webchat_message_parts_have_content(message_parts):
            await send_error(
                "Message content is empty (reply only is not allowed)",
                "INVALID_MESSAGE",
            )
            return

        client_message_id = str(post_data.get("message_id") or uuid4())
        queue_request_id = str(uuid4())
        selected_provider = post_data.get("selected_provider")
        selected_model = post_data.get("selected_model")
        flags = resolve_webchat_request_flags(post_data)

        message_accumulator = BotMessageAccumulator()
        agent_stats: dict = {}
        native_refs: dict = {}
        finalized = False
        stream_error: Exception | None = None

        run = None

        try:
            try:
                run = self.webchat_run_coordinator.create_run(
                    session_id=session_id,
                    username=effective_username,
                    request_id=queue_request_id,
                    client_request_id=client_message_id,
                    kind="open_api",
                )
                self.webchat_run_coordinator.bind_task(run)
                await self.webchat_run_coordinator.dispatch(
                    run,
                    {
                        "message": message_parts,
                        "selected_provider": selected_provider,
                        "selected_model": selected_model,
                        "flags": flags,
                        "_api_key_principal": api_key_principal,
                    },
                )

                message_parts_for_storage = strip_message_parts_path_fields(
                    message_parts
                )
                await chat_bridge.insert_user_message(
                    session_id,
                    effective_username,
                    message_parts_for_storage,
                )

                await send_json(
                    {
                        "type": "session_id",
                        "data": None,
                        "session_id": session_id,
                        "message_id": client_message_id,
                    }
                )

                while True:
                    result = await self.webchat_run_coordinator.next_result(
                        run,
                        wait_seconds=1,
                    )

                    if not result:
                        if self.webchat_run_coordinator.is_stream_closed(run):
                            break
                        continue

                    if "message_id" in result:
                        result = {
                            **result,
                            "message_id": client_message_id,
                        }

                    result_text = result.get("data", "")
                    msg_type = result.get("type")
                    streaming = bool(result.get("streaming", False))
                    chain_type = result.get("chain_type")

                    if chain_type == "agent_stats":
                        stats = await self._send_open_api_agent_stats(
                            result_text, send_json
                        )
                        if stats is not None:
                            agent_stats = stats
                        continue

                    if msg_type == "refs":
                        native_refs = await self._send_open_api_refs_frame(
                            result, native_refs, send_json
                        )
                        continue

                    result = await self._apply_open_api_result_frame(
                        chat_bridge=chat_bridge,
                        message_accumulator=message_accumulator,
                        result=result,
                        result_text=result_text,
                        msg_type=msg_type,
                        streaming=streaming,
                        chain_type=chain_type,
                    )

                    final = msg_type == "end"
                    if not final:
                        await send_json(result)
                    saved_record = None
                    if final or (
                        (msg_type == "complete" or not streaming)
                        and chain_type not in ("tool_call", "tool_call_result")
                    ):
                        saved_record = await self._save_open_api_reply(
                            chat_bridge=chat_bridge,
                            session_id=session_id,
                            message_accumulator=message_accumulator,
                            agent_stats=agent_stats,
                            native_refs=native_refs,
                            run=run,
                            final=final,
                        )
                    if final:
                        finalized = True
                        await send_json(result)
                    if saved_record:
                        await send_json(
                            {
                                "type": "message_saved",
                                "data": {
                                    "id": saved_record.id,
                                    "created_at": to_utc_isoformat(
                                        saved_record.created_at
                                    ),
                                },
                                "session_id": session_id,
                            }
                        )
                    if final:
                        break
            except DuplicateWebChatRunError:
                await send_error("Duplicate active message_id", "INVALID_MESSAGE")
            except Exception as exc:
                logger.error("Open API WS chat failed: %s", safe_error("", exc))
                stream_error = exc
        finally:
            await self._finalize_open_api_ws_run(
                chat_bridge=chat_bridge,
                session_id=session_id,
                message_accumulator=message_accumulator,
                agent_stats=agent_stats,
                native_refs=native_refs,
                run=run,
                finalized=finalized,
            )
        if stream_error is not None:
            await send_error("Failed to process message", "PROCESSING_ERROR")
        if not finalized:
            await send_json(
                {
                    "type": "end",
                    "data": "",
                    "streaming": False,
                    "message_id": client_message_id,
                }
            )

    async def _finalize_open_api_ws_run(
        self,
        *,
        chat_bridge: OpenApiWebSocketChatBridge,
        session_id: str,
        message_accumulator: BotMessageAccumulator,
        agent_stats: dict,
        native_refs: dict,
        run: WebChatRun | None,
        finalized: bool,
    ) -> None:
        """Persist pending Open API WS history and close the request-scoped run."""
        try:
            if not finalized:
                try:
                    await self._save_open_api_reply(
                        chat_bridge=chat_bridge,
                        session_id=session_id,
                        message_accumulator=message_accumulator,
                        agent_stats=agent_stats,
                        native_refs=native_refs,
                        run=run,
                        final=True,
                    )
                except Exception as exc:
                    logger.error(
                        "Failed to finalize Open API WS history: %s",
                        safe_error("", exc),
                    )
        finally:
            if run is not None:
                await self.webchat_run_coordinator.close_run(run)

    async def _save_open_api_reply(
        self,
        *,
        chat_bridge: OpenApiWebSocketChatBridge,
        session_id: str,
        message_accumulator: BotMessageAccumulator,
        agent_stats: dict,
        native_refs: dict,
        run: WebChatRun | None,
        final: bool,
    ) -> Any:
        """Save received output to the turn's existing history record.

        Args:
            chat_bridge: WebSocket chat bridge bound to the API caller.
            session_id: Session receiving the reply.
            message_accumulator: Accumulator holding the streamed reply parts.
            agent_stats: Latest agent statistics frame for the run.
            native_refs: Provider-native references accumulated for the run.
            run: Request-scoped run, or None before the run was created.
            final: Whether pending tool calls should be marked interrupted.

        Returns:
            The saved history record, or None when nothing was persisted.
        """
        if (
            run is not None
            and self.webchat_run_coordinator.queue_manager.is_back_queue_deleted(
                run.back_queue
            )
        ):
            return None
        if not (message_accumulator.has_content() or native_refs or agent_stats):
            return None
        parts = message_accumulator.build_message_parts(final=final)
        try:
            extracted_refs = chat_bridge.extract_web_search_refs(
                collect_plain_text_from_message_parts(parts),
                parts,
            )
        except Exception as exc:
            logger.error(
                "Open API WS failed to extract web search refs: %s",
                safe_error("", exc),
            )
            extracted_refs = {}
        saved_refs = merge_webchat_refs(extracted_refs, native_refs)
        record = await chat_bridge.save_bot_message(
            session_id,
            parts,
            agent_stats,
            saved_refs,
            record=message_accumulator.record,
        )
        message_accumulator.record = record
        return record

    async def _send_open_api_agent_stats(
        self, result_text: Any, send_json: SendJson
    ) -> dict | None:
        """Publish one agent_stats frame and return the parsed statistics.

        Args:
            result_text: Raw frame payload to parse as JSON.
            send_json: Callback forwarding frames to the API client.

        Returns:
            Parsed statistics, or None when the payload could not be parsed.
        """
        try:
            parsed = json.loads(result_text)
        except TypeError, ValueError:
            return None
        agent_stats = parsed if isinstance(parsed, dict) else {}
        await send_json({"type": "agent_stats", "data": agent_stats})
        return agent_stats

    async def _send_open_api_refs_frame(
        self, result: dict, native_refs: dict, send_json: SendJson
    ) -> dict:
        """Merge and forward one refs frame.

        Args:
            result: Ref frame carrying provider-native references.
            native_refs: References accumulated for this run so far.
            send_json: Callback forwarding frames to the API client.

        Returns:
            The accumulated provider-native references.
        """
        native = result.get("data")
        if isinstance(native, dict):
            native_refs = merge_webchat_refs(native_refs, native)
        await send_json(result)
        return native_refs

    async def _apply_open_api_result_frame(
        self,
        *,
        chat_bridge: OpenApiWebSocketChatBridge,
        message_accumulator: BotMessageAccumulator,
        result: dict,
        result_text: Any,
        msg_type: str | None,
        streaming: bool,
        chain_type: str | None,
    ) -> dict:
        """Apply one non-terminal runner frame to the API reply accumulator.

        Args:
            chat_bridge: WebSocket chat bridge bound to the API caller.
            message_accumulator: Accumulator holding the streamed reply parts.
            result: Runner frame being processed.
            result_text: Frame data payload.
            msg_type: Frame message type.
            streaming: Whether the frame belongs to a streaming segment.
            chain_type: Frame chain type.

        Returns:
            The possibly updated frame.
        """
        if msg_type == "plain":
            return accumulate_plain_result_data(
                message_accumulator,
                result,
                result_text,
                chain_type=chain_type,
                streaming=streaming,
            )
        if msg_type == "break":
            message_accumulator.end_plain_segment()
        elif msg_type == "error":
            error = (
                result_text
                if isinstance(result_text, dict)
                else {"code": "agent_error", "message": str(result_text)}
            )
            message_accumulator.add_part({**error, "type": "error"})
        elif msg_type in {"image", "record", "file", "video"}:
            await self._add_open_api_attachment(
                chat_bridge=chat_bridge,
                message_accumulator=message_accumulator,
                msg_type=msg_type,
                result_text=result_text,
            )
        elif msg_type == "actionrow" and isinstance(result_text, dict):
            message_accumulator.add_part({"type": "actionrow", **result_text})
        elif msg_type == "follow_up_captured" and isinstance(result_text, dict):
            result_text.pop("_target_turn_id", None)
        return result

    async def _add_open_api_attachment(
        self,
        *,
        chat_bridge: OpenApiWebSocketChatBridge,
        message_accumulator: BotMessageAccumulator,
        msg_type: str,
        result_text: Any,
    ) -> None:
        attachment = parse_webchat_attachment(msg_type, result_text)
        assert attachment is not None
        filename, attach_type, display_name = attachment
        part = await chat_bridge.create_attachment_from_file(
            filename,
            attach_type,
            **({"display_name": display_name} if display_name else {}),
        )
        message_accumulator.add_attachment(part)

    async def get_chat_sessions(
        self,
        *,
        username: str,
        page: int | str,
        page_size: int | str,
        platform_id: str | None,
        search: str | None = None,
    ) -> dict:
        """Return one owner-scoped page of non-project WebChat sessions.

        Args:
            username: Authenticated owner whose sessions are listed.
            page: One-based page number from the query string.
            page_size: Requested number of sessions, clamped to 1-100.
            platform_id: Optional platform filter.
            search: Optional case-insensitive title filter.

        Returns:
            Serialized sessions and pagination metadata.

        Raises:
            OpenApiServiceError: If page or page_size is not an integer.
        """
        try:
            page = int(page)
            page_size = int(page_size)
        except (TypeError, ValueError) as exc:
            raise OpenApiServiceError("page and page_size must be integers") from exc

        if page < 1:
            page = 1
        if page_size < 1:
            page_size = 1
        if page_size > 100:
            page_size = 100

        normalized_search = (search or "").strip()[:200] or None
        (
            paginated_sessions,
            total,
        ) = await self.db.get_platform_sessions_by_creator_paginated(
            creator=username,
            platform_id=platform_id,
            page=page,
            page_size=page_size,
            exclude_project_sessions=True,
            search=normalized_search,
        )

        sessions_data = []
        for item in paginated_sessions:
            session = item["session"]
            sessions_data.append(
                {
                    "session_id": session.session_id,
                    "platform_id": session.platform_id,
                    "creator": session.creator,
                    "display_name": session.display_name,
                    "created_at": to_utc_isoformat(session.created_at),
                    "updated_at": to_utc_isoformat(session.updated_at),
                }
            )

        return {
            "sessions": sessions_data,
            "page": page,
            "page_size": page_size,
            "total": total,
        }

    def get_chat_configs(self) -> dict:
        return {"configs": self.get_chat_config_list()}

    async def build_message_chain_from_payload(self, message_payload: str | list):
        return await build_message_chain_from_payload(
            message_payload,
            get_attachment_by_id=self.db.get_attachment_by_id,
            strict=True,
        )

    async def send_message(self, post_data: object) -> None:
        payload = post_data if isinstance(post_data, dict) else {}
        message_payload = payload.get("message", {})
        umo = payload.get("umo")

        if message_payload is None:
            raise OpenApiServiceError("Missing key: message")
        if not umo:
            raise OpenApiServiceError("Missing key: umo")

        try:
            session = MessageSession.from_str(str(umo))
        except Exception as exc:
            logger.error("Open API invalid UMO: %s", safe_error("", exc))
            raise OpenApiServiceError("Invalid umo") from exc

        try:
            message_chain = await self.build_message_chain_from_payload(message_payload)
            result = await self.platform_manager.send_to_session(session, message_chain)
            if not result.success:
                if result.error_message == "platform adapter not found":
                    raise OpenApiServiceError(
                        f"Bot not found or not running for platform: {session.platform_id}"
                    )
                logger.error(
                    "Open API platform send failed: %s",
                    safe_error("", result.error_message or "unknown error"),
                )
                raise OpenApiServiceError(
                    INTERNAL_SERVER_ERROR_MESSAGE,
                    status_code=500,
                )
        except OpenApiServiceError:
            raise
        except ValueError as exc:
            logger.error("Open API message payload rejected: %s", safe_error("", exc))
            raise OpenApiServiceError("Invalid message payload") from exc
        except Exception as exc:
            logger.error("Open API send_message failed: %s", safe_error("", exc))
            raise OpenApiServiceError(
                INTERNAL_SERVER_ERROR_MESSAGE,
                status_code=500,
            ) from exc

    def get_bots(self) -> dict:
        bot_ids = []
        for platform in self.astrbot_config.get("platform", []):
            platform_id = platform.get("id") if isinstance(platform, dict) else None
            if (
                isinstance(platform_id, str)
                and platform_id
                and platform_id not in bot_ids
            ):
                bot_ids.append(platform_id)
        return {"bot_ids": bot_ids}
