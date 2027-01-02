import base64
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import astrbot.core.message.interactive_ui as interactive_ui
import astrbot.core.utils.media_utils as media_utils
from astrbot.api.event import MessageChain
from astrbot.api.message_components import (
    ActionRow,
    Button,
    ButtonInteraction,
    File,
    InteractiveView,
    Json,
    Record,
)
from astrbot.core.message.interactive_ui import (
    ViewResult,
    ViewSpec,
    ViewStore,
    configure_view_registry,
)
from astrbot.core.pipeline.waking_check.stage import WakingCheckStage
from astrbot.core.platform import button_interaction
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.button_interaction import (
    decode_button_callback,
    encode_button_callback,
)
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.sources.webchat.webchat_event import WebChatMessageEvent
from astrbot.core.star.star import PluginRegistry, StarMetadata
from astrbot.core.webchat.emitter import emit_webchat_response
from astrbot.core.webchat.message_parts import (
    bind_view_message_parts,
    build_webchat_message_parts,
    create_attachment_part_from_existing_file,
    message_chain_to_storage_message_parts,
    parse_webchat_message_parts,
    serialize_action_row_for_webchat,
    serialize_view_for_webchat,
)
from astrbot.core.webchat.queue_manager import WebChatQueueManager
from astrbot.core.webchat.result_reducer import BotMessageAccumulator


class _CollectingEvent(AstrMessageEvent):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sent = []

    async def send(self, message):
        self.sent.append(message)


def _make_button_event(interaction: ButtonInteraction) -> _CollectingEvent:
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.group_id = ""
    message.session_id = "webchat!user!conversation-1"
    message.message_id = "message-1"
    message.self_id = "webchat"
    message.sender = MessageMember(user_id="user", nickname="User")
    message.message = [interaction]
    message.message_str = interaction.action_id
    return _CollectingEvent(
        message_str=interaction.action_id,
        message_obj=message,
        platform_meta=PlatformMetadata(
            name="webchat", description="webchat", id="webchat"
        ),
        session_id="webchat!user!conversation-1",
    )


