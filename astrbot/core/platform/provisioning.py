"""Contracts shared by platform-specific Dashboard provisioning flows."""

from __future__ import annotations

import secrets
import string
from typing import Any, Protocol


class PlatformRuntimeLookup(Protocol):
    """Runtime adapters visible to platform provisioning flows."""

    def loaded_platforms(self) -> tuple[Any, ...]: ...


class PlatformProvisioner(Protocol):
    """Create or poll credentials for one platform adapter type."""

    async def __call__(
        self,
        *,
        action: str,
        payload: dict[str, Any],
        platform_config: dict[str, Any],
        platform_manager: PlatformRuntimeLookup | None = None,
    ) -> dict[str, Any]: ...


class PlatformProvisioningValidationError(ValueError):
    """Raised when a provisioning action payload is invalid for an adapter."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def random_platform_id_suffix() -> str:
    """Return the collision-resistant suffix used for generated platform IDs."""

    return "_" + "".join(secrets.choice(string.ascii_lowercase) for _ in range(4))
