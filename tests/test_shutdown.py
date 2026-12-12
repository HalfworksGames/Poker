"""Tests for graceful shutdown — PKR-55: Thread deadlock on shutdown.

These exercise the real ``main.lifespan`` instead of re-implementing its
shutdown block inline: queue workers registered through the real
``start_queue_worker`` must be cancelled, and the ACP session manager and
database must be closed even when an earlier shutdown step fails.
"""

import asyncio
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