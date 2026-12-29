"""Tests for SessionLockManager with multi-event-loop isolation."""

import asyncio
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.astr_agent_runtime.main_agent import MainAgentBuildConfig
from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal
from astrbot.core.star.session_llm_manager import SessionServiceManager
from astrbot.core.utils.session_lock import SessionLockManager
from tests.unit.agent_sub_stage_support import (
    FakeInternalProcessEvent,
    _internal_plugin_context,
    _pipeline_context,
)


class TestSessionLockManagerBasic:
    """Basic functionality tests."""

    def test_init(self):
        """Test manager initialization."""
        manager = SessionLockManager()
        assert manager._state_guard is not None
        assert manager._loop_managers is not None

    @pytest.mark.asyncio
    async def test_acquire_release_lock(self):
        """Test basic lock acquire and release."""
        manager = SessionLockManager()
        session_id = "test-session"

        async with manager.acquire_lock(session_id):
            # Lock acquired successfully
            pass

        # Lock should be released and cleaned up
        state = manager._get_loop_manager()
        assert session_id not in state._locks
        assert session_id not in state._lock_count

    @pytest.mark.asyncio
    async def test_lock_is_reusable(self):
        """Test that locks can be acquired multiple times."""
        manager = SessionLockManager()
        session_id = "test-session"

        async with manager.acquire_lock(session_id):
            pass

        async with manager.acquire_lock(session_id):
            pass

        # Both acquisitions should succeed


class TestCrossLoopIsolation:
    """Tests for event loop isolation."""

    @pytest.mark.asyncio
    async def test_different_loops_have_different_managers(self):
        """Test that different event loops get different per-loop managers."""
        manager = SessionLockManager()

        # Get manager for current loop
        manager1 = manager._get_loop_manager()

        # Run in a different event loop
        def run_in_new_loop():
            new_loop = asyncio.new_event_loop()
            try:
                asyncio.set_event_loop(new_loop)

                async def get_manager():
                    return manager._get_loop_manager()

                return new_loop.run_until_complete(get_manager())
            finally:
                new_loop.close()
                asyncio.set_event_loop(None)

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(run_in_new_loop)
            manager2 = future.result()

        # Should be different manager instances
        assert manager1 is not manager2

    @pytest.mark.asyncio
    async def test_locks_isolated_across_loops(self):
        """Test that locks from different loops are isolated."""
        manager = SessionLockManager()
        session_id = "shared-session"
        results: list[str] = []
        acquired_together = threading.Barrier(2, timeout=1)

        async def acquire_in_loop(loop_id: int):
            """Acquire lock in a new event loop."""
            async with manager.acquire_lock(session_id):
                results.append(f"loop-{loop_id}-acquired")
                acquired_together.wait()
                results.append(f"loop-{loop_id}-released")

        def run_in_thread(loop_id: int):
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(acquire_in_loop(loop_id))
            finally:
                loop.close()
                asyncio.set_event_loop(None)

        # Run two loops concurrently - they should NOT block each other
        # because locks are isolated per-loop
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(run_in_thread, i) for i in range(2)]
            for f in futures:
                f.result(timeout=2)

        assert set(results) == {
            "loop-0-acquired",
            "loop-0-released",
            "loop-1-acquired",
            "loop-1-released",
        }
        first_release = min(
            results.index("loop-0-released"), results.index("loop-1-released")
        )
        assert results.index("loop-0-acquired") < first_release
        assert results.index("loop-1-acquired") < first_release

    @pytest.mark.asyncio
    async def test_same_loop_blocks_on_same_session(self):
        """Test that same loop blocks when acquiring same session lock."""
        manager = SessionLockManager()
        session_id = "test-session"
        execution_order: list[str] = []
        first_acquired = asyncio.Event()
        second_attempted = asyncio.Event()
        second_acquired = asyncio.Event()
        release_first = asyncio.Event()

        async def task1():
            async with manager.acquire_lock(session_id):
                execution_order.append("task1-start")
                first_acquired.set()
                await release_first.wait()
                execution_order.append("task1-end")

        async def task2():
            await first_acquired.wait()
            execution_order.append("task2-attempt")
            second_attempted.set()
            async with manager.acquire_lock(session_id):
                second_acquired.set()
                execution_order.append("task2-start")
                execution_order.append("task2-end")

        first_task = asyncio.create_task(task1())
        second_task = asyncio.create_task(task2())
        try:
            await asyncio.wait_for(first_acquired.wait(), timeout=1)
            await asyncio.wait_for(second_attempted.wait(), timeout=1)
            assert not second_acquired.is_set()
        finally:
            release_first.set()
            await asyncio.gather(first_task, second_task)

        # task2 should wait for task1 to finish
        assert execution_order.index("task1-start") < execution_order.index("task1-end")
        assert execution_order.index("task1-end") < execution_order.index("task2-start")


