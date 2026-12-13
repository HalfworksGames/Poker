"""Queue worker management for processing pending events."""

import asyncio
from typing import TYPE_CHECKING

from .logging_config import get_logger
from .persistence import (
    dequeue_next_event,
    get_active_projects,
    get_pending_count,
    reset_running_items,
    update_queue_status,
)
from .locks import _get_lock_manager

if TYPE_CHECKING:
    from .acp.session_manager import SessionManager

logger = get_logger("poker.queue")

# Tracks which projects currently have an active queue-worker loop.
_queue_workers: dict[str, asyncio.Task] = {}
_worker_spawn_lock: asyncio.Lock | None = None  # guards _queue_workers mutations; lazily initialized


async def _get_worker_spawn_lock() -> asyncio.Lock:
    """Lazy-initialise the worker spawn lock (avoids event-loop issues at import time)."""
    global _worker_spawn_lock
    if _worker_spawn_lock is None:
        _worker_spawn_lock = asyncio.Lock()
    return _worker_spawn_lock


async def drain_queue(
    project_id: str,
    acp_session_manager: "SessionManager | None" = None,
) -> None:
    """Drain pending events for a project in FIFO order.

    Runs the queue-worker loop for *project_id*: dequeues each pending event,
    runs the agent, and updates the queue status before moving to the next.

    *acp_session_manager* is an optional dependency-injection parameter.
    When not provided, ``run_agent`` falls back to the application state /
    module-level globals.
    """
    # Late import to avoid circular dependency with main.py
    from .main import run_agent

    lock = await _get_lock_manager().get_lock(project_id)
    logger.info("Starting drain loop for project '%s'", project_id)
    cancelled = False
    try:
        async with lock:
            # Reset any 'running' items (from crash) to 'pending' before draining.
            await reset_running_items(project_id)

            while True:
                row = await dequeue_next_event(project_id)
                if row is None:
                    break
                queue_id, evt_project_id, ticket_id, agent_login, prompt = row
                logger.info("Processing queue item %s for %s", queue_id, ticket_id)

                try:
                    await run_agent(
                        ticket_id,
                        prompt,
                        project_id,
                        agent_login,
                        acp_session_manager=acp_session_manager,
                    )
                    await update_queue_status(queue_id, "completed")
                    logger.info("Completed queue item %s for %s", queue_id, ticket_id)
                except Exception:
                    await update_queue_status(queue_id, "failed")
                    logger.exception("Failed queue item %s for %s — continuing to next", queue_id, ticket_id)

            logger.info("Drain loop finished for project '%s' — queue empty", project_id)
    except asyncio.CancelledError:
        # Shutdown cancels this task (main.py lifespan): do NOT respawn —
        # shutdown owns the registry and is about to close the database and
        # ACP clients.  Leftover pending items are recovered at next startup.
        cancelled = True
        raise
    finally:
        # Pop BEFORE re-checking the pending count: an enqueue racing this
        # teardown either commits before the pop (the count below sees it and
        # this worker respawns) or after (its start_queue_worker call then
        # sees the empty registry and spawns its own worker) — the event is
        # never stranded.  The check itself runs outside the spawn lock
        # because start_queue_worker re-acquires it.
        async with await _get_worker_spawn_lock():
            _queue_workers.pop(project_id, None)
        if not cancelled and await get_pending_count(project_id) > 0:
            logger.info(
                "Pending events remain for project '%s' after worker exit — respawning worker",
                project_id,
            )
            await start_queue_worker(project_id, acp_session_manager=acp_session_manager)


async def recover_pending_queue(
    acp_session_manager: "SessionManager | None" = None,
) -> None:
    """Find all pending queue items for all projects and kick off workers.

    Called at server startup to recover work that was in-flight before
    the server was shut down.  Workers are started through
    ``start_queue_worker`` — NOT bare ``asyncio.create_task`` — so they are
    registered in ``_queue_workers``: the lifespan shutdown loop cancels
    exactly those tasks, and a webhook kick during startup is deduped
    against them instead of double-spawning a worker for the same project.

    *acp_session_manager* is threaded through to each drain for dependency
    injection, matching ``start_queue_worker``.
    """
    logger.info("Recovering pending queue items from previous run…")
    project_ids = await get_active_projects()
    if not project_ids:
        logger.info("No pending items to recover.")
        return

    for pid in project_ids:
        logger.info("Scheduling recovery drain for project '%s'", pid)
        await start_queue_worker(pid, acp_session_manager=acp_session_manager)


async def start_queue_worker(
    project_id: str,
    acp_session_manager: "SessionManager | None" = None,
) -> None:
    """Start (or re-use) a queue worker for the given project.

    If a worker is already running for this project this call is a no-op
    — the existing loop will pick up new items on its next dequeue check.

    Accepts an optional *acp_session_manager* for dependency injection.
    The dependency is passed explicitly to ``drain_queue`` (running in a
    background task).
    """
    async with await _get_worker_spawn_lock():
        if project_id in _queue_workers:
            logger.info("Worker already running for project '%s'", project_id)
            return
        task = asyncio.create_task(
            drain_queue(project_id, acp_session_manager=acp_session_manager)
        )
        _queue_workers[project_id] = task
        logger.info("Started queue worker task for project '%s' (task=%s)", project_id, task.get_name())
