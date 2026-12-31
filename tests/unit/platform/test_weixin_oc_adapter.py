import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.api.message_components import Image, Plain, Record
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.sources.weixin_oc import weixin_oc_adapter
from astrbot.core.platform.sources.weixin_oc.weixin_oc_adapter import WeixinOCAdapter
from astrbot.core.platform.sources.weixin_oc.weixin_oc_text import (
    TOOL_CALL_RESULT_TYPE,
    TOOL_CALL_START_TYPE,
)

pytestmark = pytest.mark.platform


WAV_PATH = "/tmp/astrbot-weixin-oc.wav"


class FakeMediaResolver:
    calls = []

    def __init__(self, media_ref: str, **kwargs) -> None:
        self.media_ref = media_ref
        self.kwargs = kwargs
        self.calls.append((media_ref, kwargs))

    async def to_path(self, **kwargs) -> str:
        self.calls[-1] = (*self.calls[-1], kwargs)
        return WAV_PATH


class RuntimeConfig(dict):
    def __init__(self, platform_config: dict, *, committed: bool) -> None:
        super().__init__(platform=[platform_config])
        self.save_config_async = AsyncMock(return_value=committed)


def _make_adapter(config: dict | None = None) -> WeixinOCAdapter:
    return WeixinOCAdapter(config or {"id": "weixin-oc-test"}, {}, asyncio.Queue())


def _make_event(adapter: WeixinOCAdapter, *, run_id: str | None = None):
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.session_id = "user-1"
    message.sender = MessageMember("user-1", "tester")
    message.message_str = "hi"
    message.message = []
    return adapter.create_event(message, run_id=run_id)


def _patch_media_resolver(monkeypatch) -> None:
    FakeMediaResolver.calls = []
    monkeypatch.setattr(weixin_oc_adapter, "MediaResolver", FakeMediaResolver)


def _account_state(
    *,
    token: str,
    account_id: str,
    sync_buf: str,
    base_url: str,
    context_tokens: dict[str, str],
) -> dict[str, object]:
    return {
        "weixin_oc_token": token,
        "weixin_oc_account_id": account_id,
        "weixin_oc_sync_buf": sync_buf,
        "weixin_oc_base_url": base_url,
        "weixin_oc_context_tokens": context_tokens,
    }


@pytest.mark.asyncio
async def test_save_account_state_persists_through_callback():
    persisted_state = _account_state(
        token="persisted-token",
        account_id="persisted-account",
        sync_buf="persisted-sync",
        base_url="https://persisted.example",
        context_tokens={"persisted-user": "persisted-context"},
    )
    platform_config = {
        "id": "weixin-oc-test",
        "type": "weixin_oc",
        **persisted_state,
    }
    adapter = _make_adapter(platform_config)
    adapter.persist_state = AsyncMock(return_value=True)
    adapter.token = "candidate-token"
    adapter.account_id = "candidate-account"
    adapter._sync_buf = "candidate-sync"
    adapter.base_url = "https://candidate.example"
    adapter._context_tokens = {"candidate-user": "candidate-context"}
    adapter._context_tokens_dirty = True
    adapter._context_tokens_revision = 1

    await adapter._save_account_state()

    expected_state = _account_state(
        token="candidate-token",
        account_id="candidate-account",
        sync_buf="candidate-sync",
        base_url="https://candidate.example",
        context_tokens={"candidate-user": "candidate-context"},
    )
    adapter.persist_state.assert_awaited_once_with(expected_state)
    assert {key: adapter.config[key] for key in expected_state} == expected_state
    assert adapter._context_tokens_dirty is False
    assert adapter.client.token == "candidate-token"
    assert adapter.client.base_url == "https://candidate.example"


@pytest.mark.asyncio
async def test_save_account_state_reloads_live_state_when_persist_rejected():
    persisted_state = _account_state(
        token="persisted-token",
        account_id="persisted-account",
        sync_buf="persisted-sync",
        base_url="https://persisted.example",
        context_tokens={"persisted-user": "persisted-context"},
    )
    newer_state = _account_state(
        token="newer-token",
        account_id="newer-account",
        sync_buf="newer-sync",
        base_url="https://newer.example",
        context_tokens={"newer-user": "newer-context"},
    )
    platform_config = {
        "id": "weixin-oc-test",
        "type": "weixin_oc",
        **persisted_state,
    }
    adapter = _make_adapter(platform_config)
    runtime_config = RuntimeConfig(platform_config, committed=False)

    async def superseded_save(_state) -> bool:
        platform_config.update(newer_state)
        return False

    adapter.persist_state = superseded_save
    adapter.runtime_config = runtime_config
    adapter.token = "candidate-token"
    adapter.account_id = "candidate-account"
    adapter._sync_buf = "candidate-sync"
    adapter.base_url = "https://candidate.example"
    adapter._context_tokens = {"candidate-user": "candidate-context"}
    adapter._context_tokens_dirty = True

    await adapter._save_account_state()

    assert {key: platform_config[key] for key in newer_state} == newer_state
    assert adapter.token == "newer-token"
    assert adapter.account_id == "newer-account"
    assert adapter._sync_buf == "newer-sync"
    assert adapter.base_url == "https://newer.example"
    assert adapter._context_tokens == {"newer-user": "newer-context"}
    assert adapter._context_tokens_dirty is True
    assert adapter.client.token == "newer-token"
    assert adapter.client.base_url == "https://newer.example"


