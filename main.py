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

from astrbot.application import ApplicationOptions, run_application  # noqa: E402
from astrbot.runtime_instance_lock import RuntimeInstanceLockHeld  # noqa: E402


def _consume_reset_password_request(cli_flag: bool) -> bool:
    """Read the one-launch reset environment flag and remove it from the environment."""
    reset_env = os.environ.pop(DASHBOARD_RESET_PASSWORD_ENV, "")
    return cli_flag or reset_env.strip().lower() in {"1", "true", "yes", "on"}


def run_process(webui_dir: str | None = None, *, reset_password: bool = False) -> None:
    """Run the shared application and map a held instance lock to exit code 1.

    Args:
        webui_dir: Optional Dashboard static directory for ``--webui-dir``.
        reset_password: Whether startup should rotate the dashboard password.
    """
    try:
        asyncio.run(
            run_application(
                ApplicationOptions(
                    webui_dir=webui_dir,
                    reset_password=reset_password,
                )
            )
        )
    except RuntimeInstanceLockHeld:
        raise SystemExit(1) from None


def main(argv: list[str] | None = None) -> None:
    """Parse full startup options and run the shared application runner.

    Args:
        argv: Command-line arguments, defaulting to the process arguments.
    """
    parser = argparse.ArgumentParser(description="AstrBot", allow_abbrev=False)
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
    args = parser.parse_args(argv)
    run_process(
        args.webui_dir,
        reset_password=_consume_reset_password_request(args.reset_password),
    )


if __name__ == "__main__":
    main()
