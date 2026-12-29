"""Start a child so that stopping it also stops everything it started.

A coding agent CLI is a launcher plus the processes it spawns: Claude Code and
Codex are a wrapper around ``node``.  Stopping only the process this program
started leaves that work running on the host, and a timeout or a withdrawn
request would then be a promise the runtime cannot keep.

POSIX has process groups for this: the child is made a session leader and the
whole group is signalled.  Windows has no equivalent -- ``taskkill /T`` walks a
parent/child snapshot and therefore misses a grandchild whose parent already
exited -- so on Windows the child is instead suspended at birth, bound to a Job
Object, and resumed.  The kernel then applies the job's
``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` to everything the tree starts, including
children of children.

Suspending is what makes that reliable: an assignment that happens after the
child has started is a race, and a launcher that spawns ``node`` and exits
loses it -- the grandchild is already born outside the job and no later signal
can reach it.

This module owns both mechanisms so a caller has one way to start a child and
one way to stop it, whichever platform it is on.
"""

import asyncio
import contextlib
import ctypes.wintypes
import subprocess  # noqa: S404  # subprocess is an intentional runtime dependency
import sys
import threading
import time
from typing import Any

from astrbot import logger

__all__ = ["ProcessTree", "ProcessTreeBindingError", "ThreadAssigner"]

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x0800
# An assignment the kernel guarantees to make before the thread beside it runs.
_JOB_OBJECT_ASSIGN_TIMEOUT_MS = 2_000
_JOB_OBJECT_ASSIGN_POLL_SECONDS = 0.001
# How long the assigner thread gets to park, to bind a child, and to stop.
# The bind is a rendezvous the spawning thread waits on, so it is bounded in
# case the thread never reports back.
_ASSIGNER_START_TIMEOUT = 2.0
_ASSIGNER_ASSIGN_TIMEOUT = 5.0
_ASSIGNER_CLOSE_TIMEOUT = 2.0
# Suspending the child at birth is what makes the assignment race-free.
_CREATE_SUSPENDED = 0x00000004
_TH32CS_SNAPTHREAD = 0x00000004
_THREAD_SUSPEND_RESUME = 0x0002
# PROCESS_SUSPEND_RESUME | PROCESS_SET_QUOTA | PROCESS_TERMINATE, the access a
# job binding needs, plus SYNCHRONIZE to watch the child and
# PROCESS_QUERY_LIMITED_INFORMATION, which IsProcessInJob requires to verify
# the binding.
_PROCESS_ASSIGN_ACCESS = 0x00000002 | 0x0800 | 0x0100 | 0x0001 | 0x00100000 | 0x00001000
_INVALID_HANDLE_VALUE = -1
_ERROR_INSUFFICIENT_BUFFER = 122
# Terminating a job is a kill; there is no polite Windows form of it.
_JOB_TERMINATE_EXIT_CODE = 1


class _ThreadEntry32(ctypes.Structure):
    _fields_ = (
        ("dwSize", ctypes.wintypes.DWORD),
        ("cntUsage", ctypes.wintypes.DWORD),
        ("th32ThreadID", ctypes.wintypes.DWORD),
        ("th32OwnerProcessID", ctypes.wintypes.DWORD),
        ("tpBasePri", ctypes.wintypes.LONG),
        ("tpDeltaPri", ctypes.wintypes.LONG),
        ("dwFlags", ctypes.wintypes.DWORD),
    )


class _BasicLimitInformation(ctypes.Structure):
    _fields_ = (
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.wintypes.DWORD),
        ("SchedulingClass", ctypes.wintypes.DWORD),
    )


class _IoCounters(ctypes.Structure):
    _fields_ = tuple(
        (name, ctypes.c_ulonglong)
        for name in (
            "ReadOperationCount",
            "WriteOperationCount",
            "OtherOperationCount",
            "ReadTransferCount",
            "WriteTransferCount",
            "OtherTransferCount",
        )
    )


