from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .manager import CronJobManager

__all__ = ["CronJobManager"]


def __getattr__(name: str):
    """Load the scheduler-backed manager only when a caller requests it."""
    if name == "CronJobManager":
        from .manager import CronJobManager

        return CronJobManager
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
