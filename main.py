import argparse
import asyncio
import os
import sys

# This entry point must report the minimum before importing application code.
if sys.version_info < (3, 15):  # noqa: UP036
    raise SystemExit("Please run this project with Python 3.15 or later.")

import runtime_bootstrap  # noqa: E402

runtime_bootstrap.initialize_runtime_bootstrap()

DASHBOARD_RESET_PASSWORD_ENV = "ASTRBOT_RESET_DASHBOARD_PASSWORD"  # noqa: S105  # constant/name, not a credential


def _apply_startup_env_flags(argv: list[str]) -> None:
    """Apply startup flags that must take effect before core imports.

    Args:
        argv: Command-line arguments excluding the executable name.
    """

    if "-h" in argv or "--help" in argv:
        return

    startup_parser = argparse.ArgumentParser(add_help=False)
    startup_parser.add_argument("--reset-password", action="store_true")
    startup_args, _ = startup_parser.parse_known_args(argv)
    if startup_args.reset_password:
        os.environ[DASHBOARD_RESET_PASSWORD_ENV] = "1"


_apply_startup_env_flags(sys.argv[1:])

from astrbot.application import ApplicationOptions, run_application  # noqa: E402
from astrbot.runtime_instance_lock import RuntimeInstanceLockHeld  # noqa: E402


def run_process(webui_dir: str | None = None) -> None:
    """Run the shared application and map a held instance lock to exit code 1.

    Args:
        webui_dir: Optional Dashboard static directory for ``--webui-dir``.
    """
    try:
        asyncio.run(run_application(ApplicationOptions(webui_dir=webui_dir)))
    except RuntimeInstanceLockHeld:
        raise SystemExit(1) from None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="AstrBot")
    parser.add_argument(
        "--webui-dir",
        type=str,
        help="Specify the directory path for WebUI static files",
        default=None,
    )
    parser.add_argument(
        "--reset-password",
        action="store_true",
        help=(
            "Reset the dashboard initial password on startup and print it in "
            "startup logs"
        ),
    )
    args = parser.parse_args()

    run_process(args.webui_dir)
