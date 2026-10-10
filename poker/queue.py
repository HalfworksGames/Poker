"""Queue worker management for processing pending events."""

import asyncio

from .persistence import (
    _db_lock,
    _ensure_db,
    update_queue_status,
)
from .locks import _get_lock_manager


# Tracks which projects currently have an active queue-worker loop.
_queue_workers: dict[str, asyncio.Task] = {}
_worker_spawn_lock = asyncio.Lock()  # guards _queue_workers mutations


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
            with _db_lock:
                conn = _ensure_db()
                try:
                    conn.execute(
                        "UPDATE queue SET status = 'pending' WHERE status = 'running' AND project_id = ?",
                        (project_id,),
                    )
                    conn.commit()
                finally:
                    conn.close()

            while True:
                row = None
                with _db_lock:
                    conn = _ensure_db()
                    try:
                        row = conn.execute(
                            "SELECT id, project_id, ticket_id, ticket_state, prompt FROM queue WHERE project_id = ? AND status = 'pending' ORDER BY id ASC LIMIT 1",
                            (project_id,),
                        ).fetchone()
                        if row:
                            conn.execute(
                                "UPDATE queue SET status = 'running' WHERE id = ?",
                                (row[0],),
                            )
                            conn.commit()
                    finally:
                        conn.close()
                if row is None:
                    break
                queue_id, evt_project_id, ticket_id, ticket_state, prompt = row
                print(f"[QUEUE] Processing queue item {queue_id} for {ticket_id}")

                try:
                    await run_agent(
                        ticket_id,
                        prompt,
                        project_id,
                        ticket_state,
                    )
                    update_queue_status(queue_id, "completed")
                    print(f"[QUEUE] Completed queue item {queue_id} for {ticket_id}")
                except Exception:
                    update_queue_status(queue_id, "failed")
                    import traceback
                    traceback.print_exc()
                    print(f"[QUEUE] Failed queue item {queue_id} for {ticket_id} — continuing to next")

            print(f"[QUEUE] Drain loop finished for project '{project_id}' — queue empty")
    finally:
        async with _worker_spawn_lock:
            _queue_workers.pop(project_id, None)


async def recover_pending_queue() -> None:
    """Find all pending queue items for all projects and kick off workers.

    Called at server startup to recover work that was in-flight before
    the server was shut down.
    """
    print("[QUEUE] Recovering pending queue items from previous run…")
    with _db_lock:
        conn = _ensure_db()
        rows = conn.execute(
            "SELECT DISTINCT project_id FROM queue WHERE status IN ('pending', 'running')"
        ).fetchall()
    project_ids = [r[0] for r in rows]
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
    async with _worker_spawn_lock:
        if project_id in _queue_workers:
            print(f"[QUEUE] Worker already running for project '{project_id}'")
            return
        task = asyncio.create_task(drain_queue(project_id))
        _queue_workers[project_id] = task
        print(f"[QUEUE] Started queue worker task for project '{project_id}' (task={task.get_name()})")