@pytest.mark.asyncio
async def test_save_account_state_without_manager_keeps_dirty_flag():
    adapter = _make_adapter({"id": "weixin-oc-test", "type": "weixin_oc"})
    adapter.token = "candidate-token"
    adapter.account_id = "candidate-account"
    adapter._sync_buf = "candidate-sync"
    adapter.base_url = "https://candidate.example"
    adapter._context_tokens = {"candidate-user": "candidate-context"}
    adapter._context_tokens_dirty = True
    adapter._context_tokens_revision = 1

    await adapter._save_account_state()

    assert adapter.config["weixin_oc_token"] == "candidate-token"
    assert adapter.config["weixin_oc_context_tokens"] == {
        "candidate-user": "candidate-context"
    }
    assert adapter._context_tokens_dirty is True
    assert adapter.client.token == "candidate-token"
    assert adapter.client.base_url == "https://candidate.example"


@pytest.mark.asyncio
async def test_handle_inbound_message_does_not_download_voice_during_ingress(
    monkeypatch,
):
    adapter = _make_adapter()
    adapter.client.download_and_decrypt_media = AsyncMock(return_value=b"voice")
    committed = []

    monkeypatch.setattr(adapter, "create_event", lambda message, **_kwargs: message)
    monkeypatch.setattr(adapter, "commit_event", committed.append)
    monkeypatch.setattr(adapter, "_cache_recent_message", lambda *args, **kwargs: None)

    await adapter._handle_inbound_message(
        {
            "from_user_id": "user-1",
            "message_id": "msg-1",
            "create_time": 1,
            "item_list": [
                {
                    "type": adapter.VOICE_ITEM_TYPE,
                    "voice_item": {
                        "media": {
                            "encrypt_query_param": "enc-query",
                            "aes_key": "aes-key",
                        }
                    },
                }
            ],
        }
    )

    assert adapter.client.download_and_decrypt_media.await_count == 0
    assert len(committed) == 1
    assert isinstance(committed[0].message[0], Record)
    assert committed[0].message[0].file == ""
    assert getattr(committed[0], "temporary_file_paths", []) == []


@pytest.mark.asyncio
async def test_resolve_inbound_image_component_downloads_on_demand(
    monkeypatch,
    tmp_path: Path,
):
    adapter = _make_adapter()
    adapter.client.download_cdn_bytes = AsyncMock(return_value=b"image-bytes")
    adapter.client.download_and_decrypt_media = AsyncMock(return_value=b"image-bytes")
    saved_paths = []

    async def fake_detect_image_mime_type_async(content: bytes, default_mime_type=None):
        assert content == b"image-bytes"
        return "image/png"

    def fake_save_inbound_media(
        content: bytes,
        *,
        prefix: str,
        file_name: str,
        fallback_suffix: str,
    ) -> Path:
        path = tmp_path / f"{prefix}_{file_name}"
        path.write_bytes(content)
        saved_paths.append(path)
        return path

    monkeypatch.setattr(
        weixin_oc_adapter,
        "detect_image_mime_type_async",
        fake_detect_image_mime_type_async,
    )
    monkeypatch.setattr(adapter, "_save_inbound_media", fake_save_inbound_media)

    tracked_paths: list[str] = []
    image = await adapter._resolve_inbound_media_component(
        {
            "type": adapter.IMAGE_ITEM_TYPE,
            "image_item": {
                "media": {
                    "encrypt_query_param": "enc-query",
                }
            },
        },
        tracked_paths,
    )

    assert isinstance(image, Image)
    assert image.file == ""
    assert adapter.client.download_cdn_bytes.await_count == 0
    assert saved_paths == []

    await image._resolve_deferred_source()

    assert adapter.client.download_cdn_bytes.await_count == 1
    assert [str(path) for path in saved_paths] == tracked_paths
    assert image.file == str(saved_paths[0])
    assert image.path == str(saved_paths[0])


@pytest.mark.asyncio
async def test_resolve_inbound_voice_component_downloads_and_converts_on_demand(
    monkeypatch,
    tmp_path: Path,
):
    _patch_media_resolver(monkeypatch)
    adapter = _make_adapter()
    adapter.client.download_and_decrypt_media = AsyncMock(return_value=b"voice-bytes")
    saved_paths = []

    def fake_save_inbound_media(
        content: bytes,
        *,
        prefix: str,
        file_name: str,
        fallback_suffix: str,
    ) -> Path:
        path = tmp_path / f"{prefix}_{file_name}"
        path.write_bytes(content)
        saved_paths.append(path)
        return path

    monkeypatch.setattr(adapter, "_save_inbound_media", fake_save_inbound_media)

    tracked_paths: list[str] = []
    record = await adapter._resolve_inbound_media_component(
        {
            "type": adapter.VOICE_ITEM_TYPE,
            "voice_item": {
                "media": {
                    "encrypt_query_param": "enc-query",
                    "aes_key": "aes-key",
                }
            },
        },
        tracked_paths,
    )

    assert isinstance(record, Record)
    assert record.file == ""
    assert adapter.client.download_and_decrypt_media.await_count == 0
    assert FakeMediaResolver.calls == []

    await record._resolve_deferred_source()

    assert adapter.client.download_and_decrypt_media.await_count == 1
    assert FakeMediaResolver.calls == [
        (
            str(saved_paths[0]),
            {"media_type": "audio", "default_suffix": ".wav"},
            {"target_format": "wav"},
        )
    ]
    assert tracked_paths == [str(saved_paths[0]), WAV_PATH]
    assert record.file == WAV_PATH
    assert record.path == WAV_PATH


