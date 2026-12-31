"""Command registration records shared by the catalog and occupancy logic."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from astrbot.core.utils.string_utils import to_halfwidth

from .schema import CommandSchema


def normalize_command_path(path: tuple[str, ...]) -> tuple[str, ...]:
    """Map fullwidth tokens in a registered command path to halfwidth."""
    return tuple(to_halfwidth(token) for token in path)


@dataclass(frozen=True, slots=True)
class CommandCatalogRegistration:
    handler_id: str
    handler: Any
    schema: CommandSchema
    paths: tuple[tuple[str, ...], ...]
    filter_ref: Any = None


@dataclass(frozen=True, slots=True)
class CommandGroupRegistration:
    paths: tuple[tuple[str, ...], ...]
    handler_id: str = ""
    handler: Any = None
