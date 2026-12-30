import asyncio

import pytest
from quart.testing import WebsocketResponseError

from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
    AiocqhttpAdapter,
)

pytestmark = pytest.mark.platform


@pytest.mark.asyncio
async def test_http_post_rejected_while_authenticated_wsr_works():
    payload = {
        "post_type": "message",
        "message_type": "private",
        "sub_type": "friend",
        "self_id": 123456,
        "user_id": 456,
        "message_id": 1,
        "message": [{"type": "text", "data": {"text": "hello"}}],
        "raw_message": "hello",
        "sender": {"user_id": 456, "nickname": "Tester"},
    }
    base_cfg = {
        "id": "onebot",
        "ws_reverse_host": "127.0.0.1",
        "ws_reverse_port": 6199,
    }

    for token, auth in (("", None), ("secret", None), ("secret", "Bearer secret")):
        queue: asyncio.Queue = asyncio.Queue()
        client = AiocqhttpAdapter(
            {**base_cfg, "ws_reverse_token": token}, {}, queue
        ).bot.server_app.test_client()
        headers = {
            "X-Self-ID": "123456",
            **({"Authorization": auth} if auth else {}),
        }
        resp = await client.post("/", json=payload, headers=headers)
        assert resp.status_code == 405
        assert queue.empty()

    queue = asyncio.Queue()
    client = AiocqhttpAdapter(
        {**base_cfg, "ws_reverse_token": "secret"}, {}, queue
    ).bot.server_app.test_client()
    ws_headers = {"X-Self-ID": "123456", "X-Client-Role": "event"}
    for auth, expected_status in ((None, 401), ("Bearer wrong", 403)):
        headers = {**ws_headers, **({"Authorization": auth} if auth else {})}
        with pytest.raises(WebsocketResponseError) as exc:
            async with client.websocket("/ws", headers=headers) as ws:
                await asyncio.wait_for(ws.receive(), timeout=2.0)
        assert exc.value.response.status_code == expected_status

    async with client.websocket(
        "/ws", headers={**ws_headers, "Authorization": "Bearer secret"}
    ) as ws:
        await ws.send_json(payload)
        event = await asyncio.wait_for(queue.get(), timeout=2.0)
    assert event.message_str == "hello"
