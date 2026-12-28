"""Run one coding agent inside its own task folder and report what it produced.

The work loop cannot write, so every task that must change files lands here.
One run owns one folder: the task text is kept in it, the agent's whole
transcript is logged beside it, and whatever the agent changed is read back
from the folder afterwards.  Nothing outside that folder and the writable root
the agent was pointed at is touched by this module.

The child is started as its own process tree, because a coding agent CLI is a
launcher plus what it launches: Claude Code and Codex spawn ``node`` children
that would keep writing to the host after their parent was stopped.
"""

import asyncio
import codecs
import contextlib
import json
import os
import re
import sys
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from astrbot import logger
from astrbot.core.agent.btw.coding_agents import (
    LAST_MESSAGE_NAME,
    TASK_FILE_NAME,
    CodingInvocation,
    agent_result_text,
    build_invocation,
    truncate_output,
)
from astrbot.core.agent.btw.coding_events import (
    EVENTS_LOG_NAME,
    RUN_SUMMARY_NAME,
    CodingRunObserver,
    adapter_for,
)
from astrbot.core.utils.astrbot_path import get_astrbot_data_path
from astrbot.core.utils.error_redaction import safe_error
from astrbot.core.utils.process_tree import ProcessTree

OUTPUT_LOG_NAME = "output.log"
# The files this module writes into the task folder.  They describe the run
# rather than being produced by it, so artifacts never report them.
TASK_BOOKKEEPING_FILES = frozenset(
    {
        TASK_FILE_NAME,
        OUTPUT_LOG_NAME,
        LAST_MESSAGE_NAME,
        EVENTS_LOG_NAME,
        RUN_SUMMARY_NAME,
    }
)

# How often a running task checks whether the user withdrew it.
STOP_POLL_SECONDS = 0.5
# How long a terminated process gets to exit before it is killed outright.
TERMINATE_GRACE_SECONDS = 5.0
GIT_TIMEOUT_SECONDS = 10
# One runaway task must not flood the report with paths.
MAX_ARTIFACTS = 50
# What one child stream may keep in memory for the report.  The whole stream
# still reaches the run log on disk; only the tail is held here, because a
# thirty-minute ``stream-json`` run is not something to buffer whole.
MAX_CAPTURED_CHARS = 1_000_000
# A malformed or enormous NDJSON line must not grow without bound in memory.
MAX_STREAM_LINE_CHARS = 1_000_000
READ_CHUNK_BYTES = 64 * 1024
# How many entries a directory walk may visit before it stops.  A walk is
# capped so a large non-git root cannot turn one delegation into a long scan.
MAX_SCANNED_ENTRIES = 20_000
# A candidate may be a project's own, arbitrarily large run.json.
MAX_RUN_SUMMARY_BYTES = 256 * 1024
# A plain root's artifacts are separated from the operator's own files by
# comparing a file's modification time with the clock the run started on.  Those
# are two different clocks: on Windows the filesystem's is set from a coarser
# source and can lag ``time.time()`` by more than a millisecond, so a file the
# run wrote can read as older than the run.  The boundary therefore leans
# outward -- one of the operator's files attributed to the run is a smaller
# error than the run's own output going unreported.
MTIME_TOLERANCE_SECONDS = 0.05

STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_TIMED_OUT = "timed_out"
STATUS_CANCELLED = "cancelled"

# The environment a coding agent CLI needs to start.  The child is a program on
# this host that talks to a provider with its own credential, so it gets none
# of AstrBot's own secrets: everything else the operator configures through the
# agent's ``env`` map.
CHILD_ENV_NAMES = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "USERNAME",
    "USER",
    "SHELL",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TMP",
    "TEMP",
    "SystemRoot",
    "SystemDrive",
    "COMSPEC",
    "PATHEXT",
    "WINDIR",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "CODEX_HOME",
    # Where each CLI keeps its own login, when the operator runs one that is
    # not AstrBot's default location.  These are the CLIs' own state, not ours.
    "CLAUDE_CONFIG_DIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
)


@dataclass(slots=True)
class CodingTaskResult:
    """What one delegated run produced.

    Attributes:
        status: One of the module's ``STATUS_*`` values.
        exit_code: The child's exit code, or ``None`` when it never exited.
        workspace: The task folder the agent ran in.
        artifacts: Display paths under the task folder or the project alias.
        output: The agent's own final message, already truncated.
        detail: A safe one-line reason when the run did not complete cleanly.
        run_id: The task folder's run identifier.
        event_count: Normalized stream events observed during the run.
        tool_call_count: Tool calls observed during the run.
        usage: Token/cost usage reported by the CLI.
        summary: The final ``run.json`` payload.
    """

    status: str
    exit_code: int | None
    workspace: Path
    artifacts: list[str] = field(default_factory=list)
    output: str = ""
    detail: str = ""
    run_id: str = ""
    event_count: int = 0
    tool_call_count: int = 0
    usage: dict[str, int | float] = field(default_factory=dict)
    summary: dict = field(default_factory=dict)