@pytest.mark.asyncio
async def test_build_reply_from_svr_id_uses_recent_cache():
    adapter = _make_adapter()
    adapter._cache_recent_message(
        "user-1",
        message_id="svr-99",
        sender_id="user-1",
        sender_nickname="user-1",
        timestamp=1,
        timestamp_ms=1000,
        components=[Plain("hello quoted")],
        message_str="hello quoted",
    )

    reply, metadata = await adapter._build_reply_component_from_ref(
        session_id="user-1",
        ref_msg={"svr_id": "svr-99"},
    )

    assert reply is not None
    assert metadata.is_reply is True
    assert metadata.quoted_text == "hello quoted"
    assert metadata.reply_to["strategy"] == "server-message-id"


@pytest.mark.asyncio
async def test_poll_inbound_updates_applies_server_long_poll_timeout():
    adapter = _make_adapter()
    adapter.token = "token"
    adapter.client.request_json = AsyncMock(
        return_value={
            "ret": 0,
            "msgs": [],
            "longpolling_timeout_ms": 42_000,
        }
    )

    await adapter._poll_inbound_updates()

    assert adapter.long_poll_timeout_ms == 42_000


@pytest.mark.asyncio
async def test_poll_inbound_updates_clamps_server_long_poll_timeout():
    adapter = _make_adapter()
    adapter.token = "token"
    adapter.client.request_json = AsyncMock(
        return_value={
            "ret": 0,
            "msgs": [],
            "longpolling_timeout_ms": 1,
        }
    )

    await adapter._poll_inbound_updates()

    assert adapter.long_poll_timeout_ms == adapter.MIN_LONG_POLL_TIMEOUT_MS

    adapter.client.request_json = AsyncMock(
        return_value={
            "ret": 0,
            "msgs": [],
            "longpolling_timeout_ms": 999_999,
        }
    )
    await adapter._poll_inbound_updates()
    assert adapter.long_poll_timeout_ms == adapter.MAX_LONG_POLL_TIMEOUT_MS


@pytest.mark.asyncio
async def test_poll_inbound_updates_treats_ret_minus_14_as_timeout():
    adapter = _make_adapter()
    adapter.token = "token"
    adapter._handle_inbound_session_timeout = AsyncMock()
    adapter.client.request_json = AsyncMock(
        return_value={"ret": -14, "errcode": 0, "errmsg": "timeout"}
    )

    await adapter._poll_inbound_updates()

    adapter._handle_inbound_session_timeout.assert_awaited_once()


@pytest.mark.asyncio
async def test_terminate_sends_notify_stop_after_start():
    adapter = _make_adapter()
    adapter.token = "token"
    adapter._notified_start = True
    adapter.client.notify_stop = AsyncMock(return_value={"ret": 0})
    adapter.client.notify_start = AsyncMock(return_value={"ret": 0})

    await adapter.terminate()

    adapter.client.notify_stop.assert_awaited_once()
    assert adapter._notified_start is False


@pytest.mark.asyncio
async def test_send_by_session_sends_record_as_voice():
    adapter = _make_adapter({"id": "weixin-oc-test", "weixin_oc_token": "token"})
    adapter._send_media_segment = AsyncMock(return_value=True)
    session = MessageSession(
        platform_name="weixin-oc-test",
        message_type=MessageType.FRIEND_MESSAGE,
        session_id="user-1",
    )

    await adapter.send_by_session(session, MessageChain([Record(file="voice.wav")]))

    adapter._send_media_segment.assert_awaited_once()
    sent_segment = adapter._send_media_segment.await_args.args[1]
    assert isinstance(sent_segment, Record)


@pytest.mark.asyncio
async def test_prepare_media_item_builds_voice_payload(tmp_path: Path):
    adapter = _make_adapter({"id": "weixin-oc-test", "weixin_oc_token": "token"})
    silk_path = tmp_path / "out.silk"
    silk_path.write_bytes(b"silk-bytes")
    adapter.client.request_json = AsyncMock(
        return_value={"upload_param": "param", "upload_full_url": "https://cdn/upload"}
    )
    adapter.client.upload_to_cdn = AsyncMock(return_value="enc-query")

    item = await adapter._prepare_media_item(
        "user-1",
        silk_path,
        adapter.VOICE_UPLOAD_TYPE,
        adapter.VOICE_ITEM_TYPE,
        "out.silk",
        playtime_ms=1500,
    )

    assert item["type"] == adapter.VOICE_ITEM_TYPE
    assert item["voice_item"]["encode_type"] == adapter.VOICE_ENCODE_SILK
    assert item["voice_item"]["sample_rate"] == adapter.VOICE_SAMPLE_RATE_HZ
    assert item["voice_item"]["playtime"] == 1500
    assert (
        adapter.client.request_json.await_args.kwargs["payload"]["media_type"]
        == adapter.VOICE_UPLOAD_TYPE
    )


