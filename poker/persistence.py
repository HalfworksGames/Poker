import aiosqlite
from pathlib import Path
from datetime import datetime, timezone
from typing import Literal

from .logging_config import get_logger

logger = get_logger("persistence")

# ---------------------------------------------------------------------------
# SQLite Persistence Layer (~/.cache/poker/poker.db)
# ---------------------------------------------------------------------------

DB_PATH = Path.home() / ".cache" / "poker" / "poker.db"

_SCHEMA = """\
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS sessions (
    id             INTEGER PRIMARY KEY,
    project_id     TEXT,
    ticket_id      TEXT,
    agent_login    TEXT,
    acp_session_id TEXT,
    created_at     TIMESTAMP,
    last_active_at TIMESTAMP,
    UNIQUE(project_id, ticket_id, agent_login)
);

CREATE TABLE IF NOT EXISTS queue (
    id           INTEGER PRIMARY KEY,
    project_id   TEXT,
    ticket_id    TEXT,
    agent_login  TEXT,
    prompt       TEXT,
    status       TEXT CHECK(status IN ('pending', 'running', 'completed', 'failed')),
    enqueued_at  TIMESTAMP,
    event        TEXT,
    comment_id   TEXT
);
"""

# The delivery-dedupe index is NOT part of _SCHEMA: ``CREATE TABLE IF NOT
# EXISTS`` leaves pre-existing (legacy) queue tables untouched, so the index
# — which references the dedupe columns — can only be created after
# _migrate_queue_dedupe() has added those columns to old databases.
_DEDUPE_INDEX_SQL = """\
CREATE UNIQUE INDEX IF NOT EXISTS uq_queue_delivery
    ON queue (project_id, ticket_id, agent_login, event, comment_id);
"""


async def _migrate_queue_dedupe(conn: aiosqlite.Connection) -> None:
    """Add the webhook-dedupe columns/index to pre-existing queue tables.

    Databases created before the dedupe columns existed need an explicit
    ``ALTER TABLE`` (``CREATE TABLE IF NOT EXISTS`` never alters a table).
    The added columns are nullable and legacy rows keep NULL, which the
    unique index simply ignores — SQLite treats NULLs as distinct, so
    non-dedupable events remain insertable.  Idempotent: safe to run on
    every connection warm-up.
    """
    cur = await conn.execute("PRAGMA table_info(queue)")
    columns = {row[1] for row in await cur.fetchall()}
    for column in ("event", "comment_id"):
        if column not in columns:
            await conn.execute(f"ALTER TABLE queue ADD COLUMN {column} TEXT")
    await conn.execute(_DEDUPE_INDEX_SQL)


# Module-level connection — created once, reused for the lifespan.
_db_conn: aiosqlite.Connection | None = None
_db_path: Path | None = None


async def _ensure_db() -> aiosqlite.Connection:
    """Return the shared connection, creating and warming it up on first call.

    The connection is warmed up internally so aiosqlite's internal thread is
    started exactly once.  If *DB_PATH* changes (e.g. in tests), the old
    connection is discarded and a fresh one is created for the new path.
    """
    global _db_conn, _db_path
    if _db_conn is None or _db_path != DB_PATH:
        # Discard old connection if path changed
        if _db_conn is not None:
            try:
                await _db_conn.close()
            except Exception:
                pass
        _db_path = DB_PATH
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _db_conn = aiosqlite.connect(str(DB_PATH))
        await _db_conn  # warm up: start thread, connect to DB
        await _db_conn.executescript(_SCHEMA)
        await _migrate_queue_dedupe(_db_conn)
        await _db_conn.commit()
    return _db_conn


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def init_db() -> None:
    """Ensure the database file and tables exist. Safe to call multiple times.

    Creates a module-level connection that is reused for all subsequent
    database operations.
    """
    await _ensure_db()


async def close_db() -> None:
    """Close the shared connection.  Safe to call multiple times."""
    global _db_conn
    if _db_conn is not None:
        try:
            await _db_conn.close()
        except Exception:
            pass
        _db_conn = None


async def get_or_create_session(project_id: str, ticket_id: str, agent_login: str, acp_session_id: str) -> str:
    """Persist (or update) a session's last-active timestamp and return its ID.

    Uses INSERT OR IGNORE + UPDATE to preserve created_at and acp_session_id
    on subsequent calls.
    Returns the acp_session_id.
    """
    ts = _now_iso()
    row = None
    conn = await _ensure_db()
    try:
        await conn.execute(
            "INSERT OR IGNORE INTO sessions (project_id, ticket_id, agent_login, acp_session_id, created_at, last_active_at) VALUES (?, ?, ?, ?, ?, ?)",
            (project_id, ticket_id, agent_login, acp_session_id, ts, ts),
        )

        await conn.execute(
            "UPDATE sessions SET last_active_at = ? WHERE project_id = ? AND ticket_id = ? AND agent_login = ?",
            (ts, project_id, ticket_id, agent_login),
        )
        await conn.commit()
        cur = await conn.execute(
            "SELECT acp_session_id FROM sessions WHERE project_id = ? AND ticket_id = ? AND agent_login = ?",
            (project_id, ticket_id, agent_login),
        )
        row = await cur.fetchone()
    except Exception:
        logger.exception("Failed to persist session for %s (%s/%s)", ticket_id, project_id, agent_login)
        row = None
    return row[0] if row else acp_session_id