class _ExtendedLimitInformation(ctypes.Structure):
    _fields_ = (
        ("BasicLimitInformation", _BasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    )


class _JobAccounting(ctypes.Structure):
    _fields_ = (
        ("TotalUserTime", ctypes.c_longlong),
        ("TotalKernelTime", ctypes.c_longlong),
        ("ThisPeriodTotalUserTime", ctypes.c_longlong),
        ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
        ("TotalPageFaultCount", ctypes.wintypes.DWORD),
        ("TotalProcesses", ctypes.wintypes.DWORD),
        ("ActiveProcesses", ctypes.wintypes.DWORD),
        ("TotalTerminatedProcesses", ctypes.wintypes.DWORD),
    )


def _kernel32() -> Any:
    """Return the Windows kernel library, or ``None`` off Windows."""
    if sys.platform != "win32":
        return None
    return ctypes.WinDLL("kernel32", use_last_error=True)


def _last_error() -> int:
    """Return the calling thread's last Win32 error.

    ``ctypes.get_last_error`` exists only on Windows and only when the library
    that failed was loaded with ``use_last_error``, so it is looked up rather
    than referenced: this module is imported on POSIX as well.
    """
    getter = getattr(ctypes, "get_last_error", None)
    return int(getter()) if getter is not None else 0


_KERNEL32 = _kernel32()
# The call and argument types ctypes cannot infer, declared once at import so a
# wrong one fails here rather than as a misread handle at kill time.
if _KERNEL32 is not None:  # pragma: no cover - Windows only
    _KERNEL32.CreateJobObjectW.restype = ctypes.wintypes.HANDLE
    _KERNEL32.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.wintypes.LPCWSTR)
    _KERNEL32.SetInformationJobObject.restype = ctypes.wintypes.BOOL
    _KERNEL32.SetInformationJobObject.argtypes = (
        ctypes.wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
    )
    _KERNEL32.OpenProcess.restype = ctypes.wintypes.HANDLE
    _KERNEL32.OpenProcess.argtypes = (
        ctypes.wintypes.DWORD,
        ctypes.wintypes.BOOL,
        ctypes.wintypes.DWORD,
    )
    _KERNEL32.AssignProcessToJobObject.restype = ctypes.wintypes.BOOL
    _KERNEL32.AssignProcessToJobObject.argtypes = (
        ctypes.wintypes.HANDLE,
        ctypes.wintypes.HANDLE,
    )
    _KERNEL32.TerminateJobObject.restype = ctypes.wintypes.BOOL
    _KERNEL32.TerminateJobObject.argtypes = (
        ctypes.wintypes.HANDLE,
        ctypes.wintypes.UINT,
    )
    _KERNEL32.QueryInformationJobObject.restype = ctypes.wintypes.BOOL
    _KERNEL32.QueryInformationJobObject.argtypes = (
        ctypes.wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.c_void_p,
    )
    _KERNEL32.IsProcessInJob.restype = ctypes.wintypes.BOOL
    _KERNEL32.IsProcessInJob.argtypes = (
        ctypes.wintypes.HANDLE,
        ctypes.wintypes.HANDLE,
        ctypes.POINTER(ctypes.c_int),
    )
    _KERNEL32.CreateToolhelp32Snapshot.restype = ctypes.wintypes.HANDLE
    _KERNEL32.CreateToolhelp32Snapshot.argtypes = (
        ctypes.wintypes.DWORD,
        ctypes.wintypes.DWORD,
    )
    _KERNEL32.Thread32First.restype = ctypes.wintypes.BOOL
    _KERNEL32.Thread32First.argtypes = (ctypes.wintypes.HANDLE, ctypes.c_void_p)
    _KERNEL32.Thread32Next.restype = ctypes.wintypes.BOOL
    _KERNEL32.Thread32Next.argtypes = (ctypes.wintypes.HANDLE, ctypes.c_void_p)
    _KERNEL32.OpenThread.restype = ctypes.wintypes.HANDLE
    _KERNEL32.OpenThread.argtypes = (
        ctypes.wintypes.DWORD,
        ctypes.wintypes.BOOL,
        ctypes.wintypes.DWORD,
    )
    _KERNEL32.ResumeThread.restype = ctypes.wintypes.DWORD
    _KERNEL32.ResumeThread.argtypes = (ctypes.wintypes.HANDLE,)
    _KERNEL32.CloseHandle.restype = ctypes.wintypes.BOOL
    _KERNEL32.CloseHandle.argtypes = (ctypes.wintypes.HANDLE,)


class ProcessTreeBindingError(RuntimeError):
    """A child could not be bound to its Windows job."""


async def _settle(task: asyncio.Task[Any]) -> None:
    """Wait for a cleanup task even when cancellation arrives again.

    Args:
        task: The background cleanup task to join.
    """
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:  # noqa: BLE001 - cleanup outcome is read by the caller
            break