@pytest.mark.asyncio
async def test_resolve_outbound_voice_encodes_silk(monkeypatch, tmp_path: Path):
    wav_path = tmp_path / "in.wav"
    wav_path.write_bytes(b"RIFF")
    adapter = _make_adapter()
    record = Record(file=str(wav_path))

    async def fake_convert_to_file_path(self: Record) -> str:
        return str(wav_path)

    async def fake_wav_to_tencent_silk(_wav: str, output_path: str) -> float:
        Path(output_path).write_bytes(b"silk")
        return 1.5

    monkeypatch.setattr(Record, "convert_to_file_path", fake_convert_to_file_path)
    monkeypatch.setattr(adapter, "_resolve_inbound_media_dir", lambda: tmp_path)
    monkeypatch.setattr(
        weixin_oc_adapter, "wav_to_tencent_silk", fake_wav_to_tencent_silk
    )

    resolved = await adapter._resolve_outbound_voice(record)

    assert resolved is not None
    silk_path, playtime_ms = resolved
    assert playtime_ms == 1500
    assert silk_path.read_bytes() == b"silk"


@pytest.mark.asyncio
async def test_send_to_session_chunks_long_text():
    adapter = _make_adapter({"id": "weixin-oc-test", "weixin_oc_token": "token"})
    adapter._context_tokens["user-1"] = "ctx"
    adapter._send_items_to_session = AsyncMock(return_value=True)
    text = "。".join(["块" * 2000, "尾" * 2000])

    sent = await adapter._send_to_session("user-1", text)

    assert sent is True
    assert adapter._send_items_to_session.await_count >= 2
    first_item = adapter._send_items_to_session.await_args_list[0].args[1][0]
    assert first_item["type"] == 1
    assert len(first_item["text_item"]["text"]) <= 4000


@pytest.mark.asyncio
async def test_send_by_session_sends_tool_call_start_item():
    adapter = _make_adapter({"id": "weixin-oc-test", "weixin_oc_token": "token"})
    adapter._context_tokens["user-1"] = "ctx"
    adapter._send_items_to_session = AsyncMock(return_value=True)
    session = MessageSession(
        platform_name="weixin-oc-test",
        message_type=MessageType.FRIEND_MESSAGE,
        session_id="user-1",
    )

    await adapter.send_by_session(
        session,
        MessageChain(type="tool_call").message("🔨 调用工具: search"),
    )

    item = adapter._send_items_to_session.await_args.args[1][0]
    assert item["type"] == TOOL_CALL_START_TYPE
    assert item["tool_call_start_item"]["tool_name"] == "search"


@pytest.mark.asyncio
async def test_send_by_session_sends_tool_call_result_item():
    adapter = _make_adapter({"id": "weixin-oc-test", "weixin_oc_token": "token"})
    adapter._context_tokens["user-1"] = "ctx"
    adapter._send_items_to_session = AsyncMock(return_value=True)
    session = MessageSession(
        platform_name="weixin-oc-test",
        message_type=MessageType.FRIEND_MESSAGE,
        session_id="user-1",
    )

    await adapter.send_by_session(
        session,
        MessageChain(type="tool_call").message(
            "🔨 调用工具: search\n📎 返回结果: done"
        ),
    )

    item = adapter._send_items_to_session.await_args.args[1][0]
    assert item["type"] == TOOL_CALL_RESULT_TYPE
    assert item["tool_call_result_item"]["status"] == "completed"


@pytest.mark.asyncio
async def test_inbound_poll_backs_off_after_consecutive_failures(monkeypatch):
    adapter = _make_adapter({"id": "weixin-oc-test", "weixin_oc_token": "token"})
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(weixin_oc_adapter.asyncio, "sleep", fake_sleep)
    await adapter._backoff_inbound_failure()
    await adapter._backoff_inbound_failure()
    await adapter._backoff_inbound_failure()

    assert sleeps == [2, 2, 30]
    assert adapter._inbound_consecutive_failures == 0


@pytest.mark.asyncio
async def test_send_streaming_flushes_when_min_chars_reached():
    adapter = _make_adapter({"id": "weixin-oc-test", "weixin_oc_token": "token"})
    adapter._context_tokens["user-1"] = "ctx"
    adapter._send_items_to_session = AsyncMock(return_value=True)
    event = _make_event(adapter)

    async def gen():
        yield MessageChain().message("a" * 120)
        yield MessageChain().message("b" * 120)

    await event.send_streaming(gen())

    assert adapter._send_items_to_session.await_count == 1
    sent_text = adapter._send_items_to_session.await_args.args[1][0]["text_item"][
        "text"
    ]
    assert sent_text == ("a" * 120) + ("b" * 120)


@pytest.mark.asyncio
async def test_send_streaming_idle_flush_keeps_later_chunks(monkeypatch):
    adapter = _make_adapter({"id": "weixin-oc-test", "weixin_oc_token": "token"})
    adapter._context_tokens["user-1"] = "ctx"
    adapter._send_items_to_session = AsyncMock(return_value=True)
    event = _make_event(adapter)
    monkeypatch.setattr(
        "astrbot.core.platform.sources.weixin_oc.weixin_oc_event.STREAM_IDLE_S",
        0.05,
    )

    async def gen():
        yield MessageChain().message("hello")
        await asyncio.sleep(0.12)
        yield MessageChain().message("world")

    result = await event.send_streaming(gen())

    assert adapter._send_items_to_session.await_count == 2
    texts = [
        call.args[1][0]["text_item"]["text"]
        for call in adapter._send_items_to_session.await_args_list
    ]
    assert texts == ["hello", "world"]
    assert result is not None


