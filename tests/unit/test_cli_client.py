from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from astrbot.cli.commands import cmd_client

SECRET = "sk-test-secret-value"


class _FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            return self._body
        return self._body[:size]


class _FakeConnection:
    def __init__(self, status: int = 200, body: bytes | None = None, *, error=None):
        self.status = status
        self.body = body if body is not None else b'{"status":"ok","data":{}}'
        self.error = error
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.closed = False

    def request(self, method: str, target: str, headers: dict[str, str]) -> None:
        if self.error is not None:
            raise self.error
        self.requests.append((method, target, dict(headers)))

    def getresponse(self) -> _FakeResponse:
        return _FakeResponse(self.status, self.body)

    def close(self) -> None:
        self.closed = True


def _install_connection(monkeypatch, fake: _FakeConnection) -> None:
    def factory(host, port, timeout=10.0):
        fake.host = host
        fake.port = port
        fake.timeout = timeout
        return fake

    monkeypatch.setattr(cmd_client.http.client, "HTTPConnection", factory)


def test_client_stats_sends_bearer_key_and_renders_human_output(monkeypatch):
    fake = _FakeConnection(
        body=json.dumps(
            {"status": "ok", "data": {"message_count": 5, "running": True}}
        ).encode()
    )
    _install_connection(monkeypatch, fake)
    result = CliRunner().invoke(
        cmd_client.client,
        ["--api-key", SECRET, "stats", "--sections", "process"],
        env={"ASTRBOT_API_KEY": ""},
    )
    assert result.exit_code == 0, result.output
    method, target, headers = fake.requests[0]
    assert method == "GET"
    assert target == "/api/v1/stats?offset_sec=86400&sections=process"
    assert headers["Authorization"] == f"Bearer {SECRET}"
    assert "message_count: 5" in result.output
    assert "running: true" in result.output
    assert SECRET not in result.output
    assert fake.closed is True


def test_client_reads_api_key_from_environment(monkeypatch):
    fake = _FakeConnection()
    _install_connection(monkeypatch, fake)
    result = CliRunner().invoke(
        cmd_client.client,
        ["bots"],
        env={cmd_client.API_KEY_ENV: SECRET},
    )
    assert result.exit_code == 0, result.output
    assert fake.requests[0][1] == "/api/v1/im/bots"
    assert SECRET not in result.output


def test_client_json_output_prints_raw_envelope(monkeypatch):
    fake = _FakeConnection(
        body=json.dumps({"status": "ok", "data": {"bot_ids": ["a"]}}).encode()
    )
    _install_connection(monkeypatch, fake)
    result = CliRunner().invoke(
        cmd_client.client, ["--api-key", SECRET, "--json", "bots"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload == {"status": "ok", "data": {"bot_ids": ["a"]}}
    assert SECRET not in result.output


def test_client_status_combines_public_versions_and_start_time(monkeypatch):
    responses = [
        _FakeConnection(body=b'{"status":"ok","data":{"version":"1.2.3"}}'),
        _FakeConnection(body=b'{"status":"ok","data":{"start_time":123}}'),
    ]
    iterator = iter(responses)

    def factory(host, port, timeout=10.0):
        return next(iterator)

    monkeypatch.setattr(cmd_client.http.client, "HTTPConnection", factory)
    result = CliRunner().invoke(cmd_client.client, ["--api-key", SECRET, "status"])
    assert result.exit_code == 0, result.output
    assert 'version: "1.2.3"' in result.output
    assert "start_time: 123" in result.output

    runner = CliRunner()
    iterator = iter(
        [
            _FakeConnection(body=b'{"status":"ok","data":{"version":"1.2.3"}}'),
            _FakeConnection(body=b'{"status":"ok","data":{"start_time":123}}'),
        ]
    )
    json_result = runner.invoke(
        cmd_client.client, ["--api-key", SECRET, "--json", "status"]
    )
    assert json_result.exit_code == 0, json_result.output
    combined = json.loads(json_result.output)
    assert combined["versions"]["data"]["version"] == "1.2.3"
    assert combined["start_time"]["data"]["start_time"] == 123


def test_client_requires_api_key_without_echoing_it():
    result = CliRunner().invoke(
        cmd_client.client, ["bots"], env={cmd_client.API_KEY_ENV: ""}
    )
    assert result.exit_code != 0
    assert cmd_client.API_KEY_ENV in result.output
    assert SECRET not in result.output


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.0.10", "example.com", "::"])
def test_client_rejects_non_loopback_hosts(host):
    result = CliRunner().invoke(
        cmd_client.client,
        ["--host", host, "--api-key", SECRET, "bots"],
    )
    assert result.exit_code != 0
    assert "loopback" in result.output.lower()


@pytest.mark.parametrize("status", [401, 403, 500])
def test_client_reports_generic_http_errors_without_key_or_url(monkeypatch, status):
    fake = _FakeConnection(status=status, body=b'{"status":"error","message":"secret"}')
    _install_connection(monkeypatch, fake)
    result = CliRunner().invoke(cmd_client.client, ["--api-key", SECRET, "stats"])
    assert result.exit_code != 0
    assert SECRET not in result.output
    assert "127.0.0.1" not in result.output
    assert "secret" not in result.output
    assert (
        f"HTTP {status}" in result.output
        or "Authentication" in result.output
        or ("Insufficient API key scope" in result.output)
    )


def test_client_reports_timeout_without_leaking_details(monkeypatch):
    fake = _FakeConnection(error=TimeoutError("timed out"))
    _install_connection(monkeypatch, fake)
    result = CliRunner().invoke(
        cmd_client.client, ["--api-key", SECRET, "provider-tokens", "--days", "7"]
    )
    assert result.exit_code != 0
    assert "Timed out" in result.output
    assert SECRET not in result.output


def test_client_rejects_non_json_and_oversized_responses(monkeypatch):
    _install_connection(monkeypatch, _FakeConnection(body=b"<html>not json</html>"))
    invalid = CliRunner().invoke(cmd_client.client, ["--api-key", SECRET, "bots"])
    assert invalid.exit_code != 0
    assert "non-JSON" in invalid.output

    oversized = _FakeConnection(body=b"x" * (cmd_client.MAX_RESPONSE_BYTES + 1))
    _install_connection(monkeypatch, oversized)
    too_large = CliRunner().invoke(cmd_client.client, ["--api-key", SECRET, "bots"])
    assert too_large.exit_code != 0
    assert "size limit" in too_large.output


def test_client_connection_errors_are_generic(monkeypatch):
    fake = _FakeConnection(error=OSError(f"failed {SECRET}"))
    _install_connection(monkeypatch, fake)
    result = CliRunner().invoke(cmd_client.client, ["--api-key", SECRET, "bots"])
    assert result.exit_code != 0
    assert "Could not connect" in result.output
    assert SECRET not in result.output


def test_request_json_uses_loopback_connection_with_timeout(monkeypatch):
    fake = _FakeConnection()
    _install_connection(monkeypatch, fake)
    payload = cmd_client._request_json(
        "/api/v1/stats",
        api_key=SECRET,
        host="127.0.0.1",
        port=6185,
        query={"days": 3},
        timeout=4.5,
    )
    assert payload == {"status": "ok", "data": {}}
    assert fake.host == "127.0.0.1"
    assert fake.port == 6185
    assert fake.timeout == 4.5
    assert fake.requests[0][1] == "/api/v1/stats?days=3"
