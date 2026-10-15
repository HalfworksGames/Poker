"""Queue worker management for processing pending events."""

import asyncio
import contextvars
from typing import TYPE_CHECKING

from .logging_config import get_logger
from .persistence import (
    dequeue_next_event,
    get_active_projects,
    reset_running_items,
    update_queue_status,
)
from .locks import _get_lock_manager

if TYPE_CHECKING:
    from .acp.client import ACPClient
    from .acp.session_manager import SessionManager

logger = get_logger("poker.queue")

# Context variable to carry ACP dependencies from start_queue_worker → drain_queue.
_acp_deps_ctx: contextvars.ContextVar[tuple["ACPClient", "SessionManager"]] = (
    contextvars.ContextVar("_acp_deps_ctx", default=None)
)


# Tracks which projects currently have an active queue-worker loop.
_queue_workers: dict[str, asyncio.Task] = {}
_worker_spawn_lock: asyncio.Lock | None = None  # guards _queue_workers mutations; lazily initialized


async def _get_worker_spawn_lock() -> asyncio.Lock:
    """Lazy-initialise the worker spawn lock (avoids event-loop issues at import time)."""
    global _worker_spawn_lock
    if _worker_spawn_lock is None:
        _worker_spawn_lock = asyncio.Lock()
    return _worker_spawn_lock


def _get_acp_deps() -> tuple["ACPClient", "SessionManager"] | None:
    """Resolve ACP dependencies from the context variable.

    Returns *None* when called outside a request context (e.g. recovery at
    startup).  Callers should fall back to module-level globals in that case.
    """
    return _acp_deps_ctx.get()


async def drain_queue(
    project_id: str,
    acp_client: "ACPClient | None" = None,
    acp_session_manager: "SessionManager | None" = None,
) -> None:
    """Drain pending events for a project in FIFO order.

    Runs the queue-worker loop for *project_id*: dequeues each pending event,
    runs the agent, and updates the queue status before moving to the next.

    *acp_client* and *acp_session_manager* are optional dependency-injection
    parameters.  When not provided, dependencies are resolved from the context
    variable (set by ``start_queue_worker``) or fall back to module-level
    globals.
    """
    # Late import to avoid circular dependency with main.py
    from .main import run_agent

    # Resolve ACP dependencies: explicit params → context → globals (fallback).
    if acp_client is None or acp_session_manager is None:
        resolved = _get_acp_deps()
        if resolved is not None:
            acp_client, acp_session_manager = resolved

    lock = await _get_lock_manager().get_lock(project_id)
    logger.info("Starting drain loop for project '%s'", project_id)
    try:
        async with lock:
            # Reset any 'running' items (from crash) to 'pending' before draining.
            await reset_running_items(project_id)

            while True:
                row = await dequeue_next_event(project_id)
                if row is None:
                    break
                queue_id, evt_project_id, ticket_id, ticket_role, prompt = row
                logger.info("Processing queue item %s for %s", queue_id, ticket_id)

                try:
                    await run_agent(
                        ticket_id,
                        prompt,
                        project_id,
                        ticket_role,
                        acp_client=acp_client,
                        acp_session_manager=acp_session_manager,
                    )
                    await update_queue_status(queue_id, "completed")
                    logger.info("Completed queue item %s for %s", queue_id, ticket_id)
                except Exception:
                    await update_queue_status(queue_id, "failed")
                    logger.exception("Failed queue item %s for %s — continuing to next", queue_id, ticket_id)

            logger.info("Drain loop finished for project '%s' — queue empty", project_id)
    finally:
        async with await _get_worker_spawn_lock():
            _queue_workers.pop(project_id, None)


async def recover_pending_queue() -> None:
    """Find all pending queue items for all projects and kick off workers.

    Called at server startup to recover work that was in-flight before
    the server was shut down.
    """
    logger.info("Recovering pending queue items from previous run…")
    project_ids = await get_active_projects()
    if not project_ids:
        logger.info("No pending items to recover.")
        return

    for pid in project_ids:
        logger.info("Scheduling recovery drain for project '%s'", pid)
        asyncio.create_task(drain_queue(pid))


async def start_queue_worker(
    project_id: str,
    acp_client: "ACPClient | None" = None,
    acp_session_manager: "SessionManager | None" = None,
) -> None:
    """Start (or re-use) a queue worker for the given project.

    If a worker is already running for this project this call is a no-op
    — the existing loop will pick up new items on its next dequeue check.

    Accepts optional *acp_client* and *acp_session_manager* for dependency
    injection.  The dependencies are stored in a context variable so that
    ``drain_queue`` (running in a background task) can resolve them.
    """
    # Store ACP deps in context so drain_queue can resolve them.
    if acp_client is not None and acp_session_manager is not None:
        token = _acp_deps_ctx.set((acp_client, acp_session_manager))
    else:
        token = None

    async with await _get_worker_spawn_lock():
        if project_id in _queue_workers:
            logger.info("Worker already running for project '%s'", project_id)
            return
        task = asyncio.create_task(drain_queue(project_id))
        _queue_workers[project_id] = task
        logger.info("Started queue worker task for project '%s' (task=%s)", project_id, task.get_name())
        # Restore previous context value (best-effort).
        if token is not None:
            _acp_deps_ctx.reset(token)
