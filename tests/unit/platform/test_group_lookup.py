import logging
from types import SimpleNamespace

import pytest

from astrbot.core.platform.astrbot_message import Group
from astrbot.core.platform.group_lookup import (
    assemble_group,
    raw_message_extra_guild_id,
    resolve_group_id,
)


class _FakeEvent:
    def __init__(self, group_id: str, group: Group | None = None) -> None:
        self.message_obj = SimpleNamespace(group=group)
        self._group_id = group_id

    def get_group_id(self) -> str:
        return self._group_id


def test_resolve_group_id_prefers_explicit_and_stringifies() -> None:
    assert resolve_group_id("g1", "current") == "g1"
    assert resolve_group_id(None, "current") == "current"
    assert resolve_group_id(123, None) == "123"
    assert resolve_group_id(None, "") is None


def test_raw_message_extra_guild_id_reads_dict_and_attribute_payloads() -> None:
    assert raw_message_extra_guild_id({"extra": {"guild_id": "g1"}}) == "g1"
    assert (
        raw_message_extra_guild_id(
            SimpleNamespace(extra=SimpleNamespace(guild_id="g2"))
        )
        == "g2"
    )
    assert raw_message_extra_guild_id({"extra": "not-a-mapping"}) is None
    assert raw_message_extra_guild_id(None) is None


@pytest.mark.asyncio
async def test_assemble_group_returns_none_without_group_id() -> None:
    async def fetch(group: Group, group_id: str) -> Group:
        raise AssertionError("fetch must not run without a group ID")

    result = await assemble_group(
        _FakeEvent(""),
        None,
        fetch=fetch,
        failure_label="Room lookup",
    )

    assert result is None


@pytest.mark.asyncio
async def test_assemble_group_applies_fetched_enrichment() -> None:
    inbound = Group(group_id="room-1", group_name="cached")

    async def fetch(group: Group, group_id: str) -> Group:
        assert group is not inbound
        assert group_id == "room-1"
        group.group_name = "fetched"
        return group

    result = await assemble_group(
        _FakeEvent("room-1", inbound),
        None,
        fetch=fetch,
        failure_label="Room lookup",
    )

    assert result is not None
    assert result is not inbound
    assert result.group_name == "fetched"
    assert inbound.group_name == "cached"


@pytest.mark.asyncio
async def test_assemble_group_keeps_basic_group_when_fetch_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    inbound = Group(group_id="room-1", group_name="cached")

    async def fetch(group: Group, group_id: str) -> Group:
        raise RuntimeError("api down")

    with caplog.at_level(logging.DEBUG, logger="astrbot"):
        result = await assemble_group(
            _FakeEvent("room-1", inbound),
            None,
            fetch=fetch,
            failure_label="Room lookup",
        )

    assert result is not None
    assert result is not inbound
    assert result.group_name == "cached"
    assert "Room lookup failed for room-1" in caplog.text
