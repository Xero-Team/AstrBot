import copy
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import astrbot.core.provider.sources.stepfun_tts_api_source as stepfun_tts_source
from astrbot.core.config.default import CONFIG_METADATA_2
from astrbot.core.provider.catalog import ProviderCatalog
from astrbot.core.provider.entities import ProviderType
from astrbot.core.provider.manager import ProviderManager
from astrbot.core.provider.provider_modules import PROVIDER_MODULES
from astrbot.core.provider.sources.stepfun_tts_api_source import (
    ProviderStepFunTTSAPI,
    StepFunTTSError,
)
from astrbot.core.tools.function_tool_manager import FunctionToolManager
from astrbot.core.utils.network_utils import (
    create_proxy_client as real_create_proxy_client,
)

pytestmark = pytest.mark.provider

TEST_WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 16


class _ConfigWithAsyncSave(dict):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.save_config_async = AsyncMock(return_value=True)


def _build_manager(config: dict) -> ProviderManager:
    default_conf = _ConfigWithAsyncSave(config)
    acm = SimpleNamespace(
        confs={"default": default_conf},
        get_conf=lambda _umo=None: default_conf,
        default_conf=default_conf,
    )
    return ProviderManager(
        acm,
        prompt_mgr=SimpleNamespace(default_prompt="default"),
        preferences=AsyncMock(),
        catalog=ProviderCatalog(),
        tools=FunctionToolManager(),
    )


def _use_mock_transport(provider: ProviderStepFunTTSAPI, handler) -> None:
    provider.client._transport = httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_stepfun_tts_request_writes_wav(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    provider = ProviderStepFunTTSAPI(
        {
            "api_key": "test-key",
            "api_base": "https://api.stepfun.test/v1/",
            "model": "stepaudio-3-tts",
            "stepfun-tts-voice": "wenrounvsheng",
            "timeout": "15",
            "custom_headers": {"X-Trace-Id": "trace-1"},
            "proxy_mode": "direct",
        },
        {},
    )
    assert provider.client.headers["authorization"] == "Bearer test-key"
    assert provider.client.headers["x-trace-id"] == "trace-1"
    assert provider.client.timeout == httpx.Timeout(15.0)
    captured = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["authorization"] = request.headers["Authorization"]
        captured["trace"] = request.headers["X-Trace-Id"]
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, content=TEST_WAV)

    _use_mock_transport(provider, handler)

    path = await provider.get_audio("hello")

    assert captured == {
        "url": "https://api.stepfun.test/v1/audio/speech",
        "authorization": "Bearer test-key",
        "trace": "trace-1",
        "body": {
            "model": "stepaudio-3-tts",
            "input": "hello",
            "voice": "wenrounvsheng",
            "response_format": "wav",
        },
    }
    assert path.startswith(str(tmp_path / "data" / "temp"))
    assert (tmp_path / "data" / "temp" / path.rsplit("/", 1)[-1]).read_bytes() == (
        TEST_WAV
    )
    await provider.terminate()
    assert provider.client.is_closed


@pytest.mark.asyncio
async def test_stepfun_tts_client_applies_proxy_headers_and_timeout(monkeypatch):
    captured = {}

    def spy_create_proxy_client(
        provider_label,
        provider_config=None,
        headers=None,
        **kwargs,
    ):
        captured["label"] = provider_label
        captured["provider_config"] = provider_config
        captured["headers"] = headers
        return real_create_proxy_client(
            provider_label,
            provider_config,
            headers=headers,
            **kwargs,
        )

    monkeypatch.setattr(
        stepfun_tts_source, "create_proxy_client", spy_create_proxy_client
    )
    provider = ProviderStepFunTTSAPI(
        {
            "api_key": "test-key",
            "api_base": "https://api.stepfun.test/v1",
            "timeout": "7",
            "custom_headers": {"X-Trace-Id": "trace-1"},
            "proxy_mode": "custom",
            "proxy_url": "http://127.0.0.1:7890",
        },
        {},
    )
    try:
        assert captured["label"] == "StepFun TTS"
        assert captured["provider_config"]["proxy_mode"] == "custom"
        assert captured["provider_config"]["proxy_url"] == "http://127.0.0.1:7890"
        assert captured["headers"]["Authorization"] == "Bearer test-key"
        assert captured["headers"]["X-Trace-Id"] == "trace-1"
        assert provider.client.headers["authorization"] == "Bearer test-key"
        assert provider.client.headers["x-trace-id"] == "trace-1"
        assert provider.client.timeout == httpx.Timeout(7.0)
        assert provider.client._mounts
    finally:
        await provider.terminate()