async def get_existing_session(project_id: str, ticket_id: str, agent_login: str) -> str | None:
    """Return the persisted *acp_session_id* for the tuple, or *None*."""
    conn = await _ensure_db()
    try:
        cur = await conn.execute(
            "SELECT acp_session_id FROM sessions WHERE project_id = ? AND ticket_id = ? AND agent_login = ?",
            (project_id, ticket_id, agent_login),
        )
        row = await cur.fetchone()
        return row[0] if row else None
    except Exception:
        logger.exception("Failed to look up existing session for %s (%s/%s)", ticket_id, project_id, agent_login)
        return None


async def update_session_active(project_id: str, ticket_id: str, agent_login: str, acp_session_id: str) -> None:
    """Update the last_active_at timestamp for a session."""
    ts = _now_iso()
    conn = await _ensure_db()
    try:
        await conn.execute(
            "UPDATE sessions SET last_active_at = ? WHERE project_id = ? AND ticket_id = ? AND agent_login = ?",
            (ts, project_id, ticket_id, agent_login),
        )
        await conn.commit()
    except Exception:
        logger.exception("Failed to update session active for %s (%s/%s)", ticket_id, project_id, agent_login)


async def enqueue_event(
    project_id: str,
    ticket_id: str,
    agent_login: str,
    prompt: str,
    status: str = "pending",
    comment_id: str | None = None,
    event: str | None = None,
) -> int:
    """Insert an event into the queue.

    Returns the queue item id, **0** if an identical delivery is already
    queued, or **-1** on a database error.

    Idempotency (PKR-66): *event* and *comment_id* identify the webhook
    delivery.  ``INSERT OR IGNORE`` against the unique
    ``(project_id, ticket_id, agent_login, event, comment_id)`` index makes
    a replayed delivery a no-op returning 0 — the event is already in the
    queue and will be processed.  The event type is part of the key so a
    comment EDIT (commentUpdated reusing the comment's id) still dispatches
    after its commentAdded.  Events without a *comment_id* are never
    deduped: NULLs are distinct in the unique index, so payloads without a
    stable comment id stay insertable (documented no-dedupe fallback).

    Note: ``INSERT OR IGNORE`` also silences the status CHECK constraint —
    callers must only pass valid statuses (all in-tree callers do).
    """
    ts = _now_iso()
    conn = await _ensure_db()
    try:
        cursor = await conn.execute(
            "INSERT OR IGNORE INTO queue (project_id, ticket_id, agent_login, prompt, status, enqueued_at, event, comment_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (project_id, ticket_id, agent_login, prompt, status, ts, event, comment_id),
        )
        await conn.commit()
        if cursor.rowcount == 0:
            # Duplicate delivery of an event already in the queue.
            return 0
        return cursor.lastrowid
    except Exception:
        logger.exception("Failed to enqueue event for %s (%s)", ticket_id, project_id)
        return -1


async def dequeue_next_event(project_id: str) -> tuple | None:
    """Return the oldest pending event for a project and mark it running.

    The SELECT and the guarded UPDATE are separate statements, but the
    UPDATE only claims rows still in 'pending' (``status='pending'`` guard +
    rowcount check), so a row whose status changes between the two — e.g. by
    a second process on the same DB — is skipped rather than double-dequeued.
    Callers are additionally expected to serialize per project (the drain
    loop runs under the project lock).

    Returns (id, project_id, ticket_id, agent_login, prompt) or None if the
    queue is empty.
    """
    row = None
    conn = await _ensure_db()
    try:
        cur = await conn.execute(
            "SELECT id, project_id, ticket_id, agent_login, prompt FROM queue WHERE project_id = ? AND status = 'pending' ORDER BY id ASC LIMIT 1",
            (project_id,),
        )
        row = await cur.fetchone()
        if row:
            cur = await conn.execute(
                "UPDATE queue SET status = 'running' WHERE id = ? AND status = 'pending'",
                (row[0],),
            )
            await conn.commit()
            if cur.rowcount != 1:
                logger.warning(
                    "Lost claim on queue item %s for project %s — status changed between SELECT and UPDATE; skipping",
                    row[0], project_id,
                )
                row = None
    except Exception:
        # A failure after the SELECT must not yield an unclaimed row.
        row = None
        logger.exception("Failed to dequeue event for project %s", project_id)
    if row:
        return (row[0], row[1], row[2], row[3], row[4])
    return None


async def update_queue_status(queue_id: int, status: Literal["pending", "running", "completed", "failed"]) -> None:
    """Update the status of a queue item."""
    conn = await _ensure_db()
    try:
        await conn.execute("UPDATE queue SET status = ? WHERE id = ?", (status, queue_id))
        await conn.commit()
    except Exception:
        logger.exception("Failed to update queue status for item %s to '%s'", queue_id, status)


async def get_pending_count(project_id: str) -> int:
    """Return the count of pending events for a project (useful for logging)."""
    conn = await _ensure_db()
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
    conn = await _ensure_db()
    try:
        await conn.execute(
            "UPDATE queue SET status = 'pending' WHERE status = 'running' AND project_id = ?",
            (project_id,),
        )
        await conn.commit()
    except Exception:
        logger.exception("Failed to reset running items for project %s", project_id)


async def get_active_projects() -> list[str]:
    """Return a list of distinct project IDs that have pending or running queue items."""
    conn = await _ensure_db()
    try:
        cur = await conn.execute(
            "SELECT DISTINCT project_id FROM queue WHERE status IN ('pending', 'running')"
        )
        rows = await cur.fetchall()
        return [r[0] for r in rows]
    except Exception:
        logger.exception("Failed to get active projects")
        return []