class _ProjectTurn:
    """One external project's run-serialization slot."""

    __slots__ = ("lock", "users")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


_project_turns: dict[Path, _ProjectTurn] = {}


@contextlib.asynccontextmanager
async def _exclusive_project(
    project_dir: Path | None,
    deadline: float,
    stop_requested: Callable[[], bool] | None = None,
) -> AsyncIterator[bool]:
    """Serialize runs whose artifact snapshots cover one external project.

    Two delegations writing the same project at once have the same baseline
    and finish with the same combined Git or modification-time delta, so each
    would claim the other's files. Holding the project turn from the baseline
    snapshot through artifact collection keeps every reported delta owned by
    the run that produced it.

    Args:
        project_dir: The resolved external project directory, or ``None`` when
            the run reports no project changes.
        deadline: Event-loop time by which a waiting run must acquire its turn.
        stop_requested: Polled while waiting so a withdrawn request stops
            waiting for the turn.

    Yields:
        Whether the turn was acquired before ``deadline`` and before the
        request was withdrawn.
    """
    if project_dir is None:
        yield True
        return
    stop = stop_requested or (lambda: False)
    turn = _project_turns.get(project_dir)
    if turn is None:
        turn = _ProjectTurn()
        _project_turns[project_dir] = turn
    turn.users += 1
    acquired = False
    try:
        loop = asyncio.get_running_loop()
        while not stop():
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(
                    turn.lock.acquire(), min(STOP_POLL_SECONDS, remaining)
                )
            except TimeoutError:
                continue
            acquired = True
            break
        yield acquired
    finally:
        if acquired:
            turn.lock.release()
        turn.users -= 1
        if turn.users == 0 and _project_turns.get(project_dir) is turn:
            del _project_turns[project_dir]


@dataclass(frozen=True, slots=True)
class ArtifactBaseline:
    """What the writable root outside the task folder held before the run.

    A ``project_dir`` belongs to the operator, so it is full of files this run
    never touched.  Reading it back without a "before" reading would report the
    operator's own work as the task's output.
    """

    started_at: float
    # ``git status --porcelain`` and ``HEAD`` before the run, when the root is
    # a work tree; ``None`` when it is not one.
    git_status: str | None = None
    git_head: str | None = None
    # Bounded ``path -> (mtime_ns, size)`` snapshot for a plain project root.
    # Comparing against it keeps a run from claiming files another run wrote
    # just before this baseline, which the clock tolerance could otherwise
    # include.
    project_files: Mapping[str, tuple[int, int]] | None = None


def workspace_root(profile: Mapping) -> Path:
    """Return the directory that holds every delegated task folder.

    Args:
        profile: The current configuration profile.

    Returns:
        The configured root, or AstrBot's own data directory when unset.
    """
    btw = profile.get("btw", {})
    work = btw.get("work_loop", {}) if isinstance(btw, Mapping) else {}
    configured = work.get("workspace_root", "") if isinstance(work, Mapping) else ""
    if isinstance(configured, str) and configured.strip():
        return Path(configured.strip()).expanduser().resolve()
    return Path(get_astrbot_data_path()) / "btw" / "workspaces"


def task_folder_name(session_id: str, agent_id: str, run_id: str = "") -> str:
    """Return a filesystem-safe folder name for one delegated run.

    The session id comes from the runtime, but the agent id comes from a
    profile, so the joined name is sanitized rather than trusted: a configured
    id must not be able to place the folder outside the configured root.
    """
    session_part = str(session_id)
    agent_part = str(agent_id)
    run_part = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(run_id)).strip("-.")
    prefix_budget = max(0, 96 - len(run_part) - 1)
    prefix = "-".join(part for part in (session_part, agent_part) if part)
    prefix = re.sub(r"[^A-Za-z0-9_.-]+", "-", prefix).strip("-.")[:prefix_budget]
    pieces = [piece for piece in (prefix, run_part) if piece]
    safe = "-".join(pieces)
    return safe[:96] or "task"