class ProcessTree:
    """The group or job that owns one child process and everything it starts.

    Create it before spawning, start the child with :meth:`spawn`, and call
    :meth:`stop` to end the whole tree and :meth:`close` once the run is over,
    whether it is still in use or not.
    """

    __slots__ = ("_job", "_assigner")

    def __init__(self, job: int | None = None) -> None:
        self._job = job
        self._assigner: ThreadAssigner | None = None

    @classmethod
    def create(cls, *, allow_breakaway: bool = True) -> ProcessTree:
        """Return a tree whose child can be bound before the child is spawned.

        Args:
            allow_breakaway: Whether a child may leave the job. Callers that
                need the job to be the only cleanup boundary must pass false.

        Returns:
            A tree that owns a job when Windows permits it, otherwise an
            unarmed tree.
        """
        if _KERNEL32 is None:
            return cls()
        job = _KERNEL32.CreateJobObjectW(None, None)
        if not job:
            logger.debug("Could not create a job object; the child is not bound.")
            return cls()
        limits = _ExtendedLimitInformation()
        flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if allow_breakaway:
            flags |= _JOB_OBJECT_LIMIT_BREAKAWAY_OK
        limits.BasicLimitInformation.LimitFlags = flags
        if not _KERNEL32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        ):
            logger.debug("Could not configure the job object; closing it.")
            _KERNEL32.CloseHandle(job)
            return cls()
        return cls(job)

    async def arm(self) -> None:
        """Prepare the tree for a child that does not exist yet.

        Binding a child on Windows is a suspended ``CreateProcess`` plus a job
        assignment made from a different thread, so the plumbing has to be up
        before the spawn.  Putting it up here is what lets :meth:`spawn` hold
        the child until the binding is done.

        Off Windows this does nothing: a session leader is signalled, not
        adopted.
        """
        if self._job is None or _KERNEL32 is None:
            return
        assigner = ThreadAssigner(self)
        try:
            assigner.start()
            ready = await assigner.ready()
        except BaseException:
            # A cancelled arm must not leave the listener parked forever now
            # that it waits without a timeout.
            await assigner.close()
            raise
        if not ready:
            logger.debug("Job binding is unavailable; the child is not bound.")
            await assigner.close()
            return
        self._assigner = assigner

    @property
    def has_job(self) -> bool:
        """Whether this tree owns a Windows job object."""
        return self._job is not None

    def spawn_kwargs(self) -> dict[str, Any]:
        """Return the spawn flags that put the child in a group of its own.

        On Windows the flag detaches the child from this console, so a Ctrl+C
        aimed at AstrBot does not reach it and stopping it does not take
        AstrBot down.  An armed tree also suspends the child, which is what
        leaves room for the binding; :meth:`spawn` is what releases it again.
        On POSIX the flag makes the child a session leader, which is what lets
        a later stop signal its whole group.
        """
        if sys.platform == "win32":
            flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if self._assigner is not None:
                flags |= _CREATE_SUSPENDED
            return {"creationflags": flags}
        return {"start_new_session": True}

    async def spawn(
        self,
        *argv: str,
        require_binding: bool = False,
        **kwargs: Any,
    ) -> asyncio.subprocess.Process:
        """Start a child that belongs to this tree from its first instruction.

        The child is spawned, bound, and only then released.  Binding after a
        suspended child has been released is a race, and a coding agent CLI is a
        launcher: a child that reaches its own ``CreateProcess`` in the window
        between the two leaves a helper outside the job that nothing can later
        reach.  On an armed tree there is no window -- the child is resumed by
        :meth:`ThreadAssigner.assign`, which does not return until the job has
        been told about it.

        Args:
            *argv: The program and its arguments.
            require_binding: Raise instead of returning an unbound child. Use
                this when the caller's cleanup guarantee depends on the job.
            **kwargs: Anything else ``create_subprocess_exec`` accepts.

        Returns:
            The running child.

        Raises:
            ProcessTreeBindingError: The child could not be bound while
                ``require_binding`` is true. The child has been killed and
                reaped before this is raised.
        """
        if require_binding and self._assigner is None:
            raise ProcessTreeBindingError(
                "Could not arm the job before spawning the child."
            )
        kwargs.update(self.spawn_kwargs())
        process = await asyncio.create_subprocess_exec(*argv, **kwargs)
        assigner = self._assigner
        bind_task: asyncio.Task[bool] | None = None
        try:
            if assigner is not None:
                bound = await assigner.assign(
                    process.pid,
                    resume_on_failure=not require_binding,
                )
            elif self._job is not None and _KERNEL32 is not None:
                # Unarmed Windows: the child is already running, so the best that
                # is left is binding it from a thread that can wait on it.
                bind_task = asyncio.create_task(
                    asyncio.to_thread(self._bind_blocking, process.pid)
                )
                bound = await asyncio.shield(bind_task)
            else:
                # POSIX uses a session and has no job to bind.
                bound = True
        except BaseException:
            # Cancellation after the child was created must still reap it, in
            # case it was never assigned to a job or its own session.
            unarmed_windows = (
                _KERNEL32 is not None and assigner is None and self._job is not None
            )
            unbound_stop: asyncio.Task[Any] | None = None
            if unarmed_windows:
                # The child was already running before its job binding
                # finished, so descendants it started may sit outside the job.
                # Start the parent/child tree snapshot while the launcher is
                # still alive; terminating the job alone cannot reach them.
                unbound_stop = asyncio.create_task(
                    asyncio.to_thread(self._stop_unbound_windows, process)
                )
            bound_before_cancel = False
            if bind_task is not None:
                await _settle(bind_task)
                if not bind_task.cancelled():
                    try:
                        bound_before_cancel = bool(bind_task.result())
                    except Exception:  # noqa: BLE001 - cleanup continues regardless
                        bound_before_cancel = False
            if unbound_stop is not None:
                await _settle(unbound_stop)
            if unarmed_windows and bound_before_cancel:
                job_stop = asyncio.create_task(
                    asyncio.to_thread(self._stop_windows, process)
                )
                await _settle(job_stop)
            try:
                process.kill()
            except ProcessLookupError:
                logger.debug("The child exited before cancellation cleanup.")
            try:
                await asyncio.wait_for(process.wait(), 5)
            except TimeoutError:
                logger.warning("The cancelled child did not exit after being killed.")
            except asyncio.CancelledError:
                # A repeat cancellation interrupts the wait; the outer
                # cancellation is re-raised right below.
                pass
            raise
        if bound or not require_binding:
            return process
        try:
            process.kill()
        except ProcessLookupError:
            logger.debug("The unbound child exited before it could be killed.")
        try:
            await asyncio.wait_for(process.wait(), 5)
        except TimeoutError:
            logger.warning("The unbound child did not exit after binding failed.")
        raise ProcessTreeBindingError("Could not bind the child process to its job.")

    def _bind_blocking(self, pid: int) -> bool:
        """Assign one child to this tree's job.

        Returns:
            Whether the job owns the child after the call.
        """
        if _KERNEL32 is None or self._job is None:
            return True
        # PROCESS_SET_QUOTA | PROCESS_TERMINATE, the access a job needs.
        handle = _KERNEL32.OpenProcess(_PROCESS_ASSIGN_ACCESS, False, pid)
        if not handle:
            logger.debug(
                "Could not open the child process to bind it to its job: err=%s",
                _last_error(),
            )
            return False
        try:
            if not _KERNEL32.AssignProcessToJobObject(self._job, handle):
                logger.debug(
                    "Could not bind the child process to its job: err=%s",
                    _last_error(),
                )
                return False
            return True
        finally:
            _KERNEL32.CloseHandle(handle)

    def stop(self, process: object, *, force: bool) -> None:
        """Signal the whole tree.

        Args:
            process: The child that was adopted by this tree.
            force: Whether to kill instead of asking.  Windows has no polite
                form of a tree stop, so both values kill there.
        """
        if _KERNEL32 is not None:
            self._stop_windows(process)
            return
        self._stop_posix(process, force=force)

    def _stop_windows(self, process: object) -> None:
        if self._job is not None and _KERNEL32.TerminateJobObject(
            self._job, _JOB_TERMINATE_EXIT_CODE
        ):
            return
        if self._job is not None:
            logger.debug("Could not terminate the job object; falling back.")
        pid = getattr(process, "pid", None)
        if isinstance(pid, int):
            self._taskkill_tree(pid)

    def _stop_unbound_windows(self, process: object) -> None:
        """Stop a Windows child and its descendants before its job owns them.

        An unarmed tree can be cancelled while the child is still running and
        before the job binding completes. Descendants it already started are
        outside the job, so the parent/child snapshot is the only way left to
        reach the whole tree.

        Args:
            process: The running child whose tree should be stopped.
        """
        pid = getattr(process, "pid", None)
        if isinstance(pid, int):
            self._taskkill_tree(pid)

    def _taskkill_tree(self, pid: int) -> None:
        """Ask Windows to terminate one process and its descendants.

        Args:
            pid: The process identifier whose tree should be killed.
        """
        try:
            subprocess.run(  # noqa: S603
                ["taskkill", "/F", "/T", "/PID", str(pid)],  # noqa: S607  # fixed system utility invocation
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("Could not stop the coding agent's tree: %s", exc)

    def active_processes(self) -> int:
        """Return how many processes the Windows job still owns.

        Returns:
            The job's current active process count, or zero off Windows or when
            the tree has no job.

        Raises:
            OSError: If Windows cannot read the job's accounting information.
        """
        if self._job is None or _KERNEL32 is None:
            return 0
        accounting = _JobAccounting()
        if not _KERNEL32.QueryInformationJobObject(
            self._job,
            _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
            ctypes.byref(accounting),
            ctypes.sizeof(accounting),
            None,
        ):
            raise OSError(
                f"Could not query the job object: err={_last_error()}"
            ) from None
        return int(accounting.ActiveProcesses)

    def _stop_posix(self, process: object, *, force: bool) -> None:
        import os
        import signal

        pid = getattr(process, "pid", None)
        if isinstance(pid, int):
            group_signal = signal.SIGKILL if force else signal.SIGTERM
            try:
                os.killpg(pid, group_signal)
                return
            except ProcessLookupError:
                return
            except PermissionError:
                # macOS reports an already-reaped group this way; anything else
                # means the child is not a group leader, so fall through.
                pass
        try:
            if force:
                process.kill()  # type: ignore[attr-defined]
            else:
                process.terminate()  # type: ignore[attr-defined]
        except AttributeError, ProcessLookupError:
            return

    async def close(self) -> None:
        """Release the tree's own resources.

        Closing a job whose limit flag is ``KILL_ON_JOB_CLOSE`` ends whatever is
        still in it, which is the point: a run that finished while a helper it
        started kept going does not leave that helper behind.
        """
        assigner = self._assigner
        self._assigner = None
        # Claim the job before awaiting the listener: cleanup paths can call
        # close concurrently, and a second CloseHandle on a reused handle value
        # would close an unrelated kernel object.
        job = self._job
        self._job = None
        try:
            if assigner is not None:
                await assigner.close()
        finally:
            if job is not None and _KERNEL32 is not None:
                _KERNEL32.CloseHandle(job)


class ThreadAssigner:
    """Bind a child to its job while the child is still suspended.

    Windows has to be told about a process after ``CreateProcess`` returns and
    before that process runs, and there is no flag to put a child in a job the
    way ``start_new_session`` puts it in a group.  A thread is started before
    the spawn and parked on its first instruction; the spawning thread hands it
    the ``(job, pid)`` pair and the two rendezvous there.

    Without that rendezvous the assignment races the child: a launcher that
    starts ``node`` and exits within it leaves the grandchild outside the job,
    where ``TerminateJobObject`` can never reach it.

    Binding is best effort. A child whose assignment the kernel refuses -- an
    already-running one on a machine that forbids job nesting, say -- is
    resumed and its tree falls back to killing the process directly.
    """

    __slots__ = (
        "_args",
        "_assigned",
        "_event",
        "_job",
        "_ready",
        "_result",
        "_resume_on_failure",
        "_thread",
    )

    def __init__(self, tree: ProcessTree) -> None:
        self._job = tree._job
        self._args: tuple[int, int] | None = None
        self._event = threading.Event()
        self._ready = threading.Event()
        self._assigned = threading.Event()
        self._result = False
        self._resume_on_failure = True
        self._thread = threading.Thread(
            target=self._listener, name="process-tree-assigner", daemon=True
        )

    def start(self) -> None:
        """Start the listener; the child may not be spawned until it is ready."""
        self._thread.start()

    async def ready(self) -> bool:
        """Wait for the listener to be parked, so a spawn cannot outrun it."""
        return await asyncio.to_thread(self._ready.wait, _ASSIGNER_START_TIMEOUT)

    async def assign(
        self,
        pid: int,
        *,
        resume_on_failure: bool = True,
    ) -> bool:
        """Hand one suspended child to the listener and wait for the binding.

        The child stays suspended until the listener resumes it, so returning
        from here means the job already knows about the child and about
        everything the child goes on to start.

        Args:
            pid: The suspended child to bind.
            resume_on_failure: Resume the child when the job refuses it. Pass
                false when the caller must kill the child before it runs.

        Returns:
            Whether the job owns the child.
        """
        if not self._thread.is_alive():  # pragma: no cover - listener crashed
            if resume_on_failure:
                _resume(pid)
            return False
        job = self._job
        if job is None:  # pragma: no cover - an unarmed tree never gets here
            if resume_on_failure:
                _resume(pid)
            return False
        self._resume_on_failure = resume_on_failure
        self._args = (job, pid)
        self._event.set()
        await asyncio.to_thread(self._assigned.wait, _ASSIGNER_ASSIGN_TIMEOUT)
        return self._result

    async def close(self) -> None:
        """Stop the listener and let it go, whether or not it was ever used."""
        self._event.set()
        await asyncio.to_thread(self._thread.join, _ASSIGNER_CLOSE_TIMEOUT)

    def _listener(self) -> None:
        """Wait for a pid, bind it, and resume it."""
        try:
            self._ready.set()
            # Wait until either a child is handed over or close() signals the
            # listener. A timeout here would let a slow arm-to-spawn gap leave
            # a CREATE_SUSPENDED child permanently suspended.
            self._event.wait()
            if self._args is None:
                return  # Closing a tree that was never handed a child.
            self._result = self._assign(
                *self._args,
                resume_on_failure=self._resume_on_failure,
            )
        except Exception:  # noqa: BLE001 - a broken listener must not crash the run
            logger.debug(
                "The job-binding thread stopped before reporting a result.",
                exc_info=True,
            )
        finally:
            self._assigned.set()

    def _assign(
        self,
        job: int,
        pid: int,
        *,
        resume_on_failure: bool,
    ) -> bool:
        """Bind one suspended process and release it when appropriate.

        The child is created suspended, so nothing else is coming to start it.
        A refused assignment leaves it suspended when the caller needs to kill
        it before it can run.

        Args:
            job: The job handle that should own the child.
            pid: The suspended child.
            resume_on_failure: Resume the child after a refused assignment.

        Returns:
            Whether the job owns the child after the call.
        """
        done = False
        handle = _KERNEL32.OpenProcess(_PROCESS_ASSIGN_ACCESS, False, pid)
        if not handle:
            logger.debug(
                "Could not open the child process to bind it to its job: err=%s",
                _last_error(),
            )
        else:
            try:
                done = bool(_KERNEL32.AssignProcessToJobObject(job, handle))
                if done:
                    done = _wait_until_in_job(handle, job)
                if not done:
                    logger.debug(
                        "Could not bind the child process to its job: err=%s",
                        _last_error(),
                    )
            finally:
                _KERNEL32.CloseHandle(handle)
        if done or resume_on_failure:
            _resume(pid)
        return done


def _wait_until_in_job(handle: int, job: int) -> bool:
    """Return whether ``handle`` is in ``job``, waiting out a late assignment.

    Windows does not promise that a process is in its job the moment the
    assignment returns, so the caller samples the kernel until it is.
    """
    deadline = time.monotonic() + _JOB_OBJECT_ASSIGN_TIMEOUT_MS / 1000
    while True:
        in_job = ctypes.c_int()
        if _KERNEL32.IsProcessInJob(handle, job, ctypes.byref(in_job)):
            if in_job.value:
                return True
        elif _last_error() != _ERROR_INSUFFICIENT_BUFFER:
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(_JOB_OBJECT_ASSIGN_POLL_SECONDS)


def _resume(pid: int) -> None:
    """Start a process that was created suspended.

    The thread is looked up by owner rather than by the id ``CreateProcess``
    reported: on Windows 11 the thread that runs first is not always the one
    that was created with the process.
    """
    # TH31: SuspendThread reports failure by returning -1, not 0.
    with contextlib.suppress(OSError):
        snapshot = _KERNEL32.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
        if snapshot == _INVALID_HANDLE_VALUE:
            logger.debug("Could not enumerate threads to release process %s.", pid)
            return
        try:
            entry = _ThreadEntry32()
            entry.dwSize = ctypes.sizeof(entry)
            found = _KERNEL32.Thread32First(snapshot, ctypes.byref(entry))
            while found:
                if entry.th32OwnerProcessID == pid:
                    handle = _KERNEL32.OpenThread(
                        _THREAD_SUSPEND_RESUME, False, entry.th32ThreadID
                    )
                    if handle:
                        try:
                            if _KERNEL32.ResumeThread(handle) == 0xFFFFFFFF:
                                logger.debug(
                                    "Could not resume a thread of process %s.", pid
                                )
                        finally:
                            _KERNEL32.CloseHandle(handle)
                found = _KERNEL32.Thread32Next(snapshot, ctypes.byref(entry))
        finally:
            _KERNEL32.CloseHandle(snapshot)
