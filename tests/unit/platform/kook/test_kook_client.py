import asyncio
import base64
import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, call

import pytest

from astrbot.core.message.components import (
    BaseMessageComponent,
    File,
    Image,
    Mention,
    MentionAll,
    Plain,
    Record,
    Video,
)
from astrbot.core.platform.sources.kook.kook_client import KookClient
from astrbot.core.platform.sources.kook.kook_config import KookConfig
from astrbot.core.platform.sources.kook.kook_types import (
    KookMessageEventData,
    KookMessageSignal,
    KookMessageType,
    KookWebsocketEvent,
)
from tests.unit.platform.kook.shared import (
    KookEventDataPath,
    mock_http_client,
    mock_kook_roles_record,
)

TEST_BOT_ID = 1234567891
TEST_BOT_USERNAME = "test_username"
TEST_BOT_NICKNAME = "test_nickname"
TEST_AUDIO_WAV_PATH = "/tmp/kook_audio.wav"
TEST_MEDIA_URL = "https://img.kookapp.cn/assets/media"


def mock_kook_client(config: KookConfig, event_callback):
    class MockKookClient:
        def __init__(self, config, callback):
            self.bot_id = TEST_BOT_ID
            self.bot_nickname = TEST_BOT_NICKNAME
            self.bot_username = TEST_BOT_USERNAME
            self.http_client = mock_http_client()
            self.connect = AsyncMock()
            self.close = AsyncMock()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    return MockKookClient(config, event_callback)


def get_json_field(content: dict, json_field_path: list[str | int]) -> Any:
    expend_value = content
    for key in json_field_path:
        expend_value = expend_value[key]
    return expend_value


class FakeMediaResolver:
    def __init__(self, media_ref: str, **kwargs) -> None:
        self.media_ref = media_ref
        self.kwargs = kwargs

    async def to_path(self, **kwargs) -> str:
        assert self.media_ref.startswith("https://img.kookapp.cn/")
        assert self.kwargs["media_type"] == "audio"
        assert kwargs["target_format"] == "wav"
        return TEST_AUDIO_WAV_PATH


@pytest.mark.asyncio
async def test_kook_upload_asset_resolves_base64_scheme(monkeypatch):
    captured = {}

    class FakeFormData:
        def add_field(self, name: str, value: bytes, filename: str) -> None:
            captured["field_name"] = name
            captured["value"] = value
            captured["filename"] = filename

    class FakeResponse:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def json(self):
            return {"code": 0, "data": {"url": "https://kook.example/asset.bin"}}

        async def text(self):
            return "{}"

    class FakeHttpClient:
        def post(self, url: str, data: FakeFormData):
            captured["url"] = url
            captured["data"] = data
            return FakeResponse()

    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_client.aiohttp.FormData",
        FakeFormData,
    )

    client = KookClient.__new__(KookClient)
    client._http_client = FakeHttpClient()
    asset_ref = f"base64://{base64.b64encode(b'asset-bytes').decode('ascii')}"

    result = await client.upload_asset(asset_ref)

    assert result == "https://kook.example/asset.bin"
    assert captured["field_name"] == "file"
    assert captured["value"] == b"asset-bytes"
    assert captured["filename"].endswith(".bin")