def task_workspace(root: Path, session_id: str, agent_id: str) -> Path:
    """Create and return the folder one delegated run owns.

    Every run is given its own folder, named for the session, the agent, and a
    fresh run id.  One work run may delegate more than once, and a second
    delegation must not land in the first one's folder, where it would overwrite
    the task file and the log and mix its files with the earlier run's.
    """
    for _ in range(3):
        folder = Path(root) / task_folder_name(
            session_id, agent_id, uuid.uuid4().hex[:12]
        )
        try:
            folder.mkdir(parents=True, exist_ok=False)
        except FileExistsError:  # pragma: no cover - a 48-bit collision
            continue
        return folder
    raise OSError("Could not create a task folder for this run.")


def write_task_file(workspace: Path, task: str) -> Path:
    """Keep the task text in the folder it is carried out in."""
    path = workspace / TASK_FILE_NAME
    path.write_text(f"{task.strip()}\n", encoding="utf-8")
    return path


def child_environment(invocation_env: Mapping[str, str]) -> dict[str, str]:
    """Return the environment one coding agent CLI is started with.

    AstrBot's own environment holds provider keys and instance secrets, and the
    child is a third-party program that does not need them; they would also sit
    in the agent's own transcript and be logged with it.  The child is given
    instead the same system variables any shell would have, plus what the
    operator declared for this agent in its ``env`` map.

    Args:
        invocation_env: Environment entries the agent's profile declares.

    Returns:
        The complete environment for the child process.
    """
    child = {name: value for name in CHILD_ENV_NAMES if (value := os.environ.get(name))}
    child.update({str(key): str(value) for key, value in invocation_env.items()})
    if sys.platform != "win32":
        child.setdefault("PYTHONIOENCODING", "utf-8")
    return child


async def _terminate(tree: ProcessTree, process: asyncio.subprocess.Process) -> None:
    """Stop a child that outlived its task, its whole tree, and reap it.

    Reaping matters on POSIX: a child that is killed and never waited on stays
    a zombie for as long as AstrBot runs, and its process group keeps whatever
    it started alive.

    Closing the tree matters even when the launcher exited on its own, which is
    the usual case for a coding agent CLI: the run is over, but a helper the
    launcher started may still be writing.  Closing the tree is what ends
    whatever is left inside it.
    """
    if process.returncode is None:
        await asyncio.to_thread(tree.stop, process, force=False)
        if not await _reaped(process):
            await asyncio.to_thread(tree.stop, process, force=True)
            await _reaped(process)
    else:
        # The launcher can exit after handing work to a helper. Its process
        # group or Windows job still owns that helper even though the launcher
        # itself no longer needs reaping.
        await asyncio.to_thread(tree.stop, process, force=True)
    await tree.close()


async def _reaped(process: asyncio.subprocess.Process) -> bool:
    """Wait briefly for a stopped child to be reaped."""
    try:
        await asyncio.wait_for(process.wait(), TERMINATE_GRACE_SECONDS)
        return True
    except TimeoutError:
        return False


async def _terminate_guarded(
    tree: ProcessTree, process: asyncio.subprocess.Process, *streams: asyncio.Task
) -> None:
    """Join the process tree and its log writers before propagating cancellation.

    Args:
        tree: The process tree that owns the child and its descendants.
        process: The launched child process to stop and reap.
        *streams: Background drain and wait tasks to cancel and join.
    """

    async def cleanup() -> None:
        for stream in streams:
            if not stream.done():
                stream.cancel()
        try:
            await _terminate(tree, process)
        finally:
            await asyncio.gather(*streams, return_exceptions=True)

    task = asyncio.create_task(cleanup())
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None:
        cleanup_error = task.exception()
        if not task.cancelled() and cleanup_error is not None:
            logger.warning(
                "Failed to clean up the coding agent tree: %s",
                safe_error("", cleanup_error),
            )
        raise cancelled
    task.result()


async def _drain(stream: asyncio.StreamReader | None, log) -> str:
    """Copy one child stream into the run log and return the tail of it.

    The log on disk keeps everything the child wrote.  Only a bounded tail is
    kept in memory, because a long ``stream-json`` run is arbitrarily large and
    the report never needs more than the end of it.
    """
    if stream is None:
        return ""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    captured: deque[str] = deque()
    captured_chars = 0
    while chunk := await stream.read(READ_CHUNK_BYTES):
        text = decoder.decode(chunk)
        if not text:
            continue
        log.write(text)
        log.flush()
        captured.append(text)
        captured_chars += len(text)
        while captured_chars > MAX_CAPTURED_CHARS and len(captured) > 1:
            captured_chars -= len(captured.popleft())
    tail = decoder.decode(b"", final=True)
    if tail:
        log.write(tail)
        log.flush()
        captured.append(tail)
    return "".join(captured)


