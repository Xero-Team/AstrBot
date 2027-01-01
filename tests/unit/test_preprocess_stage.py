import asyncio
import base64
import wave
from io import BytesIO
from types import SimpleNamespace

import pytest

from astrbot.core.message.components import Image, Plain, Record, Reply
from astrbot.core.pipeline.preprocess_stage import stage as preprocess_stage
from astrbot.core.pipeline.preprocess_stage.stage import (
    PreProcessStage,
    _split_path_mapping,
)
from astrbot.core.utils import media_utils


class FakeEvent:
    def __init__(self, message):
        self.message_obj = SimpleNamespace(message=message, message_str="")
        self.message_str = ""
        self._extras: dict[str, object] = {}
        self.unified_msg_origin = "test:session"
        self.temporary_local_files: list[str] = []
        self.reactions: list[str] = []
        self._media = media_utils.EventMediaStore()

    def get_platform_name(self):
        return "test"

    def get_messages(self):
        return self.message_obj.message

    def get_extra(self, key: str, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key: str, value) -> None:
        self._extras[key] = value

    def track_temporary_local_file(self, path: str, *, own_media: bool = True) -> None:
        if path not in self.temporary_local_files:
            self.temporary_local_files.append(path)
        if path and own_media:
            self._media.register_owned_path(path)

    def untrack_temporary_local_file(self, path: str) -> None:
        if path in self.temporary_local_files:
            self.temporary_local_files.remove(path)

    async def react(self, emoji: str) -> None:
        self.reactions.append(emoji)


def _stage(**settings) -> PreProcessStage:
    stage = PreProcessStage()
    stage.config = settings
    stage.platform_settings = settings.get("platform_settings", {})
    stage.stt_settings = settings.get("provider_stt_settings", {"enable": False})
    stage.ctx = SimpleNamespace(
        execution_context=SimpleNamespace(get_using_stt_provider=lambda _umo: None)
    )
    return stage


@pytest.mark.asyncio
async def test_preprocess_preserves_image_formats_without_tracking_temp_files(
    tmp_path, monkeypatch
):
    from PIL import Image as PILImage

    temp_dir = tmp_path / "temp"
    monkeypatch.setattr(media_utils, "get_astrbot_temp_path", lambda: str(temp_dir))
    monkeypatch.setattr(
        preprocess_stage,
        "get_astrbot_temp_path",
        lambda: str(temp_dir),
    )
    main_image_buffer = BytesIO()
    PILImage.new("RGBA", (2, 2), (255, 0, 0, 128)).save(
        main_image_buffer,
        format="PNG",
    )
    main_image_ref = (
        "data:image/png;base64,"
        + base64.b64encode(main_image_buffer.getvalue()).decode()
    )

    reply_image_buffer = BytesIO()
    PILImage.new("RGB", (2, 2), (0, 255, 0)).save(
        reply_image_buffer,
        format="GIF",
        save_all=True,
        append_images=[PILImage.new("RGB", (2, 2), (0, 0, 255))],
        duration=100,
        loop=0,
    )
    reply_image_ref = (
        "data:image/gif;base64,"
        + base64.b64encode(reply_image_buffer.getvalue()).decode()
    )

    reply_image = Image(file=reply_image_ref)
    event = FakeEvent(
        [
            Image(file=main_image_ref),
            Reply(
                id="reply-1",
                chain=[Plain(text="quoted"), reply_image],
                sender_nickname="Alice",
                message_str="quoted",
            ),
        ]
    )
    stage = _stage()

    await stage.process(event)

    main_image = event.get_messages()[0]
    assert isinstance(main_image, Image)
    assert main_image.file == main_image.path == main_image.url
    assert main_image.file.endswith(".png")
    assert main_image.file not in event.temporary_local_files
    with PILImage.open(main_image.file) as processed_img:
        assert processed_img.format == "PNG"
        assert processed_img.getpixel((0, 0))[3] == 128

    assert reply_image.file == reply_image.path == reply_image.url
    assert reply_image.file.endswith(".gif")
    assert reply_image.file not in event.temporary_local_files
    with PILImage.open(reply_image.file) as processed_img:
        assert processed_img.format == "GIF"
        assert processed_img.is_animated
        assert processed_img.n_frames == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("quoted", [False, True])