@pytest.mark.asyncio
async def test_webchat_expired_click_produces_bilingual_reply(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(button_interaction.time, "time", lambda: clock[0])
    token = encode_button_callback("approve", expires_at=160)
    clock[0] = 160.0
    parts = await build_webchat_message_parts(
        [{"type": "button_interaction", "callback_data": token}],
        get_attachment_by_id=AsyncMock(),
        strict=False,
    )
    components, _, _ = await parse_webchat_message_parts(parts, strict=True)
    event = _make_button_event(components[0])
    stage = WakingCheckStage()
    stage.ignore_bot_self_message = False
    stage.ctx = SimpleNamespace(
        astrbot_config_id="default",
        astrbot_config={"platform_settings": {}},
        handlers=MagicMock(),
        execution_context=None,
    )

    await stage.process(event)

    assert components[0].callback_data == token
    assert event.sent[0].chain[0].text == (
        "按钮已过期，请重新发起操作。 / This button has expired. Please start again."
    )
    assert event.is_stopped()


@pytest.mark.asyncio
async def test_webchat_file_send_keeps_original_filename(tmp_path):
    """WebChat file payloads should carry both stored and display filenames."""
    attachments_dir = tmp_path / "attachments"
    attachments_dir.mkdir()
    source_file = tmp_path / "source.txt"
    source_file.write_text("hello", encoding="utf-8")
    queue_manager = WebChatQueueManager()
    queue = queue_manager.get_or_create_back_queue("message-1")
    await emit_webchat_response(
        queue_manager,
        "message-1",
        MessageChain([File(name="report.txt", file=str(source_file))]),
        attachments_dir=attachments_dir,
    )

    payload = await queue.get()
    stored_name, display_name = payload["data"].removeprefix("[FILE]").split("|", 1)

    assert payload["type"] == "file"
    assert display_name == "report.txt"
    assert stored_name != display_name
    assert (attachments_dir / stored_name).exists()


@pytest.mark.asyncio
async def test_webchat_record_payload_uses_detected_audio_suffix(tmp_path, monkeypatch):
    monkeypatch.setattr(media_utils, "get_astrbot_temp_path", lambda: str(tmp_path))
    attachments_dir = tmp_path / "attachments"
    attachments_dir.mkdir()
    mp3_bytes = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 32
    queue_manager = WebChatQueueManager()
    queue = queue_manager.get_or_create_back_queue("message-record")

    await emit_webchat_response(
        queue_manager,
        "message-record",
        MessageChain([Record.fromBase64(base64.b64encode(mp3_bytes).decode())]),
        attachments_dir=attachments_dir,
    )

    payload = await queue.get()
    filename = payload["data"].removeprefix("[RECORD]")

    assert payload["type"] == "record"
    assert filename.endswith(".mp3")
    assert (attachments_dir / filename).read_bytes() == mp3_bytes


@pytest.mark.asyncio
async def test_webchat_llm_sources_emit_deduplicated_refs_payload(tmp_path):
    queue_manager = WebChatQueueManager()
    queue = queue_manager.get_or_create_back_queue("message-refs")
    await emit_webchat_response(
        queue_manager,
        "message-refs",
        MessageChain(
            type="llm_sources",
            chain=[
                Json(
                    data={
                        "citations": [
                            {"url": "https://example.com", "title": "Citation"}
                        ],
                        "sources": [
                            {
                                "url": "https://example.com",
                                "title": "Duplicate source",
                            },
                            {"url": "https://second.example", "snippet": "Source"},
                        ],
                    }
                )
            ],
        ),
        attachments_dir=tmp_path,
    )

    payload = await queue.get()
    assert payload == {
        "type": "refs",
        "data": {
            "used": [
                {
                    "url": "https://example.com",
                    "title": "Citation",
                    "snippet": None,
                    "start_index": None,
                    "end_index": None,
                    "source_type": None,
                },
                {
                    "url": "https://second.example",
                    "title": None,
                    "snippet": "Source",
                    "start_index": None,
                    "end_index": None,
                    "source_type": None,
                },
            ]
        },
        "streaming": False,
        "chain_type": "llm_sources",
        "message_id": "message-refs",
    }


@pytest.mark.asyncio
async def test_attachment_part_uses_display_filename_with_stored_filename(tmp_path):
    """Attachment parts should show the display name while keeping the stored name."""
    stored_file = tmp_path / "uuid.txt"
    stored_file.write_text("payload", encoding="utf-8")

    async def insert_attachment(path, type, mime_type):
        return SimpleNamespace(
            attachment_id="attachment-1",
            path=path,
            type=type,
            mime_type=mime_type,
        )

    part = await create_attachment_part_from_existing_file(
        stored_file.name,
        attach_type="file",
        insert_attachment=insert_attachment,
        attachments_dir=tmp_path,
        display_name="../nested/report.txt",
    )

    assert part == {
        "type": "file",
        "attachment_id": "attachment-1",
        "filename": "report.txt",
        "stored_filename": "uuid.txt",
    }


@pytest.mark.asyncio
async def test_build_webchat_message_parts_preserves_payload_filename(tmp_path):
    """Attachment lookup should not overwrite the payload filename with disk name."""
    stored_file = tmp_path / "uuid.txt"
    stored_file.write_text("payload", encoding="utf-8")
    attachment = SimpleNamespace(
        attachment_id="attachment-1",
        path=str(stored_file),
        type="file",
    )

    async def get_attachment_by_id(attachment_id):
        assert attachment_id == "attachment-1"
        return attachment

    parts = await build_webchat_message_parts(
        [
            {
                "type": "file",
                "attachment_id": "attachment-1",
                "filename": r"C:\fakepath\report.txt",
            }
        ],
        get_attachment_by_id=get_attachment_by_id,
        strict=True,
        attachment_roots=(tmp_path,),
    )

    assert parts == [
        {
            "type": "file",
            "attachment_id": "attachment-1",
            "filename": "report.txt",
            "path": str(stored_file),
            "stored_filename": "uuid.txt",
        }
    ]


@pytest.mark.asyncio
async def test_webchat_convert_message_records_confined_attachment_paths(tmp_path):
    from astrbot.core.platform.sources.webchat.webchat_adapter import WebChatAdapter

    attachments_dir = tmp_path / "attachments"
    attachments_dir.mkdir()
    attachment = attachments_dir / "upload"
    attachment.write_bytes(b"upload")
    adapter = WebChatAdapter.__new__(WebChatAdapter)
    adapter.metadata = SimpleNamespace(id="webchat", name="webchat")
    adapter._webchat_queue_manager = WebChatQueueManager()
    adapter.attachments_dir = attachments_dir
    adapter.database = None

    message = await adapter.convert_message(
        (
            "admin",
            "conv-1",
            {
                "message_id": "m1",
                "message": [
                    {
                        "type": "image",
                        "attachment_id": "attachment-1",
                        "filename": "upload",
                        "path": str(attachment),
                    }
                ],
            },
        )
    )

    assert getattr(message, "attachment_file_paths") == [str(attachment.resolve())]

    event = adapter.create_event(message)
    assert event._media.resolve_owned_path(attachment) is None


@pytest.mark.asyncio
async def test_webchat_convert_message_ignores_attachment_path_outside_storage(
    tmp_path,
):
    from astrbot.core.platform.sources.webchat.webchat_adapter import WebChatAdapter

    attachments_dir = tmp_path / "attachments"
    attachments_dir.mkdir()
    outside = tmp_path / "host-secret.png"
    outside.write_bytes(b"secret")
    adapter = WebChatAdapter.__new__(WebChatAdapter)
    adapter.metadata = SimpleNamespace(id="webchat", name="webchat")
    adapter._webchat_queue_manager = WebChatQueueManager()
    adapter.attachments_dir = attachments_dir
    adapter.database = None

    message = await adapter.convert_message(
        (
            "admin",
            "conv-1",
            {
                "message_id": "m1",
                "message": [
                    {
                        "type": "image",
                        "attachment_id": "attachment-1",
                        "filename": "host-secret.png",
                        "path": str(outside),
                    }
                ],
            },
        )
    )

    assert not getattr(message, "attachment_file_paths", None)
    assert message.message == []


@pytest.mark.asyncio
async def test_build_webchat_message_parts_rejects_attachment_path_outside_storage(
    tmp_path,
):
    outside = tmp_path / "host-secret.png"
    outside.write_bytes(b"secret")
    attachment = SimpleNamespace(
        attachment_id="attachment-1",
        path=str(outside),
        type="image",
    )

    async def get_attachment_by_id(_attachment_id):
        return attachment

    with pytest.raises(ValueError, match="attachment path is unavailable"):
        await build_webchat_message_parts(
            [{"type": "image", "attachment_id": "attachment-1"}],
            get_attachment_by_id=get_attachment_by_id,
            strict=True,
            attachment_roots=(tmp_path / "attachments",),
        )


def test_webchat_create_event_does_not_promote_declared_username(tmp_path):
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.sources.webchat.webchat_adapter import WebChatAdapter

    adapter = WebChatAdapter.__new__(WebChatAdapter)
    adapter.metadata = SimpleNamespace(id="webchat", name="webchat")
    adapter._webchat_queue_manager = WebChatQueueManager()
    adapter.attachments_dir = tmp_path
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.session_id = "webchat!admin!cid"
    message.sender = MessageMember("admin", "admin")
    message.raw_message = ("admin", "cid", {"username": "admin", "role": "owner"})
    message.message_str = "hello"
    message.message = []
    event = adapter.create_event(message)
    assert event.platform_member_role == "member"
    assert event.platform_role_source == "none"
    assert event.get_extra("explicit_surface") is True
    assert event.message_str == "hello"


def test_webchat_create_event_propagates_nested_request_flags(tmp_path):
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.sources.webchat.webchat_adapter import WebChatAdapter

    adapter = WebChatAdapter.__new__(WebChatAdapter)
    adapter.metadata = SimpleNamespace(id="webchat", name="webchat")
    adapter._webchat_queue_manager = WebChatQueueManager()
    adapter.attachments_dir = tmp_path
    flags = {
        "enable_inline_genui": False,
        "enable_default_system_prompt": False,
        "enable_streaming": False,
        "enable_reasoning": False,
    }
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.session_id = "webchat!admin!cid"
    message.sender = MessageMember("admin", "admin")
    message.raw_message = ("admin", "cid", {"flags": flags})
    message.message_str = "hello"
    message.message = []

    event = adapter.create_event(message)

    assert event.get_extra("flags") == flags
    for key, value in flags.items():
        assert event.get_extra(key) is value


def test_webchat_create_event_defaults_flag_extras(tmp_path):
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.sources.webchat.webchat_adapter import WebChatAdapter

    adapter = WebChatAdapter.__new__(WebChatAdapter)
    adapter.metadata = SimpleNamespace(id="webchat", name="webchat")
    adapter._webchat_queue_manager = WebChatQueueManager()
    adapter.attachments_dir = tmp_path
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.session_id = "webchat!admin!cid"
    message.sender = MessageMember("admin", "admin")
    message.raw_message = ("admin", "cid", {"enable_streaming": False})
    message.message_str = "hello"
    message.message = []

    event = adapter.create_event(message)

    assert event.get_extra("enable_streaming") is False
    assert event.get_extra("enable_reasoning") is True
    assert event.get_extra("enable_default_system_prompt") is True


@pytest.mark.asyncio
async def test_webchat_reply_history_is_scoped_to_the_current_conversation():
    from astrbot.api.message_components import Reply
    from astrbot.core.platform.sources.webchat.webchat_adapter import WebChatAdapter

    histories = {
        2: SimpleNamespace(
            platform_id="webchat",
            user_id="other-conversation",
            sender_id="other",
            sender_name="other",
            content={"message": [{"type": "plain", "text": "other secret"}]},
        )
    }

    class FakeDatabase:
        async def get_platform_message_history_by_id(self, message_id):
            return histories.get(message_id)

    adapter = object.__new__(WebChatAdapter)
    adapter.database = FakeDatabase()
    reply_part = {"type": "reply", "message_id": 2, "selected_text": ""}

    cross_components, _ = await adapter._parse_message_parts(
        [reply_part],
        "current-conversation",
    )
    assert cross_components[0].message_str == ""
    assert cross_components[0].chain == []

    histories[2].user_id = "current-conversation"
    same_components, _ = await adapter._parse_message_parts(
        [reply_part],
        "current-conversation",
    )
    assert isinstance(same_components[0], Reply)
    assert same_components[0].message_str == "other secret"

    # Thread conversations keep their own history namespace while sharing the
    # WebChat conversation id check.
    histories[2].platform_id = "webchat_thread"
    thread_components, _ = await adapter._parse_message_parts(
        [reply_part],
        "current-conversation",
    )
    assert isinstance(thread_components[0], Reply)
    assert thread_components[0].message_str == "other secret"

    # A foreign platform reusing the same id must not resolve.
    histories[2].platform_id = "napcat"
    foreign_components, _ = await adapter._parse_message_parts(
        [reply_part],
        "current-conversation",
    )
    assert foreign_components[0].message_str == ""
    assert foreign_components[0].chain == []


@pytest.mark.asyncio
async def test_webchat_chatui_error_emits_error_payload(tmp_path):
    queue_manager = WebChatQueueManager()
    queue = queue_manager.get_or_create_back_queue("message-error")
    error = {"code": "noProvider", "message": "No available model"}

    await emit_webchat_response(
        queue_manager,
        "message-error",
        MessageChain(type="chatui_error", chain=[Json(data=error)]),
        attachments_dir=tmp_path,
        streaming=True,
    )

    assert await queue.get() == {
        "type": "error",
        "data": error,
        "streaming": True,
        "chain_type": "chatui_error",
        "message_id": "message-error",
    }


@pytest.mark.asyncio
async def test_webchat_break_emits_segment_boundary_payload(tmp_path):
    queue_manager = WebChatQueueManager()
    queue = queue_manager.get_or_create_back_queue("message-break")

    await emit_webchat_response(
        queue_manager,
        "message-break",
        MessageChain(chain=[], type="break"),
        attachments_dir=tmp_path,
        streaming=True,
    )

    assert await queue.get() == {
        "type": "break",
        "data": "",
        "streaming": True,
        "chain_type": "break",
        "message_id": "message-break",
    }


@pytest.mark.asyncio
async def test_webchat_streaming_break_separates_steered_segments(tmp_path):
    queue_manager = WebChatQueueManager()
    queue = queue_manager.get_or_create_back_queue("message-steer")
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.self_id = "webchat"
    message.session_id = "session-1"
    message.message_id = "message-steer"
    message.sender = MessageMember("alice", "Alice")
    message.message = []
    message.message_str = "hello"
    event = WebChatMessageEvent(
        "hello",
        message,
        PlatformMetadata(name="webchat", description="webchat", id="webchat"),
        "webchat!alice!session-1",
        queue_manager,
        Path("unused-attachments"),
    )

    async def chunks():
        yield MessageChain().message("obsolete")
        yield MessageChain(chain=[], type="break")
        yield MessageChain().message("updated")

    await event.send_streaming(chunks())

    payloads = []
    while not queue.empty():
        payloads.append(queue.get_nowait())
    assert [payload["type"] for payload in payloads] == [
        "plain",
        "break",
        "plain",
        "complete",
    ]

    accumulator = BotMessageAccumulator()
    for payload in payloads:
        if payload["type"] == "plain":
            accumulator.add_plain(
                payload["data"],
                chain_type=payload.get("chain_type"),
                streaming=payload.get("streaming", False),
            )
        elif payload["type"] == "break":
            accumulator.end_plain_segment()
    assert accumulator.build_message_parts() == [
        {"type": "plain", "text": "obsolete"},
        {"type": "plain", "text": "updated"},
    ]


@pytest.mark.asyncio
async def test_webchat_action_row_send_uses_portable_callback_payload(tmp_path):
    """WebChat should emit compact callback data and retain URL buttons."""
    queue_manager = WebChatQueueManager()
    queue = queue_manager.get_or_create_back_queue("message-button")
    row = ActionRow(
        buttons=[
            Button(
                id="approve",
                label="Approve",
                action=Button.CallbackAction(data={"ticket": 7}),
            ),
            Button(
                id="docs",
                label="Docs",
                action=Button.UrlAction(url="https://example.com/docs"),
            ),
        ]
    )

    await emit_webchat_response(
        queue_manager,
        "message-button",
        MessageChain([row]),
        attachments_dir=tmp_path,
    )

    payload = await queue.get()
    callback_action = payload["data"]["buttons"][0]["action"]
    assert payload["type"] == "actionrow"
    assert decode_button_callback(callback_action["callback_data"]) == (
        "approve",
        {"ticket": 7},
    )
    assert "data" not in callback_action
    assert payload["data"]["buttons"][1]["action"] == {
        "type": "url",
        "url": "https://example.com/docs",
    }


@pytest.mark.asyncio
async def test_webchat_button_interaction_becomes_portable_component():
    """A WebChat callback click should enter the common interaction model."""

    async def get_attachment_by_id(_attachment_id):
        raise AssertionError("button interactions must not resolve attachments")

    callback_data = encode_button_callback("choose", ["alpha", 2])
    parts = await build_webchat_message_parts(
        [
            {
                "type": "button_interaction",
                "callback_data": callback_data,
                "source_message_id": 42,
            }
        ],
        get_attachment_by_id=get_attachment_by_id,
        strict=True,
    )
    components, text_parts, has_content = await parse_webchat_message_parts(
        parts,
        strict=True,
    )

    assert has_content is True
    assert text_parts == ["choose"]
    assert len(components) == 1
    interaction = components[0]
    assert isinstance(interaction, ButtonInteraction)
    assert interaction.action_id == "choose"
    assert interaction.data == ["alpha", 2]
    assert interaction.source_message_id == "42"
    assert interaction.interaction_id


@pytest.mark.asyncio
async def test_webchat_action_row_is_persisted_with_callback_data(tmp_path):
    """Proactive WebChat messages should preserve interactive rows in history."""

    async def insert_attachment(_path, _type, _mime_type):
        raise AssertionError("action rows must not create attachments")

    parts = await message_chain_to_storage_message_parts(
        MessageChain(
            [
                ActionRow(
                    buttons=[
                        Button(
                            id="retry",
                            label="Retry",
                            action=Button.CallbackAction(data="request-1"),
                        )
                    ],
                    fallback_text="Retry",
                )
            ]
        ),
        insert_attachment=insert_attachment,
        attachments_dir=tmp_path,
    )

    assert parts[0]["type"] == "actionrow"
    assert parts[0]["fallback_text"] == "Retry"
    callback_data = parts[0]["buttons"][0]["action"]["callback_data"]
    assert decode_button_callback(callback_data) == ("retry", "request-1")
    assert "data" not in parts[0]["buttons"][0]["action"]


def _webchat_view_registry(spec: ViewSpec) -> PluginRegistry:
    registry = PluginRegistry()
    registry.publish(
        StarMetadata(
            name="plugin",
            display_name="Plugin",
            module_path="tests.plugin",
            star_cls=object(),
            activated=True,
            views=[spec],
        )
    )
    return registry


def _webchat_view_store(tmp_path: Path) -> ViewStore:
    store = ViewStore(tmp_path / "views.db")
    store.ensure_schema()
    return store


@pytest.fixture(autouse=True)
def _reset_view_registry():
    yield
    configure_view_registry(None)


@pytest.mark.asyncio
async def test_webchat_view_part_resolves_metadata_and_falls_back(
    tmp_path, monkeypatch
):
    spec = ViewSpec(
        name="card",
        title="Card",
        description="Card description",
        module="views/card/app.js",
        assets_manifest="views/card/assets.v1.json",
        actions=["approve"],
    )
    store = _webchat_view_store(tmp_path)
    monkeypatch.setattr(interactive_ui, "view_store", store)
    configure_view_registry(_webchat_view_registry(spec))
    record = store.create(
        "tests.plugin",
        spec,
        ViewResult(name="card", data={"count": 1}, text="Fallback", title="Custom"),
        owner="alice",
        session_id="session-1",
        platform_id="webchat",
        history_platform_id="webchat",
        run_id="run-1",
    )
    view = InteractiveView(
        view_id=record["id"],
        module="tests.plugin",
        name="card",
        version=1,
        fallback_text="Fallback",
    )

    part = serialize_view_for_webchat(view)
    assert part == {
        "type": "view",
        "id": record["id"],
        "name": "card",
        "title": "Card",
        "description": "Card description",
        "text": "Fallback",
    }
    titled = serialize_view_for_webchat(
        InteractiveView(
            view_id=record["id"],
            module="tests.plugin",
            name="card",
            version=1,
            fallback_text="Fallback",
            title="Override",
        )
    )
    assert titled["title"] == "Override"

    missing = serialize_view_for_webchat(
        InteractiveView(
            view_id="missing",
            module="tests.plugin",
            name="card",
            version=1,
            fallback_text="Fallback",
        )
    )
    assert missing == {"type": "plain", "text": "Fallback"}

    queue_manager = WebChatQueueManager()
    queue = queue_manager.get_or_create_back_queue("message-view")
    await emit_webchat_response(
        queue_manager,
        "message-view",
        MessageChain([view]),
        attachments_dir=tmp_path,
    )
    payload = await queue.get()
    assert payload["type"] == "view"
    assert payload["data"]["id"] == record["id"]
    assert payload["data"]["text"] == "Fallback"
    assert "type" not in payload["data"]


@pytest.mark.asyncio
async def test_webchat_ui_action_result_emits_protocol_frame(tmp_path):
    queue_manager = WebChatQueueManager()
    queue = queue_manager.get_or_create_back_queue("message-ui-action")
    await emit_webchat_response(
        queue_manager,
        "message-ui-action",
        MessageChain(
            chain=[Json({"view_id": "view-1", "error": None})],
            type="ui_action_result",
        ),
        attachments_dir=tmp_path,
    )

    payload = await queue.get()
    assert payload["type"] == "ui_action_result"
    assert payload["data"] == {"view_id": "view-1", "error": None}
    assert payload["chain_type"] == "ui_action_result"


def test_bind_view_message_parts_binds_only_persisted_views(tmp_path):
    store = _webchat_view_store(tmp_path)
    spec = ViewSpec(
        name="card",
        module="views/card/app.js",
        assets_manifest="views/card/assets.v1.json",
    )
    record = store.create(
        "tests.plugin",
        spec,
        ViewResult(name="card", data={}, text="Fallback"),
        owner="alice",
        session_id="session-1",
        platform_id="webchat",
        history_platform_id="webchat",
        run_id="run-1",
    )

    bind_view_message_parts(
        [{"type": "plain", "text": "hi"}, {"type": "view", "id": record["id"]}],
        view_store=store,
        message_id="55",
        platform_id="webchat",
        session_id="session-1",
        history_platform_id="webchat",
    )

    assert store.get(record["id"])["message_id"] == "55"


def test_serialize_action_row_for_webchat_strips_raw_callback_data():
    row = ActionRow(
        buttons=[
            Button(
                id="approve",
                label="Approve",
                action=Button.CallbackAction(data={"ticket": 1}),
            )
        ]
    )

    data = serialize_action_row_for_webchat(row)

    callback = data["buttons"][0]["action"]["callback_data"]
    assert decode_button_callback(callback) == ("approve", {"ticket": 1})
    assert "data" not in data["buttons"][0]["action"]