@pytest.mark.asyncio
async def test_send_streaming_break_flushes_before_direct_tool_send():
    adapter = _make_adapter({"id": "weixin-oc-test", "weixin_oc_token": "token"})
    adapter._context_tokens["user-1"] = "ctx"
    sent: list[str] = []

    async def fake_send_items(_user, items, **_kwargs):
        item = items[0]
        if item.get("type") == 1:
            sent.append(item["text_item"]["text"])
        else:
            sent.append(f"tool:{item['type']}")
        return True

    adapter._send_items_to_session = AsyncMock(side_effect=fake_send_items)
    event = _make_event(adapter, run_id="run-a")

    async def gen():
        yield MessageChain().message("prefix")
        yield MessageChain(type="break")
        await event.send(MessageChain(type="tool_call").message("🔨 调用工具: search"))
        yield MessageChain().message("suffix")

    await event.send_streaming(gen())

    assert sent == ["prefix", f"tool:{TOOL_CALL_START_TYPE}", "suffix"]


@pytest.mark.asyncio
async def test_send_streaming_empty_generator_does_not_mark_sent():
    adapter = _make_adapter({"id": "weixin-oc-test", "weixin_oc_token": "token"})
    event = _make_event(adapter)

    async def gen():
        for _ in ():
            yield MessageChain()

    result = await event.send_streaming(gen())

    assert result is None
    assert event._has_send_oper is False


@pytest.mark.asyncio
async def test_event_send_attaches_run_id_proactive_send_does_not():
    adapter = _make_adapter({"id": "weixin-oc-test", "weixin_oc_token": "token"})
    adapter._context_tokens["user-1"] = "ctx"
    payloads: list[dict] = []

    async def fake_request_json(*_args, **kwargs):
        payloads.append(kwargs.get("payload") or {})
        return {"ret": 0, "message_id": f"server-msg-{len(payloads)}"}

    adapter.client.request_json = fake_request_json
    event = _make_event(adapter, run_id="run-a")
    session = MessageSession(
        platform_name="weixin-oc-test",
        message_type=MessageType.FRIEND_MESSAGE,
        session_id="user-1",
    )

    await event.send(MessageChain().message("from-event"))
    await adapter.send_by_session(session, MessageChain().message("proactive"))

    assert payloads[0]["msg"]["run_id"] == "run-a"
    assert "run_id" not in payloads[1]["msg"]


@pytest.mark.asyncio
async def test_send_media_segment_unlinks_silk_temp_file(tmp_path: Path):
    adapter = _make_adapter({"id": "weixin-oc-test", "weixin_oc_token": "token"})
    silk_path = tmp_path / "out.silk"
    silk_path.write_bytes(b"silk")
    adapter._resolve_outbound_voice = AsyncMock(return_value=(silk_path, 1000))
    adapter._prepare_media_item = AsyncMock(return_value={"type": 3, "voice_item": {}})
    adapter._send_items_to_session = AsyncMock(return_value=True)

    await adapter._send_media_segment("user-1", Record(file="voice.wav"))

    assert silk_path.exists() is False


def _send_result_adapter(payload: dict) -> WeixinOCAdapter:
    adapter = _make_adapter({"id": "weixin-oc-test", "weixin_oc_token": "token"})
    adapter.account_id = "bot-account"
    adapter._context_tokens = {"user": "context-token"}
    adapter.client = AsyncMock()
    adapter.client.request_json.return_value = payload
    adapter._build_cache_components_from_items = lambda _items: []
    adapter._message_text_from_item_list = lambda _items, include_ref_text=False: "hi"
    adapter._cache_recent_message = lambda *args, **kwargs: None
    return adapter


@pytest.mark.asyncio
async def test_sendmessage_warns_when_success_has_no_message_id(monkeypatch):
    warning = Mock()
    cache = Mock()
    monkeypatch.setattr(weixin_oc_adapter.logger, "warning", warning)
    adapter = _send_result_adapter({"ret": 0})
    adapter._cache_recent_message = cache

    sent = await adapter._send_items_to_session(
        "user",
        [{"type": 1, "text_item": {"text": "hi"}}],
    )

    assert sent is False
    warning.assert_called_once()
    assert "without message_id" in warning.call_args.args[0]
    cache.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected_message_id"),
    [
        ({"ret": 0, "message_id": "wx-message-1"}, "wx-message-1"),
        ({"ret": 0, "msg_id": "wx-message-2"}, "wx-message-2"),
    ],
)
async def test_sendmessage_uses_returned_message_id_without_warning(
    monkeypatch, payload, expected_message_id
):
    warning = Mock()
    cached = []
    monkeypatch.setattr(weixin_oc_adapter.logger, "warning", warning)
    adapter = _send_result_adapter(payload)
    adapter._cache_recent_message = lambda *args, **kwargs: cached.append(kwargs)

    sent = await adapter._send_items_to_session(
        "user",
        [{"type": 1, "text_item": {"text": "hi"}}],
    )

    assert sent is True
    warning.assert_not_called()
    assert cached[0]["message_id"] == expected_message_id