@pytest.mark.parametrize("source_kind", ["png", "jpeg", "invalid"])
async def test_preprocess_image_cleanup_preserves_usable_file(
    tmp_path, monkeypatch, quoted, source_kind
):
    from pathlib import Path

    from PIL import Image as PILImage

    from astrbot.core.platform.astr_message_event import AstrMessageEvent

    monkeypatch.setattr(media_utils, "get_astrbot_temp_path", lambda: str(tmp_path))
    monkeypatch.setattr(
        preprocess_stage,
        "get_astrbot_temp_path",
        lambda: str(tmp_path),
    )
    source_path = tmp_path / f"source.{source_kind}"
    if source_kind == "invalid":
        source_path.write_bytes(b"not an image")
    else:
        PILImage.new("RGB", (2, 2), (255, 0, 0)).save(source_path)

    image = Image.fromFileSystem(str(source_path))
    event = FakeEvent([Reply(id="reply-1", chain=[image])] if quoted else [image])
    stage = _stage()

    await stage.process(event)

    assert event.temporary_local_files == []
    if source_kind != "invalid":
        assert image.file == image.path == image.url == str(source_path)

    AstrMessageEvent.cleanup_temporary_local_files(
        SimpleNamespace(
            _temporary_local_files=event.temporary_local_files,
            message_obj=SimpleNamespace(),
        )
    )
    assert source_path.exists()
    assert Path(await image.convert_to_file_path()).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("quoted", [False, True])
async def test_preprocess_image_cleanup_removes_invalid_materialized_file(
    tmp_path, monkeypatch, quoted
):
    from pathlib import Path

    monkeypatch.setattr(media_utils, "get_astrbot_temp_path", lambda: str(tmp_path))
    monkeypatch.setattr(
        preprocess_stage, "get_astrbot_temp_path", lambda: str(tmp_path)
    )
    reference = "data:image/png;base64," + base64.b64encode(b"not an image").decode()
    image = Image(file=reference)
    event = FakeEvent([Reply(id="reply-1", chain=[image])] if quoted else [image])

    await _stage().process(event)

    materialized = [path for path in tmp_path.iterdir() if path.is_file()]
    assert materialized
    assert image.file == reference
    assert event.temporary_local_files
    assert not any(event._media.owns_path(path) for path in materialized)
    for path in list(event.temporary_local_files):
        Path(path).unlink(missing_ok=True)
    assert not [path for path in materialized if path.exists()]


@pytest.mark.asyncio
async def test_preprocess_owns_materialized_image_after_sniff(tmp_path, monkeypatch):
    from pathlib import Path

    from PIL import Image as PILImage

    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    monkeypatch.setattr(media_utils, "get_astrbot_temp_path", lambda: str(temp_dir))
    monkeypatch.setattr(
        preprocess_stage,
        "get_astrbot_temp_path",
        lambda: str(temp_dir),
    )
    buffer = BytesIO()
    PILImage.new("RGB", (2, 2), (255, 0, 0)).save(buffer, format="PNG")
    reference = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
    image = Image(file=reference)
    event = FakeEvent([image])

    await _stage().process(event)

    assert Path(image.file).exists()
    assert event._media.owns_path(image.file)


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [False, True])
async def test_preprocess_owns_existing_local_image_only_when_declared(
    tmp_path,
    monkeypatch,
    declared: bool,
):
    from PIL import Image as PILImage

    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    monkeypatch.setattr(media_utils, "get_astrbot_temp_path", lambda: str(temp_dir))
    monkeypatch.setattr(
        preprocess_stage,
        "get_astrbot_temp_path",
        lambda: str(temp_dir),
    )
    existing = tmp_path / "existing_photo.png"
    PILImage.new("RGB", (2, 2), (0, 255, 0)).save(existing)
    event = FakeEvent([Image.fromFileSystem(existing)])
    if declared:
        event.message_obj.temporary_file_paths = [str(existing)]

    await _stage().process(event)

    assert event._media.owns_path(existing) is declared


