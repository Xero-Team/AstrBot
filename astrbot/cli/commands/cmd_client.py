"""Read-only terminal client for a running AstrBot Dashboard API."""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
from typing import Any
from urllib.parse import urlencode

import click

API_KEY_ENV = "ASTRBOT_API_KEY"  # noqa: S105  # environment variable name, not a credential
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 6185
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class ClientError(click.ClickException):
    """A generic, redacted client failure."""


def _validate_host(host: str) -> str:
    """Allow only literal loopback hosts and ``localhost``."""

    value = host.strip()
    if not value:
        raise ClientError("Host must be a loopback address.")
    lowered = value.lower()
    if lowered == "localhost":
        return value
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise ClientError("Host must be a loopback address.") from None
    if not address.is_loopback:
        raise ClientError("Host must be a loopback address.")
    return value


def _validate_port(value: int) -> int:
    if not 1 <= value <= 65535:
        raise ClientError("Port must be in range 1-65535.")
    return value


def _build_path(path: str, query: dict[str, Any] | None) -> str:
    if not query:
        return path
    filtered = {
        key: value for key, value in query.items() if value is not None and value != ""
    }
    if not filtered:
        return path
    return f"{path}?{urlencode(filtered)}"


def _request_json(
    path: str,
    *,
    api_key: str,
    host: str,
    port: int,
    query: dict[str, Any] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Perform one read-only GET against the loopback Dashboard API."""

    target = _build_path(path, query)
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request(
            "GET",
            target,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
            },
        )
        response = connection.getresponse()
        status = response.status
        body = response.read(MAX_RESPONSE_BYTES + 1)
    except ClientError:
        raise
    except TimeoutError:
        raise ClientError("Timed out contacting the local AstrBot Dashboard.") from None
    except OSError, http.client.HTTPException:
        raise ClientError("Could not connect to the local AstrBot Dashboard.") from None
    finally:
        connection.close()

    if len(body) > MAX_RESPONSE_BYTES:
        raise ClientError("The Dashboard response exceeded the client size limit.")
    if status == 401:
        raise ClientError("Authentication failed for the AstrBot Dashboard.")
    if status == 403:
        raise ClientError("Insufficient API key scope for this command.")
    if status < 200 or status >= 300:
        raise ClientError(f"The Dashboard rejected the request with HTTP {status}.")

    try:
        payload = json.loads(body.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        raise ClientError("The Dashboard returned a non-JSON response.") from None
    if not isinstance(payload, dict):
        raise ClientError("The Dashboard returned an unexpected response.")
    if payload.get("status") != "ok":
        raise ClientError("The Dashboard returned an error response.")
    return payload


def _flatten(value: Any, prefix: str = "") -> list[str]:
    lines: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            name = f"{prefix}.{key}" if prefix else str(key)
            lines.extend(_flatten(item, name))
    elif isinstance(value, list):
        rendered = json.dumps(value, ensure_ascii=False, sort_keys=True)
        lines.append(f"{prefix}: {rendered}" if prefix else rendered)
    else:
        rendered = json.dumps(value, ensure_ascii=False)
        lines.append(f"{prefix}: {rendered}" if prefix else rendered)
    return lines


def _echo_payload(payload: dict[str, Any], *, as_json: bool, human) -> None:
    if as_json:
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return
    for line in human(payload.get("data")):
        click.echo(line)


def _require_api_key(api_key: str | None) -> str:
    value = (api_key or os.environ.get(API_KEY_ENV, "")).strip()
    if not value:
        raise ClientError(
            f"An API key is required. Pass --api-key or set {API_KEY_ENV}."
        )
    return value


@click.group(name="client")
@click.option(
    "--host",
    default=DEFAULT_HOST,
    show_default=True,
    help="Loopback Dashboard host.",
)
@click.option(
    "--port",
    default=DEFAULT_PORT,
    type=int,
    show_default=True,
    help="Dashboard port.",
)
@click.option(
    "--api-key",
    default=None,
    help=f"Dashboard API key. Defaults to {API_KEY_ENV}.",
)
@click.option("--json", "as_json", is_flag=True, help="Print raw JSON output.")
@click.pass_context
def client(
    ctx: click.Context,
    host: str,
    port: int,
    api_key: str | None,
    as_json: bool,
) -> None:
    """Read-only client for a running AstrBot instance."""
    ctx.ensure_object(dict)
    ctx.obj.update(
        host=_validate_host(host),
        port=_validate_port(port),
        api_key=_require_api_key(api_key),
        as_json=as_json,
    )


def _call(ctx: click.Context, path: str, query: dict[str, Any] | None = None) -> dict:
    options = ctx.obj
    return _request_json(
        path,
        api_key=options["api_key"],
        host=options["host"],
        port=options["port"],
        query=query,
    )


@client.command(name="stats")
@click.option("--offset-sec", default=86400, show_default=True, type=int)
@click.option("--sections", default=None, help="Comma-separated stats sections.")
@click.pass_context
def stats(ctx: click.Context, offset_sec: int, sections: str | None) -> None:
    """Show usage and runtime statistics."""
    payload = _call(
        ctx,
        "/api/v1/stats",
        {"offset_sec": offset_sec, "sections": sections},
    )
    _echo_payload(payload, as_json=ctx.obj["as_json"], human=_flatten)


@client.command(name="provider-tokens")
@click.option("--days", default=1, show_default=True, type=int)
@click.pass_context
def provider_tokens(ctx: click.Context, days: int) -> None:
    """Show provider token usage statistics."""
    payload = _call(ctx, "/api/v1/stats/provider-tokens", {"days": days})
    _echo_payload(payload, as_json=ctx.obj["as_json"], human=_flatten)


@client.command(name="sessions")
@click.option("--page", default=1, show_default=True, type=int)
@click.option("--page-size", default=20, show_default=True, type=int)
@click.option("--platform-id", default=None)
@click.pass_context
def sessions(
    ctx: click.Context, page: int, page_size: int, platform_id: str | None
) -> None:
    """List chat sessions."""
    payload = _call(
        ctx,
        "/api/v1/chat/sessions",
        {"page": page, "page_size": page_size, "platform_id": platform_id},
    )
    _echo_payload(payload, as_json=ctx.obj["as_json"], human=_flatten)


@client.command(name="bots")
@click.pass_context
def bots(ctx: click.Context) -> None:
    """List available bots and platforms."""
    payload = _call(ctx, "/api/v1/im/bots")
    _echo_payload(payload, as_json=ctx.obj["as_json"], human=_flatten)


@client.command(name="status")
@click.pass_context
def status(ctx: click.Context) -> None:
    """Show the running AstrBot version and start time."""
    versions = _call(ctx, "/api/v1/stats/versions")
    start_time = _call(ctx, "/api/v1/stats/start-time")
    if ctx.obj["as_json"]:
        click.echo(
            json.dumps(
                {"versions": versions, "start_time": start_time},
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
        )
        return
    merged: dict[str, object] = {}
    for payload in (versions, start_time):
        data = payload.get("data")
        if isinstance(data, dict):
            merged.update(data)
    for line in _flatten(merged):
        click.echo(line)
