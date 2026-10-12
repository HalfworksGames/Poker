"""Queue worker management for processing pending events."""

import asyncio

from .persistence import (
    dequeue_next_event,
    get_active_projects,
    reset_running_items,
    update_queue_status,
)
from .locks import _get_lock_manager


# Tracks which projects currently have an active queue-worker loop.
_queue_workers: dict[str, asyncio.Task] = {}
_worker_spawn_lock: asyncio.Lock | None = None  # guards _queue_workers mutations; lazily initialized


async def _get_worker_spawn_lock() -> asyncio.Lock:
    """Lazy-initialise the worker spawn lock (avoids event-loop issues at import time)."""
    global _worker_spawn_lock
    if _worker_spawn_lock is None:
        _worker_spawn_lock = asyncio.Lock()
    return _worker_spawn_lock


async def drain_queue(project_id: str) -> None:
    """Drain pending events for a project in FIFO order.

    Runs the queue-worker loop for *project_id*: dequeues each pending event,
    runs the agent, and updates the queue status before moving to the next.
    """
    # Late import to avoid circular dependency with main.py
    from .main import run_agent

    lock = await _get_lock_manager().get_lock(project_id)
    print(f"[QUEUE] Starting drain loop for project '{project_id}'")
    try:
        async with lock:
            # Reset any 'running' items (from crash) to 'pending' before draining.
            await reset_running_items(project_id)

            while True:
                row = await dequeue_next_event(project_id)
                if row is None:
                    break
                queue_id, evt_project_id, ticket_id, ticket_role, prompt = row
                print(f"[QUEUE] Processing queue item {queue_id} for {ticket_id}")

                try:
                    await run_agent(
                        ticket_id,
                        prompt,
                        project_id,
                        ticket_role,
                    )
                    await update_queue_status(queue_id, "completed")
                    print(f"[QUEUE] Completed queue item {queue_id} for {ticket_id}")
                except Exception:
                    await update_queue_status(queue_id, "failed")
                    import traceback
                    traceback.print_exc()
                    print(f"[QUEUE] Failed queue item {queue_id} for {ticket_id} — continuing to next")

            print(f"[QUEUE] Drain loop finished for project '{project_id}' — queue empty")
    finally:
        async with await _get_worker_spawn_lock():
            _queue_workers.pop(project_id, None)


async def recover_pending_queue() -> None:
    """Find all pending queue items for all projects and kick off workers.

    Called at server startup to recover work that was in-flight before
    the server was shut down.
    """
    print("[QUEUE] Recovering pending queue items from previous run…")
    project_ids = await get_active_projects()
    if not project_ids:
        print("[QUEUE] No pending items to recover.")
        return

    for pid in project_ids:
        print(f"[QUEUE] Scheduling recovery drain for project '{pid}'")
        asyncio.create_task(drain_queue(pid))


async def start_queue_worker(project_id: str) -> None:
    """Start (or re-use) a queue worker for the given project.

    If a worker is already running for this project this call is a no-op
    — the existing loop will pick up new items on its next dequeue check.
    """
    async with await _get_worker_spawn_lock():
        if project_id in _queue_workers:
            print(f"[QUEUE] Worker already running for project '{project_id}'")
            return
        task = asyncio.create_task(drain_queue(project_id))
        _queue_workers[project_id] = task
        print(f"[QUEUE] Started queue worker task for project '{project_id}' (task={task.get_name()})")