class TestConcurrency:
    """Tests for concurrent access."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("provider_enabled", "session_enabled"),
        [(False, True), (True, False)],
    )
    async def test_waiting_llm_request_rechecks_enabled_status(
        self,
        monkeypatch,
        provider_enabled,
        session_enabled,
    ):
        """A queued request must honor LLM status changes made while waiting."""
        session_id = "disabled-while-waiting"
        manager = SessionLockManager()
        typing_started = asyncio.Event()
        config = {"provider_settings": {"enable": True}}
        build_main_agent = AsyncMock(return_value=None)

        stage = internal.InternalAgentSubStage.__new__(internal.InternalAgentSubStage)
        stage.streaming_response = False
        stage.show_tool_use = True
        stage.show_tool_call_result = False
        stage.show_reasoning = False
        stage.buffer_intermediate_messages = False
        stage.max_step = 5
        stage.unsupported_streaming_strategy = "turn_off"
        stage.conv_manager = SimpleNamespace(update_conversation=AsyncMock())
        stage.main_agent_cfg = MainAgentBuildConfig(tool_call_timeout=1)
        stage.ctx = _pipeline_context(_internal_plugin_context())
        stage.ctx.execution_context.session_lock_manager = manager
        stage.ctx.execution_context.get_config = lambda **_kwargs: config
        stage.session_services = SessionServiceManager(SimpleNamespace())

        event = FakeInternalProcessEvent(message_str="hello")
        event.unified_msg_origin = session_id

        async def send_typing():
            typing_started.set()

        event.send_typing = send_typing

        monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
        monkeypatch.setattr(internal, "build_main_agent", build_main_agent)
        monkeypatch.setattr(
            SessionServiceManager,
            "should_process_llm_request",
            AsyncMock(return_value=session_enabled),
        )

        async def process_request():
            async for _ in stage.process(event):
                pass

        async with manager.acquire_lock(session_id):
            task = asyncio.create_task(process_request())
            await asyncio.wait_for(typing_started.wait(), timeout=5)
            config["provider_settings"]["enable"] = provider_enabled

        await task

        build_main_agent.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_concurrent_acquisitions_same_loop(self):
        """Test concurrent lock acquisitions on the same loop."""
        manager = SessionLockManager()
        session_id = "concurrent-session"
        acquired_count = 0
        max_concurrent = 0
        attempted = [asyncio.Event() for _ in range(5)]
        first_acquired = asyncio.Event()
        release = asyncio.Event()

        async def acquire_and_check(index: int):
            nonlocal acquired_count, max_concurrent
            attempted[index].set()
            async with manager.acquire_lock(session_id):
                acquired_count += 1
                max_concurrent = max(max_concurrent, acquired_count)
                first_acquired.set()
                await release.wait()
                acquired_count -= 1

        # Run multiple concurrent tasks
        tasks = [asyncio.create_task(acquire_and_check(index)) for index in range(5)]
        try:
            await asyncio.wait_for(
                asyncio.gather(*(event.wait() for event in attempted)), timeout=1
            )
            await asyncio.wait_for(first_acquired.wait(), timeout=1)
            assert max_concurrent == 1
        finally:
            release.set()
            await asyncio.gather(*tasks)

        # Max concurrent should be 1 (lock serializes access)
        assert max_concurrent == 1

    @pytest.mark.asyncio
    async def test_thread_safety_of_loop_manager_creation(self):
        """Test that _get_loop_manager is thread-safe."""
        manager = SessionLockManager()
        managers = []
        errors = []

        def create_loop_and_get_manager():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:

                async def get_mgr():
                    return manager._get_loop_manager()

                mgr = loop.run_until_complete(get_mgr())
                managers.append(mgr)
            except Exception as e:
                errors.append(e)
            finally:
                loop.close()
                asyncio.set_event_loop(None)

        threads = [
            threading.Thread(target=create_loop_and_get_manager) for _ in range(10)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(errors) == 0
        # All managers should be valid
        for m in managers:
            assert hasattr(m, "_locks")
            assert hasattr(m, "_access_lock")


class TestEventLoopCleanup:
    """Tests for event loop cleanup behavior."""

    @pytest.mark.asyncio
    async def test_weakref_cleanup_on_loop_close(self):
        """Test that per-loop managers are cleaned up when loop is closed."""
        manager = SessionLockManager()
        loop_ref: weakref.ref[asyncio.AbstractEventLoop] | None = None

        def run_in_new_loop():
            nonlocal loop_ref
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop_ref = weakref.ref(loop)

            async def use_lock():
                async with manager.acquire_lock("test-session"):
                    pass
                return manager._get_loop_manager()

            try:
                per_loop_mgr = loop.run_until_complete(use_lock())
                # Keep a weak ref to the per-loop manager
                return weakref.ref(per_loop_mgr)
            finally:
                loop.close()
                asyncio.set_event_loop(None)

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(run_in_new_loop)
            per_loop_mgr_ref = future.result()

        # Give time for weakref cleanup
        import gc

        gc.collect()

        # The per-loop manager should be cleaned up when the loop is closed
        # because WeakKeyDictionary removes entries when the key (loop) is gone
        per_loop_mgr = per_loop_mgr_ref()
        loop = loop_ref() if loop_ref is not None else None
        assert per_loop_mgr is None or loop is None

    @pytest.mark.asyncio
    async def test_access_after_loop_close_in_new_loop_works(self):
        """Test that accessing from a new loop after old loop closes works."""
        manager = SessionLockManager()

        # Use lock in current loop
        async with manager.acquire_lock("session-1"):
            pass

        # Simulate old loop being closed and new loop being created
        def run_in_new_loop():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:

                async def use_lock():
                    # Should work without issues in new loop
                    async with manager.acquire_lock("session-2"):
                        return "success"

                return loop.run_until_complete(use_lock())
            finally:
                loop.close()
                asyncio.set_event_loop(None)

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(run_in_new_loop)
            result = future.result()

        assert result == "success"


class TestIssue5464:
    """Tests for issue #5464: Multiple OneBot instances with different event loops.

    Issue: Running multiple OneBot adapter instances causes
    "is bound to a different event loop" error.
    """

    @pytest.mark.asyncio
    async def test_multiple_event_loops_no_cross_loop_error(self):
        """Test that multiple event loops don't cause cross-loop binding errors.

        This simulates the scenario where multiple OneBot instances
        (each potentially running in different event loops) access the
        same SessionLockManager concurrently.
        """
        errors: list[Exception] = []
        results: list[str] = []
        manager = SessionLockManager()

        def simulate_onebot_instance(instance_id: int, session_ids: list[str]):
            """Simulate a OneBot instance running in its own event loop."""
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:

                async def process_messages():
                    for session_id in session_ids:
                        try:
                            async with manager.acquire_lock(session_id):
                                results.append(f"instance-{instance_id}-{session_id}")
                        except Exception as e:
                            errors.append(e)

                loop.run_until_complete(process_messages())
            finally:
                loop.close()
                asyncio.set_event_loop(None)

        # Simulate 4 OneBot instances (as in the issue report)
        # Each handles multiple sessions concurrently
        threads = []
        for i in range(4):
            sessions = [f"session-{i}-1", f"session-{i}-2", f"session-{i}-3"]
            t = threading.Thread(target=simulate_onebot_instance, args=(i, sessions))
            threads.append(t)

        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Should have no errors (especially no "bound to a different event loop")
        assert len(errors) == 0, f"Errors occurred: {errors}"
        assert len(results) == 12  # 4 instances * 3 sessions each

    @pytest.mark.asyncio
    async def test_lock_object_not_shared_across_loops(self):
        """Verify that asyncio.Lock objects are not shared across event loops.

        The root cause of issue #5464 was that Lock objects created in one
        event loop were being used in another, causing the error.
        """
        manager = SessionLockManager()
        session_id = "shared-session-id"
        locks: list[asyncio.Lock] = []
        lock_id_lock = threading.Lock()

        def get_lock_in_new_loop():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:

                async def acquire_and_capture():
                    # Get the per-loop manager
                    per_loop_mgr = manager._get_loop_manager()
                    # Keep every lock alive until the final identity check.
                    # Otherwise a closed loop can release a lock and let Python
                    # reuse its address for a later lock.
                    async with per_loop_mgr._access_lock:
                        lock = per_loop_mgr._locks[session_id]
                        with lock_id_lock:
                            locks.append(lock)
                    async with manager.acquire_lock(session_id):
                        pass

                loop.run_until_complete(acquire_and_capture())
            finally:
                loop.close()
                asyncio.set_event_loop(None)

        # Run multiple loops concurrently
        threads = [threading.Thread(target=get_lock_in_new_loop) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Each loop should have its own live Lock object.
        assert len(locks) == 5
        assert len({id(lock) for lock in locks}) == 5

    @pytest.mark.asyncio
    async def test_concurrent_access_same_session_different_loops(self):
        """Test that same session ID accessed from different loops doesn't block.

        This verifies the fix: locks are isolated per event loop,
        so different loops can acquire the "same" session lock concurrently.
        """
        manager = SessionLockManager()
        session_id = "global-session"
        entered_loop_ids: list[int] = []
        entered_lock = threading.Lock()
        acquired_together = threading.Barrier(3, timeout=1)

        def acquire_lock_in_loop(loop_id: int):
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:

                async def acquire():
                    async with manager.acquire_lock(session_id):
                        with entered_lock:
                            entered_loop_ids.append(loop_id)
                        acquired_together.wait()

                loop.run_until_complete(acquire())
            finally:
                loop.close()
                asyncio.set_event_loop(None)

        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = [executor.submit(acquire_lock_in_loop, i) for i in range(3)]
            for future in futures:
                future.result(timeout=2)

        assert set(entered_loop_ids) == {0, 1, 2}


class TestBoundedPending:
    """Tests for bounded waiting-turn admission."""

    @pytest.mark.asyncio
    async def test_max_pending_excludes_active_and_reuses_cancelled_slot(self):
        manager = SessionLockManager()
        session_id = "bounded-session"
        active_acquired = asyncio.Event()
        release_active = asyncio.Event()
        events: list[str] = []

        async def run(label: str, hold: bool = False):
            async with manager.acquire_lock(session_id, max_pending=2):
                events.append(f"{label}-start")
                if hold:
                    active_acquired.set()
                    await release_active.wait()
                events.append(f"{label}-end")

        first = asyncio.create_task(run("first", hold=True))
        await asyncio.wait_for(active_acquired.wait(), timeout=1)
        state = manager._get_loop_manager()

        second = asyncio.create_task(run("second"))
        third = asyncio.create_task(run("third"))
        for _ in range(100):
            if state._lock_count.get(session_id, 0) == 3:
                break
            await asyncio.sleep(0)
        assert state._lock_count[session_id] == 3

        with pytest.raises(asyncio.QueueFull):
            async with manager.acquire_lock(session_id, max_pending=2):
                pass
        assert state._lock_count[session_id] == 3

        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        assert state._lock_count[session_id] == 2

        replacement = asyncio.create_task(run("replacement"))
        for _ in range(100):
            if state._lock_count.get(session_id, 0) == 3:
                break
            await asyncio.sleep(0)
        assert state._lock_count[session_id] == 3

        release_active.set()
        await asyncio.gather(first, third, replacement)

        assert events == [
            "first-start",
            "first-end",
            "third-start",
            "third-end",
            "replacement-start",
            "replacement-end",
        ]
        assert session_id not in state._locks
        assert session_id not in state._lock_count

    @pytest.mark.asyncio
    async def test_stopped_waiters_do_not_consume_pending_slots(self):
        manager = SessionLockManager()
        session_id = "stopped-pending-session"
        active_acquired = asyncio.Event()
        release_active = asyncio.Event()
        stopped_labels: set[str] = set()
        events: list[str] = []

        async def run(label: str, *, hold: bool = False) -> None:
            def should_abort() -> bool:
                return label in stopped_labels

            async with manager.acquire_lock(
                session_id,
                max_pending=1,
                should_abort=should_abort,
            ):
                if should_abort():
                    return
                events.append(f"{label}-start")
                if hold:
                    active_acquired.set()
                    await release_active.wait()
                events.append(f"{label}-end")

        holder = asyncio.create_task(run("holder", hold=True))
        await asyncio.wait_for(active_acquired.wait(), timeout=1)
        state = manager._get_loop_manager()

        stopped_labels.add("prestopped")
        pre_stopped_waiter = asyncio.create_task(run("prestopped"))
        stopped_waiter = asyncio.create_task(run("stopped"))
        for _ in range(100):
            if state._lock_count.get(session_id, 0) == 3:
                break
            await asyncio.sleep(0)
        assert state._lock_count[session_id] == 3

        stopped_labels.add("stopped")
        live_waiter = asyncio.create_task(run("live"))
        for _ in range(100):
            if state._lock_count.get(session_id, 0) == 4:
                break
            await asyncio.sleep(0)
        assert state._lock_count[session_id] == 4

        with pytest.raises(asyncio.QueueFull):
            async with manager.acquire_lock(
                session_id,
                max_pending=1,
                should_abort=lambda: False,
            ):
                pass

        release_active.set()
        await asyncio.gather(
            holder,
            pre_stopped_waiter,
            stopped_waiter,
            live_waiter,
        )

        assert events == ["holder-start", "holder-end", "live-start", "live-end"]
        assert session_id not in state._locks
        assert session_id not in state._lock_count
        assert session_id not in state._waiters

    @pytest.mark.asyncio
    async def test_max_pending_zero_allows_only_the_active_holder(self):
        manager = SessionLockManager()
        session_id = "zero-pending-session"
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold():
            async with manager.acquire_lock(session_id, max_pending=0):
                entered.set()
                await release.wait()

        holder = asyncio.create_task(hold())
        await asyncio.wait_for(entered.wait(), timeout=1)

        with pytest.raises(asyncio.QueueFull):
            async with manager.acquire_lock(session_id, max_pending=0):
                pass

        release.set()
        await holder
        state = manager._get_loop_manager()
        assert session_id not in state._locks
        assert session_id not in state._lock_count


class TestEdgeCases:
    """Tests for edge cases."""

    @pytest.mark.asyncio
    async def test_empty_session_id(self):
        """Test with empty session ID."""
        manager = SessionLockManager()

        async with manager.acquire_lock(""):
            pass

        # Should work without issues

    @pytest.mark.asyncio
    async def test_special_characters_in_session_id(self):
        """Test with special characters in session ID."""
        manager = SessionLockManager()
        session_id = "session-with-special-chars!@#$%^&*()"

        async with manager.acquire_lock(session_id):
            pass

        # Should work without issues

    @pytest.mark.asyncio
    async def test_very_long_session_id(self):
        """Test with very long session ID."""
        manager = SessionLockManager()
        session_id = "a" * 10000

        async with manager.acquire_lock(session_id):
            pass

        # Should work without issues

    @pytest.mark.asyncio
    async def test_lock_not_held_after_context_exit(self):
        """Test that lock is released after context manager exit."""
        manager = SessionLockManager()
        session_id = "test-session"

        async with manager.acquire_lock(session_id):
            state = manager._get_loop_manager()
            # Lock should exist and have count 1
            assert session_id in state._locks
            assert state._lock_count[session_id] == 1

        # After exit, lock should be cleaned up
        state = manager._get_loop_manager()
        assert session_id not in state._locks
        assert session_id not in state._lock_count

    @pytest.mark.asyncio
    async def test_exception_during_lock(self):
        """Test that lock is released even if exception occurs."""
        manager = SessionLockManager()
        session_id = "test-session"

        with pytest.raises(ValueError):
            async with manager.acquire_lock(session_id):
                raise ValueError("test error")

        # Lock should still be released
        state = manager._get_loop_manager()
        assert session_id not in state._locks
        assert session_id not in state._lock_count

    @pytest.mark.asyncio
    async def test_nested_lock_different_sessions(self):
        """Test nested locks on different sessions."""
        manager = SessionLockManager()

        async with manager.acquire_lock("session-1"):
            async with manager.acquire_lock("session-2"):
                state = manager._get_loop_manager()
                assert "session-1" in state._locks
                assert "session-2" in state._locks
                assert state._lock_count["session-1"] == 1
                assert state._lock_count["session-2"] == 1

        state = manager._get_loop_manager()
        assert "session-1" not in state._locks
        assert "session-2" not in state._locks

    @pytest.mark.asyncio
    async def test_reentrant_lock_same_session(self):
        """Test reentrant locking on same session (should block)."""
        manager = SessionLockManager()
        session_id = "test-session"
        order: list[str] = []
        outer_acquired = asyncio.Event()
        inner_attempted = asyncio.Event()
        inner_acquired = asyncio.Event()
        release_outer = asyncio.Event()

        async def outer():
            async with manager.acquire_lock(session_id):
                order.append("outer-acquired")
                outer_acquired.set()
                await release_outer.wait()
                order.append("outer-done")

        async def inner():
            await outer_acquired.wait()
            order.append("inner-attempt")
            inner_attempted.set()
            async with manager.acquire_lock(session_id):
                inner_acquired.set()
                order.append("inner-acquired")
                order.append("inner-done")

        outer_task = asyncio.create_task(outer())
        inner_task = asyncio.create_task(inner())
        try:
            await asyncio.wait_for(outer_acquired.wait(), timeout=1)
            await asyncio.wait_for(inner_attempted.wait(), timeout=1)
            assert not inner_acquired.is_set()
        finally:
            release_outer.set()
            await asyncio.gather(outer_task, inner_task)

        # Inner should wait for outer to complete
        assert order.index("outer-acquired") < order.index("outer-done")
        assert order.index("outer-done") < order.index("inner-acquired")
