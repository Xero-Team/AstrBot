import asyncio
import time
import uuid
from dataclasses import replace
from typing import Any

from astrbot import logger
from astrbot.core.auth.models import (
    CRON_RUNTIME_SUBJECT_ID,
    AuthContext,
    Resource,
    Subject,
)
from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import (
    STREAMING_DELIVERY_ATTEMPTS_EXTRA,
    AstrMessageEvent,
    streaming_response_event,
)
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.send_result import DeliveryAttempt, PlatformSendResult
from astrbot.core.utils.error_redaction import safe_error


class CronMessageEvent(AstrMessageEvent):
    """Synthetic event used for scheduler- and runtime-triggered agent runs."""

    def __init__(
        self,
        *,
        context,
        session: MessageSession,
        message: str,
        sender_id: str = "astrbot",
        sender_name: str = "Scheduler",
        extras: dict[str, Any] | None = None,
        message_type: MessageType = MessageType.FRIEND_MESSAGE,
        targetless: bool = False,
        source: str = "cron",
        group_id: str = "",
        cron_origin: bool = False,
    ) -> None:
        platform_meta = PlatformMetadata(
            name="cron",
            description="CronJob",
            id=session.platform_id,
        )

        msg_obj = AstrBotMessage()
        msg_obj.type = message_type
        msg_obj.self_id = ""
        msg_obj.session_id = session.session_id
        msg_obj.message_id = uuid.uuid4().hex
        msg_obj.sender = MessageMember(user_id=sender_id, nickname=sender_name)
        msg_obj.group_id = group_id
        msg_obj.message = [Plain(message)]
        msg_obj.message_str = message
        msg_obj.raw_message = message
        msg_obj.timestamp = int(time.time())

        super().__init__(message, msg_obj, platform_meta, session.session_id)

        # Ensure we use the original session for sending messages
        self.session = session
        self.context_obj = context
        self.targetless = targetless
        self.source = source
        self.cron_origin = cron_origin
        self.set_extra("explicit_surface", True)

        if extras:
            self._extras.update(extras)

    async def send(self, message: MessageChain) -> PlatformSendResult:
        if message is None or self.targetless:
            return self._success_send_result(message_count=0)
        # The outer event.send records delivery; suppress its nested public send.
        token = streaming_response_event.set(self)
        try:
            send_result = await self.context_obj.send_message(self.session, message)
        finally:
            streaming_response_event.reset(token)
        self._record_delivery_outcome(send_result)
        if not send_result.success:
            # Do not record a send that never reached a matching platform.
            return send_result
        await super().send(message)
        return send_result

    async def send_streaming(
        self, generator, use_fallback: bool = False
    ) -> PlatformSendResult:
        """Keep the transport outcome and accepted history of each real send."""
        attempts: list[DeliveryAttempt] = []
        self.set_extra(STREAMING_DELIVERY_ATTEMPTS_EXTRA, ())
        in_flight_text = ""
        try:
            async for chain in generator:
                if chain is None or chain.type == "break" or not chain.chain:
                    continue
                # Capture the submitted text before an adapter can change the chain.
                visible = chain.type not in {"reasoning", "tool_call"}
                text = self._history_semantic_text(chain) if visible else ""
                in_flight_text = text
                try:
                    result = await self.send(chain)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error("Cron streaming send failed: %s", safe_error("", exc))
                    in_flight_text = ""
                    attempts.append(
                        DeliveryAttempt(
                            status="unknown",
                            semantic_text=text,
                            error_summary=(
                                "platform streaming submission outcome unknown: "
                                f"{safe_error('', exc)}"
                            ),
                        )
                    )
                    continue
                in_flight_text = ""
                if not isinstance(result, PlatformSendResult):
                    attempts.append(
                        DeliveryAttempt(
                            status="unknown",
                            semantic_text=text,
                            error_summary=(
                                "platform streaming submission outcome unknown"
                            ),
                        )
                    )
                    continue
                for attempt in result.to_delivery_attempts(semantic_text=text):
                    if not visible:
                        attempt = replace(attempt, semantic_text="")
                    elif not attempt.semantic_text:
                        attempt = replace(attempt, semantic_text=text)
                    attempts.append(attempt)
        except asyncio.CancelledError:
            attempts.append(
                DeliveryAttempt(
                    status="unknown",
                    semantic_text=in_flight_text,
                    error_summary="platform streaming interrupted before completion",
                )
            )
            self.set_extra(STREAMING_DELIVERY_ATTEMPTS_EXTRA, tuple(attempts))
            raise
        except Exception as exc:
            logger.error("Cron streaming generator failed: %s", safe_error("", exc))
            attempts.append(
                DeliveryAttempt(
                    status="unknown",
                    semantic_text=in_flight_text,
                    error_summary=(
                        "platform streaming interrupted before completion: "
                        f"{safe_error('', exc)}"
                    ),
                )
            )
        return PlatformSendResult.from_delivery_attempts(
            attempts,
            platform_id=self.get_platform_id(),
            target=self.route_identity.target_id,
        )


def attach_cron_authorization(event: AstrMessageEvent, *, config_id: str) -> None:
    """Attach the trusted runtime actor for a cron-triggered run.

    Cron runs are initiated by the scheduler rather than an inbound actor. They
    carry the dedicated ``system:cron`` subject with ``source="cron"`` so
    authorization grants the runtime session authority only on this event's
    own origin session instead of borrowing a platform user's roles.

    Args:
        event: Cron event whose origin session scopes the run.
        config_id: Resolved configuration profile id for the cron session.
    """
    subject = Subject.from_id(CRON_RUNTIME_SUBJECT_ID)
    resource = Resource.session(config_id, event.unified_msg_origin)
    context = AuthContext(
        subject=subject,
        source="cron",
        config_id=config_id,
        platform=event.get_platform_name(),
        message_type=event.get_message_type().value,
        authenticated=True,
        origin_session_resource_id=resource.id,
    )
    event.attach_authorization(subject=subject, resource=resource, context=context)


__all__ = ["CronMessageEvent", "attach_cron_authorization"]