@pytest.mark.asyncio
async def test_preprocess_does_not_own_undeclared_arbitrary_local_image(
    tmp_path,
    monkeypatch,
):
    from PIL import Image as PILImage

    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata

    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    monkeypatch.setattr(media_utils, "get_astrbot_temp_path", lambda: str(temp_dir))
    monkeypatch.setattr(
        preprocess_stage,
        "get_astrbot_temp_path",
        lambda: str(temp_dir),
    )
    host_image = tmp_path / "credential.png"
    PILImage.new("RGB", (2, 2), (0, 0, 0)).save(host_image)
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.self_id = "bot"
    message.session_id = "user"
    message.message_id = "1"
    message.sender = MessageMember("user", "user")
    message.message = [Image(file=str(host_image), url=str(host_image))]
    message.message_str = "photo"
    event = AstrMessageEvent(
        "photo",
        message,
        PlatformMetadata(name="test", description="test", id="test"),
        "user",
    )

    await _stage().process(event)

    assert not event._media.owns_path(host_image)
    assert event._media.owned_paths() == ()


@pytest.mark.asyncio
async def test_preprocess_does_not_own_invalid_declared_image(tmp_path, monkeypatch):
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    monkeypatch.setattr(media_utils, "get_astrbot_temp_path", lambda: str(temp_dir))
    monkeypatch.setattr(
        preprocess_stage,
        "get_astrbot_temp_path",
        lambda: str(temp_dir),
    )
    invalid = tmp_path / "declared.png"
    invalid.write_bytes(b"not an image")
    event = FakeEvent([Image.fromFileSystem(invalid)])
    event.message_obj.temporary_file_paths = [str(invalid)]

    await _stage().process(event)

    assert not event._media.owns_path(invalid)


@pytest.mark.asyncio
async def test_preprocess_path_mapping_accepts_file_uri(tmp_path):
    from PIL import Image as PILImage

    source_root = tmp_path / "source"
    target_root = tmp_path / "target"
    source_root.mkdir()
    target_root.mkdir()
    source_image = source_root / "photo.jpg"
    target_image = target_root / "photo.jpg"
    PILImage.new("RGB", (2, 2), (255, 0, 0)).save(target_image)
    event = FakeEvent([Image(file="", url=source_image.as_uri())])
    stage = _stage(platform_settings={"path_mapping": [f"{source_root}:{target_root}"]})

    await stage.process(event)

    image = event.get_messages()[0]
    assert isinstance(image, Image)
    assert image.file == image.path == image.url == str(target_image)


@pytest.mark.asyncio
async def test_preprocess_path_mapping_accepts_windows_source_to_posix_target(
    tmp_path,
):
    from PIL import Image as PILImage

    target_root = tmp_path / "target"
    target_root.mkdir()
    target_image = target_root / "photo.jpg"
    PILImage.new("RGB", (2, 2), (255, 0, 0)).save(target_image)

    source_prefix = r"C:\remote\media"
    event = FakeEvent([Image(file="", url=f"{source_prefix}/photo.jpg")])
    stage = _stage(
        platform_settings={"path_mapping": [f"{source_prefix}:{target_root}"]}
    )

    await stage.process(event)

    image = event.get_messages()[0]
    assert isinstance(image, Image)
    assert image.file == image.path == image.url == str(target_image)