@pytest.mark.asyncio
async def test_stepfun_tts_rejects_invalid_wav_without_leaving_file(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    provider = ProviderStepFunTTSAPI(
        {"api_key": "test-key", "proxy_mode": "direct"}, {}
    )

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not a wav")

    _use_mock_transport(provider, handler)

    with pytest.raises(StepFunTTSError, match="invalid WAV"):
        await provider.get_audio("hello")
    assert not list((tmp_path / "data" / "temp").glob("stepfun_tts_api_*.wav"))
    await provider.terminate()


@pytest.mark.asyncio
async def test_stepfun_tts_removes_partial_file_when_write_fails(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    provider = ProviderStepFunTTSAPI(
        {"api_key": "test-key", "proxy_mode": "direct"}, {}
    )

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=TEST_WAV)

    def fail_write(self: Path, data: bytes) -> int:
        with self.open("wb") as handle:
            handle.write(data[:8])
        raise OSError(f"disk full writing {self}")

    _use_mock_transport(provider, handler)
    monkeypatch.setattr(Path, "write_bytes", fail_write)

    with caplog.at_level(logging.ERROR, logger="astrbot"):
        with pytest.raises(StepFunTTSError, match="could not be saved") as exc_info:
            await provider.get_audio("hello")

    assert exc_info.value.__cause__ is None
    assert str(tmp_path) not in str(exc_info.value)
    assert str(tmp_path) not in caplog.text
    assert "[REDACTED_PATH]" in caplog.text
    assert not list((tmp_path / "data" / "temp").glob("stepfun_tts_api_*.wav"))
    await provider.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "http_error"])
async def test_stepfun_tts_redacts_request_failures(
    tmp_path, monkeypatch, caplog, failure
):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    provider = ProviderStepFunTTSAPI(
        {
            "api_key": "secret-key",
            "api_base": "https://user:user-secret@internal.example/v1",
            "proxy_mode": "direct",
        },
        {},
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        if failure == "timeout":
            raise httpx.ReadTimeout(
                "timed out calling https://internal.example/v1?api_key=query-secret",
                request=request,
            )
        return httpx.Response(502, text="upstream secret-key failure")

    _use_mock_transport(provider, handler)

    with caplog.at_level(logging.ERROR, logger="astrbot"):
        with pytest.raises(StepFunTTSError) as exc_info:
            await provider.get_audio("hello")

    assert str(exc_info.value) == "StepFun TTS request failed."
    assert exc_info.value.__cause__ is None
    for sensitive in ("user-secret", "query-secret", "internal.example", "secret-key"):
        assert sensitive not in str(exc_info.value)
        assert sensitive not in caplog.text
    assert not list((tmp_path / "data" / "temp").glob("stepfun_tts_api_*.wav"))
    await provider.terminate()


def test_stepfun_tts_template_registers_provider() -> None:
    assert (
        PROVIDER_MODULES["stepfun_tts_api"]
        == "astrbot.core.provider.sources.stepfun_tts_api_source"
    )
    provider_metadata = CONFIG_METADATA_2["provider_group"]["metadata"]["provider"]
    template = provider_metadata["config_template"]["StepFun TTS(API)"]
    assert template["type"] == "stepfun_tts_api"
    assert template["api_base"] == "https://api.stepfun.com/v1"
    assert template["model"] == "stepaudio-3-tts"
    assert template["stepfun-tts-voice"] == "wenrounvsheng"
    assert provider_metadata["items"]["stepfun-tts-voice"]["description"] == "音色 ID"


@pytest.mark.asyncio
async def test_stepfun_tts_manager_loads_template():
    provider_metadata = CONFIG_METADATA_2["provider_group"]["metadata"]["provider"]
    provider_config = copy.deepcopy(
        provider_metadata["config_template"]["StepFun TTS(API)"]
    )
    provider_config["enable"] = True
    provider_config["api_key"] = "test-key"
    config = {
        "provider": [provider_config],
        "provider_sources": [],
        "provider_settings": {},
        "provider_stt_settings": {},
        "provider_tts_settings": {
            "enable": True,
            "provider_id": "stepfun_tts",
        },
        "agent_runner": {
            "runner_type": "local",
            "config": {"model": {"provider_id": ""}},
        },
    }
    manager = _build_manager(config)

    await manager.load_provider(copy.deepcopy(provider_config))

    provider = manager.inst_map["stepfun_tts"]
    assert isinstance(provider, ProviderStepFunTTSAPI)
    assert manager.tts_provider_insts == [provider]
    assert manager.get_using_provider(ProviderType.TEXT_TO_SPEECH) is provider
    await provider.terminate()
