"""
Python/IPython component
"""

from typing import Any, Protocol


class PythonComponent(Protocol):
    """Python/IPython operations component"""

    async def exec(
        self,
        code: str,
        kernel_id: str | None = None,  # noqa: V107  # PythonComponent protocol
        timeout_seconds: int = 30,
        silent: bool = False,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Execute Python code"""
        ...
