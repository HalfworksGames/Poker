"""Tests for graceful shutdown — PKR-55: Thread deadlock on shutdown.

These exercise the real ``main.lifespan`` instead of re-implementing its
shutdown block inline: queue workers registered through the real
``start_queue_worker`` must be cancelled, and the ACP session manager and
database must be closed even when an earlier shutdown step fails.
"""

import asyncio
import sqlite3
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI

from poker import main as main_mod
from poker import queue as queue_mod
from poker.queue import _queue_workers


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


@contextmanager
def _lifespan_patches():
    """Patch the lifespan's external dependencies; persistence stays real.

    ``init_db`` runs for real so startup and shutdown open and close a real
    database connection (isolated to a tmp path by the conftest).
    """
    with (
        patch.object(main_mod, "get_config", return_value={"projects": {}}),
        patch.object(main_mod, "init_acp", AsyncMock()),
        patch.object(main_mod, "recover_pending_queue", AsyncMock()),
    ):
        yield


class TestShutdownCancelsQueueWorkers:
    """Verify that shutdown cancels all queue worker tasks."""

    @pytest.mark.asyncio
    async def test_registered_workers_are_cancelled_on_shutdown(self):
        """Tasks started by start_queue_worker are cancelled at shutdown."""

        async def _blocking_drain(project_id, acp_session_manager=None):
            await asyncio.Event().wait()  # stands in for a long-running drain

        with (
            patch.object(queue_mod, "drain_queue", _blocking_drain),
            _lifespan_patches(),
        ):
            async with main_mod.lifespan(FastAPI()):
                await queue_mod.start_queue_worker("PRI")
                await queue_mod.start_queue_worker("SEC")
                workers = dict(_queue_workers)
                assert set(workers) == {"PRI", "SEC"}

        # Let the cancelled tasks process their cancellation, then verify
        # they were actually cancelled and the registry was emptied.
        await asyncio.gather(*workers.values(), return_exceptions=True)
        assert _queue_workers == {}
        assert all(task.cancelled() for task in workers.values())


class TestShutdownCancelsRecoveryWorkers:
    """PKR-64: recovery-spawned workers must be cancelled at shutdown.

    ``recover_pending_queue`` runs inside the lifespan before ``yield``.
    Its workers must be registered in ``_queue_workers`` — the shutdown
    cancel loop iterates exactly that registry — otherwise they keep
    draining while the ACP clients and the database are closed underneath
    them, and leftover items get marked ``failed`` instead of surviving to
    the next startup.
    """

    @pytest.mark.asyncio
    async def test_recovery_worker_cancelled_at_shutdown_with_di(self):
        """Real recovery inside lifespan: worker is cancelled, DI is threaded."""
        import poker.acp.session_manager as sm_mod
        import poker.persistence as persistence_mod

        await persistence_mod.init_db()
        await persistence_mod.enqueue_event("PRI", "PRI-64", "planner", "first prompt")
        await persistence_mod.enqueue_event("PRI", "PRI-65", "planner", "second prompt")

        # The lifespan must hand the live session manager to recovery so the
        # dependency is threaded explicitly (matching start_queue_worker DI).
        sentinel_sm = AsyncMock()
        sm_mod.acp_session_manager = sentinel_sm

        in_run_agent = asyncio.Event()
        received: dict = {}

        async def blocking_run_agent(*args, **kwargs):
            received.update(kwargs)
            in_run_agent.set()
            await asyncio.Event().wait()  # stand in for a long agent turn

        workers: dict = {}
        try:
            # Run the REAL recovery (not the AsyncMock the other shutdown
            # tests use); persistence stays real (isolated by conftest),
            # ACP and the agent run are mocked.
            with (
                patch.object(main_mod, "get_config", return_value={"projects": {}}),
                patch.object(main_mod, "init_acp", AsyncMock()),
                patch.object(main_mod, "run_agent", blocking_run_agent),
            ):
                async with main_mod.lifespan(FastAPI()):
                    await in_run_agent.wait()  # recovery worker holds the lock
                    workers = dict(_queue_workers)
        finally:
            for task in list(_queue_workers.values()):
                if isinstance(task, asyncio.Task) and not task.done():
                    task.cancel()
            _queue_workers.clear()
            strays = [
                t for t in asyncio.all_tasks()
                if t is not asyncio.current_task() and not t.done()
            ]
            for task in strays:
                task.cancel()
            await asyncio.gather(*strays, return_exceptions=True)

        # The recovery worker was registered, so the shutdown loop cancelled
        # it, and the cancellation guard prevented a respawn (registry empty).
        assert set(workers) == {"PRI"}
        assert all(task.cancelled() for task in workers.values())
        assert _queue_workers == {}
        # The session manager was threaded through recovery → worker → run_agent.
        assert received.get("acp_session_manager") is sentinel_sm

        # Leftover items survive for the next startup: PRI-64 stays
        # 'running' (reset by the next recovery), PRI-65 stays 'pending'.
        conn = sqlite3.connect(str(persistence_mod.DB_PATH))
        try:
            rows = dict(conn.execute(
                "SELECT ticket_id, status FROM queue WHERE project_id = 'PRI'"
            ).fetchall())
        finally:
            conn.close()
        assert rows == {"PRI-64": "running", "PRI-65": "pending"}


class TestShutdownExceptionIsolation:
    """Verify that each shutdown step is individually wrapped."""

    @pytest.mark.asyncio
    async def test_database_closes_when_acp_close_raises(self):
        """close_db runs even if the ACP session manager close raises."""
        import poker.acp.session_manager as sm_mod
        import poker.persistence as persistence_mod

        failing_sm = AsyncMock()
        failing_sm.close = AsyncMock(side_effect=RuntimeError("simulated close failure"))
        sm_mod.acp_session_manager = failing_sm

        with _lifespan_patches():
            async with main_mod.lifespan(FastAPI()):
                # Startup opened a real database connection (isolated to tmp).
                assert persistence_mod._db_conn is not None

        failing_sm.close.assert_awaited_once()
        # The failing ACP close must not prevent the database from closing.
        assert persistence_mod._db_conn is None

    @pytest.mark.asyncio
    async def test_shutdown_succeeds_when_close_db_raises(self):
        """A failing close_db must not break lifespan shutdown."""
        with (
            patch.object(
                main_mod, "close_db", AsyncMock(side_effect=RuntimeError("db close failed"))
            ),
            _lifespan_patches(),
        ):
            async with main_mod.lifespan(FastAPI()):
                pass  # shutdown must complete without raising