@pytest.mark.asyncio
async def test_pre_ack_emoji_only_reacts_for_awakened_supported_platform(monkeypatch):
    event = FakeEvent([Plain("hello")])
    event.set_extra("should_run_llm", True)
    monkeypatch.setattr(event, "get_platform_name", lambda: "telegram")
    stage = _stage(
        platform_specific={
            "telegram": {"pre_ack_emoji": {"enable": True, "emojis": ["👍"]}}
        }
    )

    await stage.process(event)

    assert event.reactions == ["👍"]


@pytest.mark.asyncio
async def test_pre_ack_emoji_failure_does_not_interrupt_preprocessing(
    caplog, monkeypatch
):
    event = FakeEvent([Plain("hello")])
    event.set_extra("should_run_llm", True)
    monkeypatch.setattr(event, "get_platform_name", lambda: "discord")

    async def fail_react(_: str) -> None:
        raise RuntimeError("reaction unavailable")

    monkeypatch.setattr(event, "react", fail_react)
    stage = _stage(
        platform_specific={
            "discord": {"pre_ack_emoji": {"enable": True, "emojis": ["👍"]}}
        }
    )

    await stage.process(event)

    assert "预回应表情发送失败" in caplog.text


def test_split_path_mapping_windows_source_to_posix_target():
    assert _split_path_mapping(r"C:\remote\media:/tmp/target") == (
        r"C:\remote\media",
        "/tmp/target",
    )


def test_path_mapping_handles_windows_posix_invalid_entries_and_first_prefix_only(
    caplog,
):
    windows_image = Image(file="", url=r"C:\source\C:\source\photo.jpg")
    posix_record = Record(file="", url="/source/source/voice.wav")
    stage = _stage(
        platform_settings={
            "path_mapping": [
                "invalid",
                r"C:\source:D:\target",
                "/source:/target",
            ]
        }
    )

    stage._apply_path_mappings([windows_image, posix_record])

    assert windows_image.url == r"D:\target\C:\source\photo.jpg"
    assert posix_record.url == "/target/source/voice.wav"
    assert "无效的路径映射配置" in caplog.text


@pytest.mark.asyncio
async def test_record_normalization_tracks_top_level_and_reply_temp_files(
    tmp_path, monkeypatch
):
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    top_source = temp_dir / "top-source.wav"
    reply_source = temp_dir / "reply-source.wav"
    top_target = temp_dir / "top.wav"
    reply_target = temp_dir / "reply.wav"
    for path in (top_source, reply_source, top_target, reply_target):
        path.touch()
    monkeypatch.setattr(
        preprocess_stage, "get_astrbot_temp_path", lambda: str(temp_dir)
    )

    top = Record(file="top")
    reply_record = Record(file="reply")

    async def record_path(self):
        return str(top_source if self is top else reply_source)

    async def wav(path: str) -> str:
        return str(top_target if path == str(top_source) else reply_target)

    monkeypatch.setattr(Record, "convert_to_file_path", record_path)
    monkeypatch.setattr(preprocess_stage, "ensure_wav", wav)
    event = FakeEvent([top, Reply(id="r", chain=[reply_record])])

    await _stage().process(event)

    assert top.file == top.path == str(top_target)
    assert reply_record.file == reply_record.path == str(reply_target)
    assert set(event.temporary_local_files) == {
        str(path.resolve())
        for path in (top_source, reply_source, top_target, reply_target)
    }


@pytest.mark.asyncio
async def test_image_normalization_failure_redacts_original_media_reference(
    caplog, monkeypatch
):
    image = Image(file="", url="https://secret.example/private/token.jpg")

    async def fail_conversion(self) -> str:
        raise RuntimeError("download failed")

    monkeypatch.setattr(Image, "convert_to_file_path", fail_conversion)

    await _stage().process(FakeEvent([image]))

    assert "Image processing failed" in caplog.text
    assert "https://secret.example/private/token.jpg" not in caplog.text


