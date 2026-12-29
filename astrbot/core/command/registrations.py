"""Command registration records shared by the catalog and occupancy logic."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .schema import CommandSchema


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