@pytest.mark.asyncio
async def test_sendmessage_serializes_concurrent_sends_for_same_session():
    adapter = _send_result_adapter({"ret": 0, "message_id": "wx-1"})
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    active_requests = 0
    max_active_requests = 0

    async def request_json(*_args, **_kwargs):
        nonlocal active_requests, max_active_requests
        active_requests += 1
        max_active_requests = max(max_active_requests, active_requests)
        if active_requests == 1:
            first_started.set()
            await release_first.wait()
        active_requests -= 1
        return {"ret": 0, "message_id": "wx-1"}

    adapter.client.request_json = AsyncMock(side_effect=request_json)
    first = asyncio.create_task(
        adapter._send_items_to_session(
            "user",
            [{"type": 1, "text_item": {"text": "first"}}],
        )
    )
    await first_started.wait()
    second = asyncio.create_task(
        adapter._send_items_to_session(
            "user",
            [{"type": 1, "text_item": {"text": "second"}}],
        )
    )
    await asyncio.sleep(0)

    assert adapter.client.request_json.await_count == 1
    release_first.set()
    assert await asyncio.gather(first, second) == [True, True]
    assert max_active_requests == 1


@pytest.mark.asyncio
async def test_sendmessage_retries_retryable_error_with_same_payload(monkeypatch):
    adapter = _send_result_adapter({})
    adapter._save_account_state = AsyncMock()
    adapter.client.request_json = AsyncMock(
        side_effect=[
            {"ret": -2, "errcode": 0, "errmsg": "prepare failed"},
            {"ret": 0, "message_id": "wx-1"},
        ]
    )
    sleep = AsyncMock()
    monkeypatch.setattr(weixin_oc_adapter.asyncio, "sleep", sleep)

    sent = await adapter._send_items_to_session(
        "user",
        [{"type": 1, "text_item": {"text": "hi"}}],
    )

    assert sent is True
    assert adapter.client.request_json.await_count == 2
    sleep.assert_awaited_once_with(WeixinOCAdapter.SENDMESSAGE_RETRY_DELAYS_S[0])
    payloads = [
        call.kwargs["payload"] for call in adapter.client.request_json.await_args_list
    ]
    assert payloads[0] == payloads[1]
    adapter._save_account_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_sendmessage_retry_uses_refreshed_context_token(monkeypatch):
    adapter = _send_result_adapter({})
    adapter._save_account_state = AsyncMock()
    responses = iter(
        [
            {"ret": -2, "errcode": 0, "errmsg": "prepare failed"},
            {"ret": 0, "message_id": "wx-1"},
        ]
    )
    sent_tokens: list[str] = []

    async def fake_request_json(*_args, **kwargs):
        sent_tokens.append(kwargs["payload"]["msg"]["context_token"])
        return next(responses)

    adapter.client.request_json = AsyncMock(side_effect=fake_request_json)

    async def refresh_context(_delay):
        adapter._context_tokens["user"] = "refreshed-context-token"

    sleep = AsyncMock(side_effect=refresh_context)
    monkeypatch.setattr(weixin_oc_adapter.asyncio, "sleep", sleep)

    sent = await adapter._send_items_to_session(
        "user",
        [{"type": 1, "text_item": {"text": "hi"}}],
    )

    assert sent is True
    assert sent_tokens == ["context-token", "refreshed-context-token"]
    assert adapter._context_tokens["user"] == "refreshed-context-token"
    adapter._save_account_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_sendmessage_retry_stops_when_session_timeout_clears_tokens(monkeypatch):
    adapter = _send_result_adapter({})
    adapter._save_account_state = AsyncMock()
    adapter.client.request_json = AsyncMock(
        return_value={"ret": -2, "errcode": 0, "errmsg": "prepare failed"}
    )

    async def simulate_timeout(_delay):
        adapter.token = None
        adapter._context_tokens.clear()

    sleep = AsyncMock(side_effect=simulate_timeout)
    monkeypatch.setattr(weixin_oc_adapter.asyncio, "sleep", sleep)

    sent = await adapter._send_items_to_session(
        "user",
        [{"type": 1, "text_item": {"text": "hi"}}],
    )

    assert sent is False
    assert adapter.client.request_json.await_count == 1
    sleep.assert_awaited_once()


@pytest.mark.asyncio
async def test_sendmessage_retry_stops_when_context_token_removed(monkeypatch):
    adapter = _send_result_adapter({})
    adapter._save_account_state = AsyncMock()
    adapter.client.request_json = AsyncMock(
        return_value={"ret": -2, "errcode": 0, "errmsg": "prepare failed"}
    )

    async def clear_context(_delay):
        adapter._context_tokens.clear()

    sleep = AsyncMock(side_effect=clear_context)
    monkeypatch.setattr(weixin_oc_adapter.asyncio, "sleep", sleep)

    sent = await adapter._send_items_to_session(
        "user",
        [{"type": 1, "text_item": {"text": "hi"}}],
    )

    assert sent is False
    assert adapter.client.request_json.await_count == 1
    sleep.assert_awaited_once()