@dataclass
class JsonFieldPaths:
    message_str: list[int | str] = field(default_factory=list)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "expected_json_data_path, expected_message_str, expected_message_components",
    [
        (
            KookEventDataPath.GROUP_MESSAGE_WITH_MENTION,
            ["d", "extra", "kmarkdown", "raw_content"],
            [
                # 这里默认机器人一定属于某个角色id
                Mention(target=TEST_BOT_ID, name="some_role"),
                Plain(text="/help"),
                Mention(target=3351526782, name="some_username"),
                MentionAll(name=""),
            ],
        ),
        (
            KookEventDataPath.GROUP_MESSAGE,
            ["d", "extra", "kmarkdown", "raw_content"],
            [Plain(text="done!")],
        ),
        (
            KookEventDataPath.MESSAGE_WITH_CARD_1,
            "[audio]",
            [
                Plain(text="[audio]"),
                Record(
                    file="",
                    url="",
                    text=None,
                    path=None,
                ),
            ],
        ),
        (
            KookEventDataPath.MESSAGE_WITH_CARD_2,
            ["d", "extra", "kmarkdown", "raw_content"],
            [
                Plain(text="(met)"),
                Plain(text="all(met) #hello \\*\\*world\\*\\*  [audio]\n😆"),
                Record(
                    file="",
                    url="",
                    text=None,
                    path=None,
                ),
            ],
        ),
        (
            KookEventDataPath.PRIVATE_MESSAGE,
            ["d", "extra", "kmarkdown", "raw_content"],
            [Plain(text="/help")],
        ),
    ],
)
async def test_kook_event_warp_message(
    expected_json_data_path: Path,
    expected_message_str: list[int | str] | str,
    expected_message_components: list[BaseMessageComponent],
):
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_adapter.KookClient", mock_kook_client
    )
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_adapter.KookRolesRecord",
        mock_kook_roles_record,
    )
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_adapter.MediaResolver",
        FakeMediaResolver,
    )

    from astrbot.core.platform.sources.kook.kook_adapter import KookPlatformAdapter

    adapter = KookPlatformAdapter({}, {}, asyncio.Queue())

    raw_event_str = expected_json_data_path.read_text(encoding="utf-8")
    raw_event = json.loads(raw_event_str)
    event = KookWebsocketEvent.from_json(
        raw_event_str,
    )
    assert isinstance(event.data, KookMessageEventData)

    astrbotMessage = await adapter.convert_message(event.data)
    assert astrbotMessage.self_id == TEST_BOT_ID
    assert astrbotMessage.sender.user_id == raw_event["d"]["author_id"]
    assert (
        astrbotMessage.sender.nickname == raw_event["d"]["extra"]["author"]["username"]
    )
    assert astrbotMessage.raw_message is event.data
    assert astrbotMessage.raw_message.to_dict() == raw_event["d"]
    assert astrbotMessage.message_id == raw_event["d"]["msg_id"]
    assert len(astrbotMessage.message) == len(expected_message_components)
    for actual, expected in zip(
        astrbotMessage.message,
        expected_message_components,
        strict=True,
    ):
        assert type(actual) is type(expected)
        if isinstance(actual, Record):
            assert actual.file == expected.file
            assert actual.url == expected.url
            assert actual.path == expected.path
            continue
        assert actual == expected
    if isinstance(expected_message_str, str):
        assert astrbotMessage.message_str == expected_message_str
    else:
        assert get_json_field(raw_event, expected_message_str)


@pytest.mark.asyncio
async def test_kook_handle_signal_background_dispatches_message_callback():
    callback_started = asyncio.Event()
    callback_released = asyncio.Event()
    callback_finished = asyncio.Event()

    async def _callback(_data):
        callback_started.set()
        await callback_released.wait()
        callback_finished.set()

    client = KookClient(
        KookConfig.from_dict({"token": "test-token", "id": "test-kook"}),
        _callback,
    )

    message_task = asyncio.create_task(
        client._handle_signal(
            SimpleNamespace(
                signal=KookMessageSignal.MESSAGE,
                data={"msg": "first"},
                sn=123,
            )
        )
    )

    await asyncio.wait_for(callback_started.wait(), timeout=1.0)
    await client._handle_signal(
        SimpleNamespace(
            signal=KookMessageSignal.PONG,
            data={},
            sn=None,
        )
    )

    assert client.last_sn == 123
    callback_released.set()
    await message_task
    await asyncio.wait_for(callback_finished.wait(), timeout=1.0)
    if client._event_tasks:
        await asyncio.gather(*list(client._event_tasks), return_exceptions=True)
    await client.close()