async def _write_stdin(process: asyncio.subprocess.Process, payload: bytes) -> None:
    """Send the task without blocking stop polling on a non-reading child."""
    if process.stdin is None:
        return
    try:
        process.stdin.write(payload)
        await process.stdin.drain()
    except OSError:
        # A child can finish successfully without reading its input, and the
        # pipe may already be closed by the time the write completes.
        pass
    finally:
        process.stdin.close()


async def _drain_stdout(
    stream: asyncio.StreamReader | None,
    log,
    *,
    adapter,
    observer: CodingRunObserver,
    snapshot: list[str] | None = None,
) -> str:
    """Copy stdout to the log, normalize each line live, and return its tail.

    ``snapshot`` receives the captured tail even when the drain is cancelled,
    because a stream that outlives the process is abandoned after a timeout.
    """
    if stream is None:
        return ""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    captured: deque[str] = deque()
    captured_chars = 0
    pending = ""
    discarding = False

    async def consume_line(line: str) -> None:
        if len(line) > MAX_STREAM_LINE_CHARS:
            adapter.discard_oversized_line()
            return
        for event in adapter.feed(line):
            await observer.record(event)

    try:
        while chunk := await stream.read(READ_CHUNK_BYTES):
            text = decoder.decode(chunk)
            if not text:
                continue
            log.write(text)
            log.flush()
            captured.append(text)
            captured_chars += len(text)
            while captured_chars > MAX_CAPTURED_CHARS and len(captured) > 1:
                captured_chars -= len(captured.popleft())
            if adapter is None:
                continue
            if discarding:
                _, newline, text = text.partition("\n")
                if not newline:
                    continue
                discarding = False
            lines = (pending + text).split("\n")
            pending = lines.pop()
            for line in lines:
                await consume_line(line)
            if len(pending) > MAX_STREAM_LINE_CHARS:
                adapter.discard_oversized_line()
                pending = ""
                discarding = True

        tail = decoder.decode(b"", final=True)
        if tail:
            log.write(tail)
            log.flush()
            captured.append(tail)
            captured_chars += len(tail)
            pending += tail
        if adapter is not None and pending and not discarding:
            await consume_line(pending)
        return "".join(captured)
    finally:
        if snapshot is not None:
            snapshot.append("".join(captured))


async def _launch(
    tree: ProcessTree, invocation: CodingInvocation
) -> asyncio.subprocess.Process | None:
    """Start only the configured agent, keeping startup errors out of the reply.

    Args:
        tree: The process tree that should own the launched child.
        invocation: The resolved command, working directory, and environment.

    Returns:
        The running child, or ``None`` when the command could not start.
    """
    try:
        return await tree.spawn(
            *invocation.argv,
            cwd=str(invocation.cwd),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=child_environment(invocation.env),
        )
    except OSError as exc:
        logger.error("Coding agent could not start: %s", safe_error("", exc))
        return None


