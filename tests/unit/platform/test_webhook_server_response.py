import logging

import pytest
from fastapi.responses import JSONResponse, Response

from astrbot.core.platform.webhook_server import (
    FastAPIWebhookServer,
    webhook_response_from_result,
)


def test_webhook_response_preserves_plain_string():
    response = webhook_response_from_result("success")

    assert isinstance(response, Response)
    assert response.body == b"success"


def test_webhook_response_preserves_tuple_headers():
    response = webhook_response_from_result(
        ("accepted", 202, {"Content-Type": "text/plain"})
    )

    assert isinstance(response, Response)
    assert response.status_code == 202
    assert response.media_type == "text/plain"
    assert response.body == b"accepted"


def test_webhook_response_keeps_json_for_dict():
    response = webhook_response_from_result({"ok": True})

    assert isinstance(response, JSONResponse)


@pytest.mark.asyncio
async def test_webhook_server_routes_hypercorn_error_through_log_manager(
    monkeypatch,
):
    captured = {}
    hypercorn_logger = logging.Logger("hypercorn.error")

    async def fake_serve(app, config, shutdown_trigger=None):
        captured["app"] = app
        captured["config"] = config
        captured["shutdown_trigger"] = shutdown_trigger

    monkeypatch.setattr(
        "astrbot.core.platform.webhook_server.LogManager.GetLogger",
        lambda _name: hypercorn_logger,
    )
    monkeypatch.setattr(
        "astrbot.core.platform.webhook_server.serve",
        fake_serve,
    )
    server = FastAPIWebhookServer("test-webhook")

    await server.run_task(host="127.0.0.1", port=12345)

    assert captured["app"] is server.app
    assert captured["config"].bind == ["127.0.0.1:12345"]
    assert captured["config"].errorlog is hypercorn_logger
