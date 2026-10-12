import aiosqlite
from contextlib import asynccontextmanager
from pathlib import Path
from datetime import datetime, timezone
from typing import Literal

# ---------------------------------------------------------------------------
# SQLite Persistence Layer (~/.cache/poker/poker.db)
# ---------------------------------------------------------------------------

DB_PATH = Path.home() / ".cache" / "poker" / "poker.db"

_SCHEMA = """\
CREATE TABLE IF NOT EXISTS sessions (
    id             INTEGER PRIMARY KEY,
    project_id     TEXT,
    ticket_id      TEXT,
    ticket_role    TEXT,
    acp_session_id TEXT,
    created_at     TIMESTAMP,
    last_active_at TIMESTAMP,
    UNIQUE(project_id, ticket_id, ticket_role)
);

CREATE TABLE IF NOT EXISTS queue (
    id           INTEGER PRIMARY KEY,
    project_id   TEXT,
    ticket_id    TEXT,
    ticket_role  TEXT,
    prompt       TEXT,
    status       TEXT CHECK(status IN ('pending', 'running', 'completed', 'failed')),
    enqueued_at  TIMESTAMP
);
"""


@asynccontextmanager
async def _ensure_db():
    """Create the database file and tables if they don't exist, then yield a connection.

    The connection is warmed up internally so aiosqlite's internal thread is
    started exactly once.  Callers use ``async with _ensure_db() as conn:``.
    """
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = aiosqlite.connect(str(DB_PATH))
    await conn  # warm up: start thread, connect to DB
    for stmt in _SCHEMA.strip().split(";"):
        stmt = stmt.strip()
        if stmt:
            await conn.execute(stmt)
    await conn.commit()
    try:
        yield conn
    finally:
        await conn.close()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def init_db() -> None:
    """Ensure the database file and tables exist. Safe to call multiple times."""
    async with _ensure_db() as conn:
        pass


async def get_or_create_session(project_id: str, ticket_id: str, state: str, acp_session_id: str) -> str:
    """Persist (or update) a session's last-active timestamp and return its ID.

    Uses INSERT OR IGNORE + UPDATE to preserve created_at and acp_session_id
    on subsequent calls.
    Returns the acp_session_id.
    """
    ts = _now_iso()
    row = None
    async with _ensure_db() as conn:
        try:
            await conn.execute(
                "INSERT OR IGNORE INTO sessions (project_id, ticket_id, ticket_role, acp_session_id, created_at, last_active_at) VALUES (?, ?, ?, ?, ?, ?)",
                (project_id, ticket_id, role, acp_session_id, ts, ts),
            )

            await conn.execute(
                "UPDATE sessions SET last_active_at = ? WHERE project_id = ? AND ticket_id = ? AND ticket_role = ?",
                (ts, project_id, ticket_id, role),
            )
            await conn.commit()
            cur = await conn.execute(
                "SELECT acp_session_id FROM sessions WHERE project_id = ? AND ticket_id = ? AND ticket_role = ?",
                (project_id, ticket_id, state),
            )
            row = await cur.fetchone()
        except Exception:
            import traceback
            print(f"[ERROR] Failed to persist session for {ticket_id} ({project_id}/{state}:")
            traceback.print_exc()
            row = None
    return row[0] if row else acp_session_id


async def get_existing_session(project_id: str, ticket_id: str, state: str) -> str | None:
    """Return the persisted *acp_session_id* for the tuple, or *None*."""
    async with _ensure_db() as conn:
        try:
            cur = await conn.execute(
                "SELECT acp_session_id FROM sessions WHERE project_id = ? AND ticket_id = ? AND ticket_role = ?",
                (project_id, ticket_id, state),
            )
            row = await cur.fetchone()
            return row[0] if row else None
        except Exception:
            import traceback
            print(f"[ERROR] Failed to look up existing session for {ticket_id} ({project_id}/{state}:")
            traceback.print_exc()
            return None