async def _wait_for_exit(
    tasks: list[asyncio.Task],
    stop_requested: Callable[[], bool],
) -> str:
    """Wait for both launcher and inherited pipes under the caller's deadline.

    Args:
        tasks: The child wait and stream-drain tasks that must all finish.
        stop_requested: Polled while waiting so a withdrawn request ends early.

    Returns:
        ``STATUS_CANCELLED`` when the request was withdrawn, otherwise
        ``STATUS_COMPLETED``.
    """
    pending = set(tasks)
    while pending:
        if stop_requested():
            return STATUS_CANCELLED
        done, pending = await asyncio.wait(
            pending, timeout=STOP_POLL_SECONDS, return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            task.result()
    return STATUS_CANCELLED if stop_requested() else STATUS_COMPLETED


async def _run_git(root: Path, *args: str) -> str | None:
    """Run one read-only git command in ``root`` and return its stdout."""
    process: asyncio.subprocess.Process | None = None
    tree = ProcessTree.create()
    await tree.arm()
    try:
        process = await tree.spawn(
            "git",
            "-C",
            str(root),
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(process.communicate(), GIT_TIMEOUT_SECONDS)
    except TimeoutError:
        # A cancelled ``communicate`` leaves git running and holding the
        # index, so it has to be stopped rather than abandoned.
        if process is not None:
            await _terminate_guarded(tree, process)
        logger.debug("Git timed out while reading artifacts in %s.", root)
        return None
    except asyncio.CancelledError:
        if process is not None:
            await _terminate_guarded(tree, process)
        raise
    except OSError as exc:
        logger.debug("Could not read git artifacts: %s", safe_error("", exc))
        return None
    finally:
        await tree.close()
    if process.returncode != 0:
        return None
    return stdout.decode("utf-8", errors="replace")


def _porcelain_paths(status: str) -> tuple[set[str], set[str]]:
    """Separate present paths from deletions without stripping literal names.

    Args:
        status: NUL-separated porcelain status output.

    Returns:
        Present and deleted project-relative path sets.
    """
    present, deleted = set(), set()
    for record in status.split("\0"):
        if len(record) > 3:
            # --no-renames represents a rename as a deletion and an addition.
            paths = deleted if "D" in record[:2] else present
            paths.add(record[3:])
    return present, deleted


async def _git_state(root: Path) -> tuple[str, str] | None:
    """Return a work tree's ``(status, HEAD)``, or ``None`` when it is not one.

    A work tree whose ``HEAD`` does not resolve yet is still one: a folder the
    operator just ran ``git init`` in has a status and an empty history, and the
    files the run writes there are reported by that status.

    Args:
        root: The directory that may be a Git work tree.

    Returns:
        The porcelain status and current HEAD, or ``None`` for a non-Git or
        unreadable root.
    """
    if not (root / ".git").exists():
        return None
    status = await _run_git(
        root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames"
    )
    if status is None:
        return None
    head = await _run_git(root, "rev-parse", "--verify", "-q", "HEAD")
    return status, (head or "").strip()


async def snapshot_artifacts(project_dir: Path | None) -> ArtifactBaseline:
    """Record what a run's writable root held before the run starts.

    Args:
        project_dir: The resolved external project directory, or ``None``.

    Returns:
        The per-run baseline used later to isolate this run's project changes.
    """
    started_at = time.time()
    if project_dir is None:
        return ArtifactBaseline(started_at=started_at)
    state = await _git_state(project_dir)
    if state is None:
        files = (
            await asyncio.to_thread(_project_file_states, project_dir)
            if project_dir.is_dir()
            else {}
        )
        return ArtifactBaseline(started_at=started_at, project_files=files)
    status, head = state
    return ArtifactBaseline(started_at=started_at, git_status=status, git_head=head)


def _project_file_states(root: Path) -> dict[str, tuple[int, int]]:
    """Snapshot a bounded plain project's files for per-run comparison.

    Args:
        root: The plain project directory to enumerate.

    Returns:
        A mapping of root-relative paths to ``(mtime_ns, size)``.
    """
    states: dict[str, tuple[int, int]] = {}
    pending = [root]
    remaining = MAX_SCANNED_ENTRIES
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not remaining:
                        return states
                    remaining -= 1
                    if entry.name == ".git":
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                        elif entry.is_file():
                            relative = Path(entry.path).relative_to(root).as_posix()
                            stat = entry.stat()
                            states[relative] = (stat.st_mtime_ns, stat.st_size)
                    except OSError:
                        continue
        except OSError:
            continue
    return states


def _is_task_folder(folder: Path, workspace: Path) -> bool:
    """Recognize our own folder and sibling runs in a shared project.

    Args:
        folder: The candidate directory beside or inside the workspace.
        workspace: The task folder of the run currently collecting artifacts.

    Returns:
        Whether ``folder`` is this run's workspace or another generated task
        folder with a matching ``run.json``.
    """
    if folder == workspace:
        return True
    # Only inspect generated names. A project's own TASK.md or run.json is
    # ordinary output unless our observer ties the run to this exact folder.
    if not re.search(r"(?:^|-)[0-9a-f]{12}$", folder.name):
        return False
    summary = folder / RUN_SUMMARY_NAME
    try:
        if not summary.is_file():
            return False
        with summary.open("rb") as source:
            data = json.loads(source.read(MAX_RUN_SUMMARY_BYTES))
    except OSError, ValueError, RecursionError:
        return False
    return (
        isinstance(data, dict)
        and data.get("run_id") == folder.name
        and data.get("workspace") == folder.name
    )


def _scan_artifacts(
    root: Path,
    since: float | None = None,
    workspace: Path | None = None,
    baseline_files: Mapping[str, tuple[int, int]] | None = None,
) -> tuple[list[str], bool]:
    """Enumerate a bounded number of entries outside the event loop.

    The fresh task folder has no baseline. An operator-owned plain project
    folder only contributes files written since the run began.

    Args:
        root: The directory tree to enumerate.
        since: Modification-time boundary for a plain project root, or
            ``None`` for a task folder whose contents all belong to the run.
        workspace: The current run's task folder, used to skip sibling runs
            inside a shared workspace parent.
        baseline_files: Per-run plain-project file state; a file is an
            artifact when its path or ``(mtime_ns, size)`` state differs.

    Returns:
        A sorted list of root-relative artifact paths and whether the scan
        stopped at ``MAX_SCANNED_ENTRIES``.
    """
    artifacts = []
    boundary = since - MTIME_TOLERANCE_SECONDS if since is not None else None
    pending = [root]
    remaining = MAX_SCANNED_ENTRIES
    while pending:
        directory = pending.pop()
        try:
            # scandir can stop even in a huge flat directory. A recursive glob
            # may materialize every sibling before yielding the first entry.
            with os.scandir(directory) as entries:
                for entry in entries:
                    if not remaining:
                        return sorted(artifacts), True
                    remaining -= 1
                    if entry.name == ".git" or (
                        since is None
                        and directory == root
                        and entry.name in TASK_BOOKKEEPING_FILES
                    ):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            child = Path(entry.path)
                            if (
                                workspace is not None
                                and directory == workspace.parent
                                and _is_task_folder(child, workspace)
                            ):
                                continue
                            pending.append(child)
                        elif entry.is_file():
                            relative = Path(entry.path).relative_to(root).as_posix()
                            stat = entry.stat()
                            previous = (
                                baseline_files.get(relative)
                                if baseline_files is not None
                                else None
                            )
                            if previous == (stat.st_mtime_ns, stat.st_size):
                                continue
                            if (
                                previous is None
                                and boundary is not None
                                and stat.st_mtime < boundary
                            ):
                                continue
                            artifacts.append(relative)
                    except OSError:
                        continue
        except OSError:
            continue
    return sorted(artifacts), False


async def _git_artifacts(root: Path, baseline: ArtifactBaseline) -> list[str] | None:
    """Identify worktree changes and commits, excluding pre-existing edits.

    Args:
        root: The Git work tree to read.
        baseline: The per-run snapshot taken before the agent started.

    Returns:
        Sorted changed project-relative paths, or ``None`` when ``root`` is not
        a readable Git work tree.
    """
    state = await _git_state(root)
    if state is None or baseline.git_status is None:
        return None
    status, head = state
    changed, deleted = _porcelain_paths(status)
    if head and head != baseline.git_head:
        if baseline.git_head:
            committed = await _run_git(
                root,
                "diff",
                "--name-only",
                "-z",
                "--diff-filter=ACMRT",
                baseline.git_head,
                head,
                "--",
            )
        else:
            # An unborn branch has no revision to use as a diff base.
            committed = await _run_git(root, "ls-tree", "-r", "-z", "--name-only", head)
        if committed is not None:
            # A path committed during the run may since have been moved or removed.
            changed.update(
                path for path in committed.split("\0") if path and path not in deleted
            )
    changed.difference_update(*_porcelain_paths(baseline.git_status))
    return sorted(changed)


def _exclude_task_paths(paths: list[str], project: Path, workspace: Path) -> list[str]:
    """Filter Git's project-relative paths, reading each run summary at most once.

    Args:
        paths: Project-relative paths from Git.
        project: The Git work tree root that owns the paths.
        workspace: The current run's task folder.

    Returns:
        Paths outside sibling task folders, capped just above ``MAX_ARTIFACTS``
        so the caller can report truncation.
    """
    parent = workspace.parent.relative_to(project)
    prefix = parent.as_posix() + "/" if parent.parts else ""

    @cache
    def is_task(name: str) -> bool:
        return _is_task_folder(workspace.parent / name, workspace)

    files = []
    for path in paths:
        if path.startswith(prefix):
            name, slash, _ = path[len(prefix) :].partition("/")
            if slash and is_task(name):
                continue
        files.append(path)
        # The extra path is enough for collect_artifacts to report truncation.
        if len(files) > MAX_ARTIFACTS:
            break
    return files


async def collect_artifacts(
    baseline: ArtifactBaseline,
    workspace: Path,
    project_dir: Path | None = None,
) -> tuple[list[str], bool]:
    """Return scoped display paths and whether either scan or the report was capped.

    Args:
        baseline: The per-run snapshot of the project root.
        workspace: The task folder that belongs to this run.
        project_dir: An additional external root the agent could write to.

    Returns:
        Root-scoped artifact display paths and whether the list or a scan hit
        its bound.
    """
    local, truncated = await asyncio.to_thread(_scan_artifacts, workspace)
    artifacts = [f"{workspace.name}/{path}" for path in local[: MAX_ARTIFACTS + 1]]
    # A project inside the task folder has already been scanned. If the
    # project contains the workspace root, omit all run folders from its scan.
    if (
        len(artifacts) <= MAX_ARTIFACTS
        and project_dir is not None
        and not project_dir.is_relative_to(workspace)
        and project_dir.is_dir()
    ):
        changed = await _git_artifacts(project_dir, baseline)
        if changed is None:
            changed, limited = await asyncio.to_thread(
                _scan_artifacts,
                project_dir,
                baseline.started_at,
                workspace,
                baseline.project_files,
            )
            truncated |= limited
        elif workspace.is_relative_to(project_dir):
            changed = await asyncio.to_thread(
                _exclude_task_paths, changed, project_dir, workspace
            )
        artifacts.extend(f"project/{path}" for path in changed[: MAX_ARTIFACTS + 1])
    if len(artifacts) > MAX_ARTIFACTS:
        logger.info(
            "Coding task has more artifacts; reporting the first %s.",
            MAX_ARTIFACTS,
        )
        truncated = True
    return artifacts[:MAX_ARTIFACTS], truncated


def _stall_hint(agent: Mapping) -> str:
    """Explain the timeout a non-interactive Claude Code run is likely to hit.

    Claude Code is started with ``-p``, so there is no terminal to answer a
    permission prompt.  ``acceptEdits`` approves edits and nothing more, so a
    task that runs a shell command -- a test suite, a git command -- is waiting
    on an answer that can never come, and only stops when the run times out.
    Saying so turns an unexplained hang into something an operator can fix.
    """
    if str(agent.get("type", "")) != "claude_code":
        return ""
    if str(agent.get("permission_mode", "")) == "bypassPermissions":
        return ""
    return (
        " A non-interactive Claude Code run approves edits only, so a task that "
        "ran a shell command may have been waiting on a permission nothing can "
        "grant; bypassPermissions is what lets those run, and it is only for a "
        "task folder that can be discarded."
    )


async def run_coding_task(
    agent: Mapping,
    *,
    workspace: Path,
    task: str,
    stop_requested: Callable[[], bool] | None = None,
    tool_timeout_seconds: int | None = None,
    started_at: float | None = None,
    on_event=None,
    trace=None,
) -> CodingTaskResult:
    """Run one coding agent on one task and report the outcome.

    Args:
        agent: A normalized coding-agent entry.
        workspace: The task folder to run in.
        task: The complete task text.
        stop_requested: Polled while the child runs, so a withdrawn request
            stops waiting instead of running to completion.
        tool_timeout_seconds: Optional upper bound imposed by the local executor.
        started_at: Optional event-loop timestamp when the caller began work,
            so setup before this function also counts toward the deadline.
        on_event: Optional async callback for each normalized stream event.
        trace: Optional event TraceSpan for lifecycle and progress records.

    Returns:
        The run's status, exit code, artifacts, and final message.  A run that
        could not start at all reports a failure rather than raising.
    """
    timeout_seconds = int(agent.get("timeout_seconds", 0)) or 1
    timeout_source = "coding_agent.timeout_seconds"
    if tool_timeout_seconds is not None and tool_timeout_seconds < timeout_seconds:
        timeout_seconds = tool_timeout_seconds
        timeout_source = "tool_call_timeout"
    loop = asyncio.get_running_loop()
    deadline = (started_at if started_at is not None else loop.time()) + timeout_seconds
    workspace = workspace.resolve()
    project_dir = str(agent.get("project_dir", ""))
    # The CLI runs in this task folder. Match its interpretation of relative paths.
    project_path = (
        (workspace / Path(project_dir).expanduser()).resolve() if project_dir else None
    )
    is_stopped = stop_requested or (lambda: False)
    # Create the observer before anything cancellable, so a run that is stopped
    # while its baseline is read or its child is starting still seals a truthful
    # summary instead of leaving ``run.json`` at its initial "running" state.
    observer = CodingRunObserver(
        agent=agent,
        workspace=workspace,
        run_id=workspace.name,
        timeout_seconds=timeout_seconds,
        timeout_source=timeout_source,
        on_event=on_event,
        trace=trace,
    )
    tree = ProcessTree.create()
    process: asyncio.subprocess.Process | None = None
    baseline = None
    adapter = adapter_for(str(agent.get("type", "")))
    stdout_snapshot: list[str] = []
    streams: list[asyncio.Task] = []
    project_guard = (
        project_path
        if project_path is not None and not project_path.is_relative_to(workspace)
        else None
    )
    try:
        async with _exclusive_project(project_guard, deadline, is_stopped) as acquired:
            with (workspace / OUTPUT_LOG_NAME).open(
                "w", encoding="utf-8", newline=""
            ) as log:
                if acquired:
                    budget = asyncio.timeout_at(deadline)
                    try:
                        async with budget:
                            write_task_file(workspace, task)
                            invocation = build_invocation(agent, workspace=workspace)
                            baseline = await snapshot_artifacts(project_path)
                            await tree.arm()
                            if is_stopped():
                                status = STATUS_CANCELLED
                            elif loop.time() >= deadline:
                                status = STATUS_TIMED_OUT
                            elif (process := await _launch(tree, invocation)) is None:
                                status = STATUS_FAILED
                            else:
                                stdout = _drain_stdout(
                                    process.stdout,
                                    log,
                                    adapter=adapter,
                                    observer=observer,
                                    snapshot=stdout_snapshot,
                                )
                                streams.append(asyncio.create_task(stdout))
                                streams.append(
                                    asyncio.create_task(_drain(process.stderr, log))
                                )
                                streams.append(
                                    asyncio.create_task(
                                        _write_stdin(process, task.encode("utf-8"))
                                    )
                                )
                                streams.append(asyncio.create_task(process.wait()))
                                status = await _wait_for_exit(streams, is_stopped)
                    except TimeoutError:
                        if not budget.expired():
                            raise
                        status = STATUS_TIMED_OUT
                    finally:
                        # The work budget has ended. Reap the tree and join
                        # outstanding writers before closing their log or
                        # publishing a terminal state.
                        if process is not None:
                            await _terminate_guarded(tree, process, *streams)
                else:
                    status = STATUS_CANCELLED if is_stopped() else STATUS_TIMED_OUT

            exit_code = process.returncode if process is not None else None
            stdout_text = "".join(stdout_snapshot)
            last_message = ""
            last_message_path = workspace / LAST_MESSAGE_NAME
            if process is not None and last_message_path.is_file():
                last_message = last_message_path.read_text(
                    encoding="utf-8", errors="replace"
                )
            detail = ""
            if status == STATUS_TIMED_OUT:
                detail = (
                    f"The coding agent ran longer than {timeout_seconds}s "
                    f"({timeout_source}). Output may be incomplete."
                )
                detail += _stall_hint(agent)
            elif status == STATUS_CANCELLED:
                detail = "The coding agent was stopped."
            elif process is None:
                detail = "The coding agent could not be started."
            elif exit_code != 0:
                detail = f"The coding agent exited with code {exit_code}."
                status = STATUS_FAILED
            artifacts = []
            if baseline is not None and process is not None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    detail = (
                        f"{detail} Artifact collection skipped at the deadline."
                    ).strip()
                else:
                    try:
                        async with asyncio.timeout(remaining):
                            artifacts, truncated = await collect_artifacts(
                                baseline, workspace, project_path
                            )
                    except TimeoutError:
                        artifacts = []
                        detail = (
                            f"{detail} Artifact collection stopped at the deadline."
                        ).strip()
                    else:
                        if truncated:
                            detail = f"{detail} Artifact list truncated.".strip()
            if adapter is not None and adapter.skipped_oversized_line:
                # Do not replay the discarded line or earlier progress from the
                # raw tail. A later valid message or Codex's own final file wins.
                stdout_text = ""
                detail = (
                    f"{detail} Oversized output skipped. "
                    "Output and usage may be incomplete."
                ).strip()
            output_text = adapter.final_text if adapter is not None else ""
            if not output_text:
                output_text = agent_result_text(agent, stdout_text, last_message)
            elif str(agent.get("type", "")) == "codex" and last_message.strip():
                output_text = last_message.strip()
            summary = observer.finish(
                status=status,
                exit_code=exit_code,
                artifacts=artifacts,
                detail=detail,
                latest_action=output_text or detail or status,
            )
            detail = str(summary.get("detail", detail))
            return CodingTaskResult(
                status=status,
                exit_code=exit_code,
                workspace=workspace,
                artifacts=artifacts,
                output=truncate_output(
                    output_text,
                    int(agent.get("max_output_chars", 0)) or 1,
                ),
                detail=detail,
                run_id=observer.run_id,
                event_count=observer.events,
                tool_call_count=observer.tool_calls,
                usage=dict(observer.usage),
                summary=summary,
            )
    except asyncio.CancelledError:
        if observer.finished_at is None:
            observer.finish(
                status=STATUS_CANCELLED,
                exit_code=process.returncode if process is not None else None,
                artifacts=[],
                detail="The coding agent was stopped.",
                latest_action="cancelled",
            )
        raise
    except Exception:
        if observer.finished_at is None:
            observer.finish(
                status=STATUS_FAILED,
                exit_code=process.returncode if process is not None else None,
                artifacts=[],
                detail="The coding agent run failed.",
                latest_action="failed",
            )
        raise
    finally:
        observer.close()
        await tree.close()
