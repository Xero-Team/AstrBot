"""MCP wire types and dependency gate that survive an unsupported ``mcp`` SDK.

AstrBot drives the mcp 2.x client. Plugin dependencies share the environment
and can replace the installed distribution with another major line or remove
it. Resolve the major version before importing any ``mcp`` module so AstrBot
stays importable and the connection-time diagnostic remains reachable; other
modules may use the wire types exposed here without importing the SDK.
"""

import importlib.metadata as importlib_metadata
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from packaging.version import Version

_MCP_INSTALL_HINT = 'pip install "mcp>=2.4.1,<3"'

__all__ = [
    "MCP_DEPENDENCY_ERROR",
    "BlobResourceContents",
    "CallToolResult",
    "EmbeddedResource",
    "ImageContent",
    "TextContent",
    "TextResourceContents",
    "mcp_dependency_error",
]


def mcp_dependency_error(version: str | None) -> str | None:
    """Return the unsupported-dependency diagnostic for an installed mcp version.

    Args:
        version: Installed ``mcp`` distribution version, or None when missing.

    Returns:
        An actionable message when the distribution cannot drive the client, or
        None when the installed distribution is a supported 2.x release.
    """
    if version is None:
        return (
            "MCP Python SDK is not installed; this client requires the mcp 2.x "
            f"line ({_MCP_INSTALL_HINT})."
        )
    if Version(version).major != 2:
        return (
            f"Unsupported MCP SDK version: mcp {version} is installed; this client "
            "drives the mcp 2.x API and cannot use another major line. MCP servers "
            "stay unavailable until a supported release is installed "
            f"({_MCP_INSTALL_HINT})."
        )
    return None


try:
    _INSTALLED_MCP_VERSION: str | None = importlib_metadata.version("mcp")
except importlib_metadata.PackageNotFoundError:
    _INSTALLED_MCP_VERSION = None

# Plugin dependencies share this environment and can replace the core pin, so
# check the distribution before importing its 2.x-only symbols. A wrong major
# keeps AstrBot importable and surfaces this message when a server connects.
MCP_DEPENDENCY_ERROR = mcp_dependency_error(_INSTALLED_MCP_VERSION)

if TYPE_CHECKING:
    from mcp.types import (
        BlobResourceContents,
        CallToolResult,
        EmbeddedResource,
        ImageContent,
        TextContent,
        TextResourceContents,
    )
elif MCP_DEPENDENCY_ERROR is None:
    from mcp.types import (
        BlobResourceContents,
        CallToolResult,
        EmbeddedResource,
        ImageContent,
        TextContent,
        TextResourceContents,
    )
else:

    @dataclass
    class CallToolResult:
        """Minimal local fallback for a tool result when MCP is unavailable."""

        content: list[Any] = field(default_factory=list)
        structured_content: Any = None
        is_error: bool = False

    @dataclass
    class TextContent:
        """Minimal text content item when MCP is unavailable."""

        text: str
        type: str = "text"

    @dataclass
    class ImageContent:
        """Minimal image content item when MCP is unavailable."""

        data: str
        mime_type: str
        type: str = "image"

    @dataclass
    class EmbeddedResource:
        """Minimal embedded resource item when MCP is unavailable."""

        resource: Any = None
        type: str = "resource"

    @dataclass
    class TextResourceContents:
        """Minimal text resource payload when MCP is unavailable."""

        text: str = ""
        uri: str = ""
        mime_type: str | None = None

    @dataclass
    class BlobResourceContents:
        """Minimal binary resource payload when MCP is unavailable."""

        blob: str = ""
        uri: str = ""
        mime_type: str | None = None