async def update_session_active(project_id: str, ticket_id: str, state: str, acp_session_id: str) -> None:
    """Update the last_active_at timestamp for a session."""
    ts = _now_iso()
    async with _ensure_db() as conn:
        try:
            await conn.execute(
                "UPDATE sessions SET last_active_at = ? WHERE project_id = ? AND ticket_id = ? AND ticket_role = ?",
                (ts, project_id, ticket_id, state),
            )
            await conn.commit()
        except Exception:
            import traceback
            print(f"[ERROR] Failed to update session active for {ticket_id} ({project_id}/{state}:")
            traceback.print_exc()


async def enqueue_event(project_id: str, ticket_id: str, ticket_role: str, prompt: str, status: str = "pending") -> int:
    """Insert an event into the queue. Returns the queue item id."""
    ts = _now_iso()
    async with _ensure_db() as conn:
        try:
            cursor = await conn.execute(
                "INSERT INTO queue (project_id, ticket_id, ticket_role, prompt, status, enqueued_at) VALUES (?, ?, ?, ?, ?, ?)",
                (project_id, ticket_id, ticket_role, prompt, status, ts),
            )
            await conn.commit()
            return cursor.lastrowid
        except Exception:
            import traceback
            print(f"[ERROR] Failed to enqueue event for {ticket_id} ({project_id}):")
            traceback.print_exc()
            return -1


async def dequeue_next_event(project_id: str) -> tuple | None:
    """Atomically return the oldest pending event for a project and mark it running.

    Returns (id, project_id, ticket_id, ticket_role, prompt) or None if queue is empty.
    """
    row = None
    async with _ensure_db() as conn:
        try:
            cur = await conn.execute(
                "SELECT id, project_id, ticket_id, ticket_role, prompt FROM queue WHERE project_id = ? AND status = 'pending' ORDER BY id ASC LIMIT 1",
                (project_id,),
            )
            row = await cur.fetchone()
            if row:
                await conn.execute(
                    "UPDATE queue SET status = 'running' WHERE id = ?",
                    (row[0],),
                )
                await conn.commit()
        except Exception:
            import traceback
            print(f"[ERROR] Failed to dequeue event for project {project_id}:")
            traceback.print_exc()
    if row:
        return (row[0], row[1], row[2], row[3], row[4])
    return None


async def update_queue_status(queue_id: int, status: Literal["pending", "running", "completed", "failed"]) -> None:
    """Update the status of a queue item."""
    async with _ensure_db() as conn:
        try:
            await conn.execute("UPDATE queue SET status = ? WHERE id = ?", (status, queue_id))
            await conn.commit()
        except Exception:
            import traceback
            print(f"[ERROR] Failed to update queue status for item {queue_id} to '{status}':")
            traceback.print_exc()


async def get_pending_count(project_id: str) -> int:
    """Return the count of pending events for a project (useful for logging)."""
    async with _ensure_db() as conn:
        try:
            cur = await conn.execute(
                "SELECT COUNT(*) FROM queue WHERE project_id = ? AND status = 'pending'",
                (project_id,),
            )
            row = await cur.fetchone()
            return row[0] if row else 0
        except Exception:
            return 0


async def reset_running_items(project_id: str) -> None:
    """Reset any 'running' queue items for *project_id* back to 'pending'."""
    async with _ensure_db() as conn:
        try:
            await conn.execute(
                "UPDATE queue SET status = 'pending' WHERE status = 'running' AND project_id = ?",
                (project_id,),
            )
            await conn.commit()
        except Exception:
            import traceback
            print(f"[ERROR] Failed to reset running items for project {project_id}:")
            traceback.print_exc()


async def get_active_projects() -> list[str]:
    """Return a list of distinct project IDs that have pending or running queue items."""
    async with _ensure_db() as conn:
        try:
            cur = await conn.execute(
                "SELECT DISTINCT project_id FROM queue WHERE status IN ('pending', 'running')"
            )
            rows = await cur.fetchall()
            return [r[0] for r in rows]
        except Exception:
            import traceback
            print("[ERROR] Failed to get active projects:")
            traceback.print_exc()
            return []
