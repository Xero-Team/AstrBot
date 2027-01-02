"""Leaf value types for plugin interactive message views.

This module depends only on the standard library and pydantic so plugin
metadata, platform events, and runtime state can reference view declarations
without importing the view store or dashboard extension registry.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

VIEW_ID_RE = r"^[a-z][a-z0-9-]{0,47}$"
ACTION_ID_RE = r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$"


class ViewSpec(BaseModel):
    """Declare a plugin view and its permitted actions.

    The view's frontend bundle follows Dashboard Extension Protocol v1 asset
    rules: a content-addressed ``assets_manifest`` (``assets.v1.json``) that
    lists the module, styles, and supporting files.
    """

    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=VIEW_ID_RE)
    target: Literal["chat_message"] = "chat_message"
    title: str = Field(default="", max_length=80)
    description: str = Field(default="", max_length=500)
    icon: str | None = None
    version: int = Field(default=1, ge=1)
    actions: list[str] = Field(default_factory=list)
    module: str
    styles: list[str] = Field(default_factory=list)
    assets_manifest: str

    @field_validator("actions")
    @classmethod
    def validate_actions(cls, values: list[str]) -> list[str]:
        """Reject duplicate or malformed action IDs.

        Args:
            values: Declared action IDs.

        Returns:
            The validated action IDs.

        Raises:
            ValueError: If an action ID is malformed or repeated.
        """
        if len(values) != len(set(values)):
            raise ValueError("duplicate view action ID")
        for value in values:
            if not re.fullmatch(ACTION_ID_RE, value):
                raise ValueError(f"invalid view action ID: {value!r}")
        return values


class ViewResult(BaseModel):
    """Create a named card, or replace the current interaction's card data."""

    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    data: dict[str, Any]
    text: str = ""
    title: str = Field(default="", max_length=200)

    @model_validator(mode="after")
    def validate_operation(self):
        """Keep creation and replacement semantics unambiguous.

        Returns:
            The validated result.

        Raises:
            ValueError: If creation lacks text or an update supplies text.
        """
        if self.name is not None and (not self.name or not self.text.strip()):
            raise ValueError("Creating a view requires a name and fallback text.")
        if self.name is None and self.text:
            raise ValueError("A view update cannot replace the tool's text result.")
        if self.name is None and self.title:
            raise ValueError("A view update cannot replace its title.")
        return self

    @field_validator("data")
    @classmethod
    def validate_data(cls, value: dict) -> dict:
        """Copy bounded JSON data before it enters persistent view state.

        Args:
            value: Plugin-supplied display data.

        Returns:
            An independent JSON-compatible object.

        Raises:
            ValueError: If the data is invalid or exceeds one MiB.
        """
        encoded = json.dumps(value, allow_nan=False, ensure_ascii=False)
        if len(encoded.encode()) > 1024 * 1024:
            raise ValueError("View data exceeds one MiB.")
        return json.loads(encoded)


class ViewActionRequest(BaseModel):
    """Untrusted input submitted by a view through the authenticated host."""

    model_config = ConfigDict(extra="forbid", strict=True)
    action_id: str = Field(min_length=1, max_length=200)
    interaction_id: str = Field(min_length=1, max_length=100)
    expected_revision: int = Field(ge=1)
    data: Any = None

    @field_validator("data")
    @classmethod
    def validate_data(cls, value: Any) -> Any:
        """Validate and copy JSON action input.

        Args:
            value: Client-supplied action arguments.

        Returns:
            JSON-compatible arguments.

        Raises:
            ValueError: If the input exceeds 64 KiB or is not JSON-compatible.
        """
        encoded = json.dumps(value, allow_nan=False, ensure_ascii=False)
        if len(encoded.encode()) > 65536:
            raise ValueError("Action data exceeds 64 KiB.")
        return json.loads(encoded)


class ViewError(ValueError):
    """An interaction failure safe to report to its originating view."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