@pytest.mark.asyncio
async def test_sendmessage_retry_exhaustion_invalidates_stale_context_token(
    monkeypatch,
):
    attempts = len(WeixinOCAdapter.SENDMESSAGE_RETRY_DELAYS_S) + 1
    adapter = _send_result_adapter({})
    adapter._save_account_state = AsyncMock()
    adapter.client.request_json = AsyncMock(
        return_value={"ret": -2, "errcode": 0, "errmsg": "prepare failed"}
    )
    sleep = AsyncMock()
    monkeypatch.setattr(weixin_oc_adapter.asyncio, "sleep", sleep)

    sent = await adapter._send_items_to_session(
        "user",
        [{"type": 1, "text_item": {"text": "hi"}}],
    )

    assert sent is False
    assert adapter.client.request_json.await_count == attempts
    assert sleep.await_count == len(WeixinOCAdapter.SENDMESSAGE_RETRY_DELAYS_S)
    assert "user" not in adapter._context_tokens
    assert adapter._context_tokens_revision == 1
    assert adapter._context_tokens_dirty is True
    adapter._save_account_state.assert_awaited_once()


@pytest.mark.asyncio
async def test_sendmessage_retry_exhaustion_invalidates_last_attempted_refreshed_context(
    monkeypatch,
):
    adapter = _send_result_adapter({})
    adapter._save_account_state = AsyncMock()
    adapter.client.request_json = AsyncMock(
        return_value={"ret": -2, "errcode": 0, "errmsg": "prepare failed"}
    )

    async def refresh_context(_delay):
        adapter._context_tokens["user"] = "refreshed-context-token"

    sleep = AsyncMock(side_effect=refresh_context)
    monkeypatch.setattr(weixin_oc_adapter.asyncio, "sleep", sleep)

    sent = await adapter._send_items_to_session(
        "user",
        [{"type": 1, "text_item": {"text": "hi"}}],
    )

    assert sent is False
    assert "user" not in adapter._context_tokens
    assert adapter._context_tokens_revision == 1
    assert adapter._context_tokens_dirty is True
    adapter._save_account_state.assert_awaited_once()