@pytest.mark.asyncio
async def test_kook_on_received_prefetches_guild_roles_before_message_convert():
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_adapter.KookClient", mock_kook_client
    )
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_adapter.MediaResolver",
        FakeMediaResolver,
    )

    from astrbot.core.platform.sources.kook.kook_adapter import KookPlatformAdapter

    adapter = KookPlatformAdapter({}, {}, asyncio.Queue())
    adapter._roles_cache = MagicMock()
    adapter.convert_message = AsyncMock(
        return_value=SimpleNamespace(session_id="session-1", message_id="msg-1")
    )
    adapter.handle_msg = AsyncMock()

    raw_event_str = KookEventDataPath.GROUP_MESSAGE.read_text(encoding="utf-8")
    event = KookWebsocketEvent.from_json(raw_event_str)
    assert isinstance(event.data, KookMessageEventData)

    await adapter._on_received(event.data)

    adapter._roles_cache.prefetch_guild_roles.assert_called_once_with(
        int(event.data.extra.guild_id)
    )
    adapter.convert_message.assert_awaited_once_with(event.data)
    adapter.handle_msg.assert_awaited_once()


@pytest.mark.asyncio
async def test_kook_client_group_lookup_apis_pass_expected_params():
    from astrbot.core.platform.sources.kook.kook_types import KookApiPaths

    client = KookClient.__new__(KookClient)
    client._get_api_data = AsyncMock(return_value={"id": "ok"})

    await client.get_channel("channel-1")
    await client.get_guild("guild-1")
    await client.get_guild_users(
        "guild-1",
        channel_id="channel-1",
        page=2,
        page_size=50,
    )
    await client.get_guild_roles("guild-1", page=3, page_size=50)

    assert client._get_api_data.await_args_list == [
        call(KookApiPaths.CHANNEL_VIEW, {"target_id": "channel-1"}),
        call(KookApiPaths.GUILD_VIEW, {"guild_id": "guild-1"}),
        call(
            KookApiPaths.GUILD_USER_LIST,
            {
                "guild_id": "guild-1",
                "channel_id": "channel-1",
                "page": 2,
                "page_size": 50,
            },
        ),
        call(
            KookApiPaths.GUILD_ROLE_LIST,
            {"guild_id": "guild-1", "page": 3, "page_size": 50},
        ),
    ]