@pytest.mark.asyncio
async def test_stt_replaces_top_level_and_reply_records_and_updates_message_strings(
    monkeypatch,
):
    top = Record(file="top")
    reply_record = Record(file="reply")
    event = FakeEvent([top, Reply(id="r", chain=[reply_record])])
    calls = 0

    async def record_path(self) -> str:
        return f"/{self.file}.wav"

    class Provider:
        async def get_text(self, *, audio_url: str) -> str:
            nonlocal calls
            calls += 1
            return "top text" if calls == 1 else "reply text"

    monkeypatch.setattr(Record, "convert_to_file_path", record_path)
    stage = _stage(provider_stt_settings={"enable": True})
    stage.ctx.execution_context.get_using_stt_provider = lambda _umo: Provider()

    await stage.process(event)

    assert isinstance(event.get_messages()[0], Plain)
    assert isinstance(event.get_messages()[1].chain[0], Plain)
    assert event.get_messages()[1].chain[0].text == "reply text"
    assert event.message_str == event.message_obj.message_str == "top text"
    assert event.get_extra("_quoted_voice_transcript") is None


@pytest.mark.asyncio
async def test_stt_retries_missing_file_and_keeps_message_on_non_retryable_error(
    monkeypatch,
):
    record = Record(file="voice")
    event = FakeEvent([record])
    calls = 0

    async def record_path(self) -> str:
        return "/voice.wav"

    class Provider:
        async def get_text(self, *, audio_url: str) -> str:
            nonlocal calls
            calls += 1
            if calls < 3:
                raise FileNotFoundError
            raise RuntimeError("provider failure")

    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(Record, "convert_to_file_path", record_path)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    stage = _stage(provider_stt_settings={"enable": True})
    stage.ctx.execution_context.get_using_stt_provider = lambda _umo: Provider()

    await stage.process(event)

    assert calls == 3
    assert event.get_messages()[0] is record


@pytest.mark.asyncio
async def test_stt_without_provider_keeps_current_message(monkeypatch):
    record = Record(file="voice")
    event = FakeEvent([record])
    stage = _stage(provider_stt_settings={"enable": True})
    stage.ctx.execution_context.get_using_stt_provider = lambda _umo: None

    await stage.process(event)

    assert event.get_messages()[0] is record


@pytest.mark.asyncio
async def test_preprocess_stt_does_not_log_transcription(tmp_path, caplog, monkeypatch):
    audio_path = tmp_path / "voice.wav"
    with wave.open(str(audio_path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(16000)
        wav_file.writeframes(b"\x00\x00" * 160)

    async def record_path(self) -> str:
        return str(audio_path)

    class Provider:
        async def get_text(self, *, audio_url: str) -> str:
            assert audio_url == str(audio_path)
            return "private transcription"

    monkeypatch.setattr(Record, "convert_to_file_path", record_path)
    event = FakeEvent([Record(file=str(audio_path))])
    stage = _stage(provider_stt_settings={"enable": True})
    stage.ctx.execution_context.get_using_stt_provider = lambda _umo: Provider()

    await stage.process(event)

    assert isinstance(event.get_messages()[0], Plain)
    assert event.get_messages()[0].text == "private transcription"
    assert "private transcription" not in caplog.text


@pytest.mark.asyncio
async def test_preprocess_stt_propagates_cancellation(tmp_path, monkeypatch):
    audio_path = tmp_path / "voice.wav"
    with wave.open(str(audio_path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(16000)
        wav_file.writeframes(b"\x00\x00" * 160)

    async def record_path(self) -> str:
        return str(audio_path)

    class Provider:
        async def get_text(self, *, audio_url: str) -> str:
            raise asyncio.CancelledError

    monkeypatch.setattr(Record, "convert_to_file_path", record_path)
    event = FakeEvent([Record(file=str(audio_path))])
    stage = _stage(provider_stt_settings={"enable": True})
    stage.ctx.execution_context.get_using_stt_provider = lambda _umo: Provider()

    with pytest.raises(asyncio.CancelledError):
        await stage.process(event)