@pytest.mark.asyncio
async def test_sendmessage_retry_exhaustion_keeps_context_refreshed_during_final_request(
    monkeypatch,
):
    adapter = _send_result_adapter({})
    adapter._save_account_state = AsyncMock()
    attempts = len(WeixinOCAdapter.SENDMESSAGE_RETRY_DELAYS_S) + 1
    call_count = 0

    async def request_with_refresh(*_args, **_kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == attempts:
            adapter._context_tokens["user"] = "newer-context-token"
        return {"ret": -2, "errcode": 0, "errmsg": "prepare failed"}

    adapter.client.request_json = AsyncMock(side_effect=request_with_refresh)
    sleep = AsyncMock()
    monkeypatch.setattr(weixin_oc_adapter.asyncio, "sleep", sleep)

    sent = await adapter._send_items_to_session(
        "user",
        [{"type": 1, "text_item": {"text": "hi"}}],
    )

    assert sent is False
    assert adapter._context_tokens["user"] == "newer-context-token"
    assert adapter._context_tokens_revision == 0
    adapter._save_account_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_sendmessage_does_not_retry_non_retryable_error(monkeypatch):
    adapter = _send_result_adapter({})
    adapter._save_account_state = AsyncMock()
    adapter.client.request_json = AsyncMock(
        return_value={"ret": 0, "errcode": 40003, "errmsg": "invalid user"}
    )
    sleep = AsyncMock()
    monkeypatch.setattr(weixin_oc_adapter.asyncio, "sleep", sleep)

    sent = await adapter._send_items_to_session(
        "user",
        [{"type": 1, "text_item": {"text": "hi"}}],
    )

    assert sent is False
    assert adapter.client.request_json.await_count == 1
    sleep.assert_not_awaited()
    assert adapter._context_tokens["user"] == "context-token"
    adapter._save_account_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_weixin_oc_media_send_reports_text_failure():
    adapter = _make_adapter({"id": "weixin-oc-test", "weixin_oc_token": "token"})
    adapter._resolve_media_file_path = AsyncMock(return_value=Path("image.png"))
    adapter._prepare_media_item = AsyncMock(return_value={"type": 2})
    adapter._send_items_to_session = AsyncMock(side_effect=[False, True])

    sent = await adapter._send_media_segment("user", Image(file="image.png"), text="hi")

    assert sent is False
    assert adapter._send_items_to_session.await_count == 2


def test_weixin_oc_create_event_does_not_promote_roles():
    adapter = _make_adapter()
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.session_id = "user-1"
    message.sender = MessageMember("user-1", "tester")
    message.raw_message = {"role": "admin"}
    message.message_str = "hello"
    message.message = []
    event = adapter.create_event(message)
    assert event.platform_member_role == "member"
    assert event.platform_role_source == "none"


def _login_session(**overrides):
    values = {
        "session_key": "session-1",
        "qrcode": "qr-1",
        "qrcode_img_content": "img",
        "started_at": time.time(),
        "login_status": "verification_required",
    }
    values.update(overrides)
    return weixin_oc_adapter.OpenClawLoginSession(**values)


def test_submit_login_code_validates_active_session_and_digits():
    adapter = _make_adapter()
    assert adapter.submit_login_code("session-1", "1234") is False

    session = _login_session(error="old error", code_rejected=True)
    adapter._login_session = session

    assert adapter.submit_login_code("other-session", "1234") is False
    assert adapter.submit_login_code("session-1", "12a") is False
    assert adapter.submit_login_code("session-1", "１２") is False
    assert adapter.submit_login_code("session-1", "0123") is True
    assert session.login_status == "verifying"
    assert session.verify_code == "0123"
    assert session.error is None
    assert session.code_rejected is False

    session.login_status = "pending"
    assert adapter.submit_login_code("session-1", "1234") is False


def test_submit_login_code_rejects_expired_session():
    adapter = _make_adapter()
    adapter._login_session = _login_session(started_at=time.time() - 301)

    assert adapter.submit_login_code("session-1", "1234") is False


def test_get_stats_reports_login_state():
    adapter = _make_adapter()
    assert adapter.get_stats()["weixin_oc"]["login_status"] is None
    assert adapter.get_stats()["weixin_oc"]["code_rejected"] is False

    adapter._login_session = _login_session(
        login_status="verification_required",
        code_rejected=True,
    )

    stats = adapter.get_stats()["weixin_oc"]
    assert stats["login_status"] == "verification_required"
    assert stats["code_rejected"] is True
    assert stats["qr_session_key"] == "session-1"
    assert stats["qr_status"] == "wait"


@pytest.mark.asyncio
async def test_poll_qr_status_handles_retry_and_verification(monkeypatch):
    adapter = _make_adapter()
    session = _login_session(
        login_status="verifying",
        verify_code="1234",
    )
    adapter._login_session = session
    poll = AsyncMock(
        return_value={"status": "retry", "qr_status": "wait"},
    )
    monkeypatch.setattr(weixin_oc_adapter, "poll_weixin_oc_login_once", poll)

    await adapter._poll_qr_status(session)

    assert session.login_status == "verification_required"
    assert session.verify_code == ""
    assert session.code_rejected is False
    assert session.error == "WeChat login temporarily unavailable. Please try again."
    assert poll.await_args.kwargs == {
        "platform_config": adapter.config,
        "qrcode": "qr-1",
        "redirect_host": "",
        "verify_code": "1234",
    }

    session.login_status = "verifying"
    session.verify_code = "1234"
    poll.return_value = {
        "status": "verification_required",
        "qr_status": "need_verifycode",
    }

    await adapter._poll_qr_status(session)

    assert session.login_status == "verification_required"
    assert session.code_rejected is True
    assert session.verify_code == ""

    session.login_status = "verification_required"
    await adapter._poll_qr_status(session)
    assert poll.await_count == 2


@pytest.mark.asyncio
async def test_poll_qr_status_tracks_redirect_and_confirmed_login(monkeypatch):
    adapter = _make_adapter({"id": "weixin-oc-test"})
    adapter.runtime_config = RuntimeConfig(adapter.config, committed=True)
    adapter._save_account_state = AsyncMock()
    session = _login_session(login_status="pending")
    adapter._login_session = session
    poll = AsyncMock(
        return_value={
            "status": "pending",
            "qr_status": "scaned_but_redirect",
            "redirect_host": "ilink-b.weixin.qq.com",
        }
    )
    monkeypatch.setattr(weixin_oc_adapter, "poll_weixin_oc_login_once", poll)

    await adapter._poll_qr_status(session)

    assert session.redirect_host == "ilink-b.weixin.qq.com"
    assert session.status == "scaned_but_redirect"
    assert session.login_status == "pending"

    poll.return_value = {
        "status": "created",
        "qr_status": "confirmed",
        "weixin_oc_token": "token-1",
        "weixin_oc_account_id": "bot-id",
        "weixin_oc_base_url": "https://ilink-b.weixin.qq.com",
        "weixin_oc_user_id": "user-id",
    }

    await adapter._poll_qr_status(session)

    assert session.bot_token == "token-1"
    assert session.account_id == "bot-id"
    assert session.base_url == "https://ilink-b.weixin.qq.com"
    assert session.user_id == "user-id"
    assert adapter.token == "token-1"
    assert adapter.account_id == "bot-id"
    assert adapter.base_url == "https://ilink-b.weixin.qq.com"
    adapter._save_account_state.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", ["expired", "verification_blocked"])
async def test_poll_qr_status_refreshes_terminal_qr_until_limit(
    monkeypatch,
    terminal_status,
):
    adapter = _make_adapter()
    session = _login_session(login_status="pending")
    adapter._login_session = session
    adapter._start_login_session = AsyncMock(
        return_value=_login_session(session_key="session-2", login_status="pending")
    )
    poll = AsyncMock(
        return_value={
            "status": terminal_status,
            "qr_status": terminal_status,
            "message": "message",
        }
    )
    monkeypatch.setattr(weixin_oc_adapter, "poll_weixin_oc_login_once", poll)

    for count in range(1, 4):
        adapter._qr_expired_count = count - 1
        await adapter._poll_qr_status(session)
        assert adapter._start_login_session.await_count == count

    adapter._qr_expired_count = 3
    await adapter._poll_qr_status(session)

    assert session.login_status == "error"
    assert (
        session.error
        == "QR login retry limit reached. Restart the adapter to try again."
    )