@pytest.mark.asyncio
async def test_kook_card_file_modules_reject_local_paths(monkeypatch):
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_adapter.KookClient",
        mock_kook_client,
    )
    from astrbot.core.platform.sources.kook.kook_adapter import KookPlatformAdapter

    adapter = KookPlatformAdapter({}, {}, asyncio.Queue())
    content = json.dumps(
        [
            {
                "type": "card",
                "modules": [
                    {"type": "file", "title": "f", "src": "/etc/passwd"},
                    {"type": "video", "title": "v", "src": "file:///etc/passwd"},
                    {"type": "audio", "title": "a", "src": "../../secret.wav"},
                ],
            }
        ]
    )

    components, _text = await adapter._parse_card_message(
        SimpleNamespace(content=content, extra=SimpleNamespace(guild_id="guild"))
    )

    assert not any(isinstance(item, (File, Video, Record)) for item in components)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message_type,expected_component",
    [
        (KookMessageType.IMAGE, Image(file=TEST_MEDIA_URL)),
        (
            KookMessageType.FILE,
            File(name="standalone.bin", url=TEST_MEDIA_URL),
        ),
        (
            KookMessageType.AUDIO,
            Record(file=TEST_MEDIA_URL, url=TEST_MEDIA_URL),
        ),
        (KookMessageType.VIDEO, Video(file=TEST_MEDIA_URL)),
    ],
)
async def test_kook_standalone_media_enters_event_pipeline(
    monkeypatch, message_type, expected_component
):
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_adapter.KookClient",
        mock_kook_client,
    )
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_adapter.KookRolesRecord",
        mock_kook_roles_record,
    )
    media_resolver = Mock(
        side_effect=AssertionError("Media must be resolved after queuing")
    )
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_adapter.MediaResolver",
        media_resolver,
    )

    from astrbot.core.platform.sources.kook.kook_adapter import KookPlatformAdapter

    event_queue = asyncio.Queue()
    adapter = KookPlatformAdapter({}, {}, event_queue)
    adapter._roles_cache = MagicMock()

    raw_event = json.loads(KookEventDataPath.GROUP_MESSAGE.read_text(encoding="utf-8"))
    raw_event["d"]["type"] = message_type.value
    raw_event["d"]["content"] = TEST_MEDIA_URL
    raw_event["d"]["extra"]["type"] = message_type.value
    raw_event["d"]["extra"]["attachments"] = {
        "type": message_type.name.lower(),
        "name": "standalone.bin",
        "url": "https://img.kookapp.cn/assets/alternate",
    }
    event = KookWebsocketEvent.from_json(json.dumps(raw_event))

    await adapter._on_received(event.data)

    queued_event = event_queue.get_nowait()
    assert queued_event.message_obj.message == [expected_component]
    assert queued_event.message_str == f"[{message_type.name.lower()}]"
    media_resolver.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_path", "scene"),
    [
        (KookEventDataPath.PRIVATE_MESSAGE, "private"),
        (KookEventDataPath.GROUP_MESSAGE, "channel"),
    ],
)
async def test_kook_voice_card_enters_pipeline_as_record(
    monkeypatch, event_path, scene
):
    from astrbot.core.platform.sources.kook.kook_adapter import KookPlatformAdapter

    http = MagicMock()
    http.post.return_value.__aenter__.return_value = Mock(
        json=AsyncMock(return_value={"code": 0, "data": {"url": TEST_MEDIA_URL}})
    )
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_client.aiohttp.ClientSession",
        Mock(return_value=http),
    )
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_adapter.KookClient", KookClient
    )
    resolver = Mock()
    resolver.return_value.to_path = AsyncMock(return_value=TEST_AUDIO_WAV_PATH)
    monkeypatch.setattr("astrbot.core.message.components.MediaResolver", resolver)

    queue = asyncio.Queue()
    adapter = KookPlatformAdapter({}, {}, queue)
    adapter._roles_cache = MagicMock()
    raw = json.loads(event_path.read_text(encoding="utf-8"))
    data = raw["d"]
    data["type"] = data["extra"]["type"] = KookMessageType.CARD.value
    data["content"] = json.dumps(
        [
            {
                "type": "card",
                "modules": [
                    {
                        "type": "voice",
                        "media_id": 42,
                        "src": "https://example.com/original",
                    }
                ],
            }
        ]
    )
    conversation = (
        {"chat_code": data["extra"]["code"]}
        if scene == "private"
        else {"channel_id": data["target_id"]}
    )

    event = KookWebsocketEvent.from_json(json.dumps(raw))
    await adapter._on_received(event.data)

    http.post.assert_not_called()
    resolver.assert_not_called()
    messages = queue.get_nowait().get_messages()
    record = next(message for message in messages if isinstance(message, Record))
    assert await record.convert_to_file_path() == TEST_AUDIO_WAV_PATH
    assert await record.convert_to_file_path() == TEST_AUDIO_WAV_PATH

    http.post.assert_called_once_with(
        "https://www.kookapp.cn/api/v3/asset/voice-token",
        json={"scene": scene, "msg_id": data["msg_id"], "media_id": 42, **conversation},
    )
    assert [call.args[0] for call in resolver.call_args_list].count(TEST_MEDIA_URL) == 1


