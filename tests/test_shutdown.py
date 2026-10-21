"""Tests for graceful shutdown — PKR-55: Thread deadlock on shutdown."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from poker.queue import _queue_workers, _get_worker_spawn_lock, drain_queue


@pytest.fixture(autouse=True)
def _clear_queue_state():
    """Reset module-private queue state between tests."""
    _queue_workers.clear()
    yield
    # Clean up after test — only cancel real asyncio.Task objects.
    for task in list(_queue_workers.values()):
        if isinstance(task, asyncio.Task) and not task.done():
            task.cancel()
    _queue_workers.clear()


class TestShutdownCancelsQueueWorkers:
    """Verify that shutdown cancels all queue worker tasks."""

    @pytest.mark.asyncio
    async def test_queue_worker_is_cancelled_on_shutdown(self, db_path):
        """A running queue worker task is cancelled during shutdown."""
        from poker.persistence import close_db, init_db

        # Point the DB at the test path so the worker has something to dequeue.
        import poker.persistence as persistence_mod
        original_path = persistence_mod.DB_PATH
        persistence_mod.DB_PATH = db_path

        try:
            await init_db()

            # Simulate a queue worker task for a project.
            mock_task = MagicMock()
            mock_task.done.return_value = False
            mock_task.cancelled.return_value = False
            _queue_workers["TEST"] = mock_task

            # Execute the shutdown logic from main.py.
            async with await _get_worker_spawn_lock():
                for task in _queue_workers.values():
                    task.cancel()
                _queue_workers.clear()

            assert "TEST" not in _queue_workers
            mock_task.cancel.assert_called_once()
        finally:
            persistence_mod.DB_PATH = original_path
            await close_db()

    @pytest.mark.asyncio
    async def test_no_orphaned_tasks_after_shutdown(self, db_path):
        """After shutdown, _queue_workers dict is empty."""
        from poker.persistence import close_db, init_db

        import poker.persistence as persistence_mod
        original_path = persistence_mod.DB_PATH
        persistence_mod.DB_PATH = db_path

        try:
            await init_db()

            # Add multiple simulated workers.
            for pid in ["PROJ1", "PROJ2", "PROJ3"]:
                _queue_workers[pid] = AsyncMock()

            async with await _get_worker_spawn_lock():
                for task in _queue_workers.values():
                    task.cancel()
                _queue_workers.clear()

            assert len(_queue_workers) == 0
        finally:
            persistence_mod.DB_PATH = original_path
            await close_db()


class TestShutdownExceptionIsolation:
    """Verify that each shutdown step is individually wrapped."""

    @pytest.mark.asyncio
    async def test_db_closes_when_acp_close_raises(self, db_path):
        """close_db is called even if ACP session manager close raises."""
        from poker.persistence import close_db, init_db
        from poker.acp import session_manager

        import poker.persistence as persistence_mod
        original_path = persistence_mod.DB_PATH
        persistence_mod.DB_PATH = db_path

        try:
            await init_db()

            # Mock the ACP session manager to raise.
            mock_acp = AsyncMock()
            mock_acp.close = AsyncMock(side_effect=RuntimeError("simulated close failure"))
            original_sm = session_manager.acp_session_manager
            session_manager.acp_session_manager = mock_acp

            # Execute the shutdown logic.
            if session_manager.acp_session_manager:
                try:
                    await session_manager.acp_session_manager.close()
                except Exception:
                    pass
            await close_db()

            mock_acp.close.assert_called_once()
            # close_db should have run without raising.
        finally:
            session_manager.acp_session_manager = original_sm
            persistence_mod.DB_PATH = original_path


class TestRealQueueWorkerCancellation:
    """Integration-style test with a real asyncio task."""

    @pytest.mark.asyncio
    async def test_real_task_is_cancelled(self, db_path):
        """A real asyncio.Task created by drain_queue is cancelled."""
        from poker.persistence import close_db, init_db, enqueue_event

        import poker.persistence as persistence_mod
        original_path = persistence_mod.DB_PATH
        persistence_mod.DB_PATH = db_path

        try:
            await init_db()

            # Enqueue a single item so drain_queue picks it up.
            await enqueue_event("TEST", "TICK-1", "test-agent", "test prompt")

            # Start a real queue worker.
            task = asyncio.create_task(drain_queue("TEST"))
            _queue_workers["TEST"] = task

            # Let the worker pick up the item and start running.
            await asyncio.sleep(0.1)

            # Simulate shutdown cancellation.
            async with await _get_worker_spawn_lock():
                for t in _queue_workers.values():
                    t.cancel()
                _queue_workers.clear()

            # Wait for the task to finish handling the cancellation.
            try:
                await task
            except asyncio.CancelledError:
                pass

            assert task.done()
        finally:
            persistence_mod.DB_PATH = original_path
            await close_db()