@pytest.mark.asyncio
async def test_kook_voice_card_projects_resolvable_media_reference(monkeypatch):
    from astrbot.core.platform.message_projection import envelope_from_event
    from astrbot.core.platform.message_protocol import ContentKind, PortablePart
    from astrbot.core.platform.sources.kook.kook_adapter import KookPlatformAdapter
    from tests.unit.test_message_protocol import _event as protocol_event

    http = MagicMock()
    http.post.return_value.__aenter__.return_value = Mock(
        json=AsyncMock(return_value={"code": 0, "data": {"url": TEST_MEDIA_URL}})
    )
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_client.aiohttp.ClientSession",
        Mock(return_value=http),
    )
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_adapter.KookClient", KookClient
    )
    resolver = Mock()
    resolver.return_value.to_path = AsyncMock(return_value=TEST_AUDIO_WAV_PATH)
    monkeypatch.setattr("astrbot.core.message.components.MediaResolver", resolver)

    adapter = KookPlatformAdapter({}, {}, asyncio.Queue())
    raw = json.loads(KookEventDataPath.GROUP_MESSAGE.read_text(encoding="utf-8"))
    data = raw["d"]
    data["type"] = data["extra"]["type"] = KookMessageType.CARD.value
    data["content"] = json.dumps(
        [
            {
                "type": "card",
                "modules": [{"type": "voice", "media_id": 42}],
            }
        ]
    )
    event = KookWebsocketEvent.from_json(json.dumps(raw))
    components, text = await adapter._parse_card_message(event.data)

    assert text == "[voice]"
    envelope = envelope_from_event(protocol_event(components=components))
    part = next(
        item
        for item in envelope.content
        if isinstance(item, PortablePart) and item.kind == ContentKind.AUDIO
    )
    assert await part.value.resolve_source() == TEST_AUDIO_WAV_PATH
    assert await part.value.resolve_source() == TEST_AUDIO_WAV_PATH
    http.post.assert_called_once()
    assert [call.args[0] for call in resolver.call_args_list].count(TEST_MEDIA_URL) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message_type",
    [
        KookMessageType.IMAGE,
        KookMessageType.FILE,
        KookMessageType.AUDIO,
        KookMessageType.VIDEO,
    ],
)
@pytest.mark.parametrize(
    "content",
    [
        "/etc/passwd",
        "../../secret.bin",
        "file:///etc/passwd",
    ],
)
async def test_kook_standalone_media_rejects_non_http_content(
    monkeypatch, message_type, content
):
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_adapter.KookClient",
        mock_kook_client,
    )
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_adapter.KookRolesRecord",
        mock_kook_roles_record,
    )

    from astrbot.core.platform.sources.kook.kook_adapter import KookPlatformAdapter

    event_queue = asyncio.Queue()
    adapter = KookPlatformAdapter({}, {}, event_queue)
    adapter._roles_cache = MagicMock()

    raw_event = json.loads(KookEventDataPath.GROUP_MESSAGE.read_text(encoding="utf-8"))
    raw_event["d"]["type"] = message_type.value
    raw_event["d"]["content"] = content
    raw_event["d"]["extra"]["type"] = message_type.value
    raw_event["d"]["extra"]["attachments"] = {
        "type": message_type.name.lower(),
        "name": "standalone.bin",
        "url": content,
    }
    event = KookWebsocketEvent.from_json(json.dumps(raw_event))

    await adapter._on_received(event.data)

    queued_event = event_queue.get_nowait()
    assert queued_event.message_obj.message == [
        Plain(text=f"[{message_type.name.lower()}]")
    ]
    assert not any(
        isinstance(item, (File, Image, Record, Video))
        for item in queued_event.message_obj.message
    )


@pytest.mark.asyncio
async def test_kook_file_card_preserves_remote_attachment(monkeypatch):
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_adapter.KookClient",
        mock_kook_client,
    )
    monkeypatch.setattr(
        "astrbot.core.platform.sources.kook.kook_adapter.KookRolesRecord",
        mock_kook_roles_record,
    )

    from astrbot.core.platform.sources.kook.kook_adapter import KookPlatformAdapter

    event_queue = asyncio.Queue()
    adapter = KookPlatformAdapter({}, {}, event_queue)
    adapter._roles_cache = MagicMock()

    raw_event = json.loads(
        KookEventDataPath.MESSAGE_WITH_CARD_1.read_text(encoding="utf-8")
    )
    raw_event["d"]["content"] = json.dumps(
        [
            {
                "type": "card",
                "modules": [
                    {
                        "type": "file",
                        "src": TEST_MEDIA_URL,
                        "title": "standalone.bin",
                    }
                ],
            }
        ]
    )
    event = KookWebsocketEvent.from_json(json.dumps(raw_event))

    await adapter._on_received(event.data)

    queued_event = event_queue.get_nowait()
    attachment = queued_event.message_obj.message[-1]
    assert attachment == File(name="standalone.bin", url=TEST_MEDIA_URL)
    assert await attachment.get_file(allow_return_url=True) == TEST_MEDIA_URL
