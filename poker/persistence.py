import sqlite3
import threading
from pathlib import Path
from datetime import datetime, timezone
from typing import Literal


# ---------------------------------------------------------------------------
# SQLite Persistence Layer (~/.cache/poker/poker.db)
# ---------------------------------------------------------------------------

DB_PATH = Path.home() / ".cache" / "poker" / "poker.db"
_db_lock = threading.Lock()


def _ensure_db() -> sqlite3.Connection:
    """Create the database file and tables if they don't exist, then return a connection."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            id             INTEGER PRIMARY KEY,
            project_id     TEXT,
            ticket_id      TEXT,
            ticket_state   TEXT,
            acp_session_id TEXT,
            created_at     TIMESTAMP,
            last_active_at TIMESTAMP,
            UNIQUE(project_id, ticket_id, ticket_state)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS queue (
            id           INTEGER PRIMARY KEY,
            project_id   TEXT,
            ticket_id    TEXT,
            ticket_state TEXT,
            prompt       TEXT,
            status       TEXT CHECK(status IN ('pending', 'running', 'completed', 'failed')),
            enqueued_at  TIMESTAMP
        )
        """
    )
    conn.commit()
    return conn


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_db() -> None:
    """Ensure the database file and tables exist. Safe to call multiple times."""
    with _db_lock:
        conn = _ensure_db()
        conn.close()


def get_or_create_session(project_id: str, ticket_id: str, state: str, acp_session_id: str) -> str:
    """Persist (or update) a session's last-active timestamp and return its ID.

    Uses INSERT OR REPLACE to safely handle concurrent callers.
    Returns the acp_session_id.
    """
    ts = _now_iso()
    row = None
    with _db_lock:
        conn = _ensure_db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO sessions (project_id, ticket_id, ticket_state, acp_session_id, created_at, last_active_at) VALUES (?, ?, ?, ?, ?, ?)",
                (project_id, ticket_id, state, acp_session_id, ts, ts),
            )
            conn.commit()
            row = conn.execute(
                "SELECT acp_session_id FROM sessions WHERE project_id = ? AND ticket_id = ? AND ticket_state = ?",
                (project_id, ticket_id, state),
            ).fetchone()
        except Exception:
            import traceback
            print(f"[ERROR] Failed to persist session for {ticket_id} ({project_id}/{state}):")
            traceback.print_exc()
        finally:
            conn.close()
    return row[0] if row else acp_session_id


def get_existing_session(project_id: str, ticket_id: str, state: str) -> str | None:
    """Return the persisted *acp_session_id* for the tuple, or *None*."""
    with _db_lock:
        conn = _ensure_db()
        try:
            row = conn.execute(
                "SELECT acp_session_id FROM sessions WHERE project_id = ? AND ticket_id = ? AND ticket_state = ?",
                (project_id, ticket_id, state),
            ).fetchone()
            return row[0] if row else None
        except Exception:
            import traceback
            print(f"[ERROR] Failed to look up existing session for {ticket_id} ({project_id}/{state}):")
            traceback.print_exc()
            return None
        finally:
            conn.close()


def update_session_active(project_id: str, ticket_id: str, state: str, acp_session_id: str) -> None:
    """Update the last_active_at timestamp for a session."""
    ts = _now_iso()
    with _db_lock:
        conn = _ensure_db()
        try:
            conn.execute(
                "UPDATE sessions SET last_active_at = ? WHERE project_id = ? AND ticket_id = ? AND ticket_state = ?",
                (ts, project_id, ticket_id, state),
            )
            conn.commit()
        except Exception:
            import traceback
            print(f"[ERROR] Failed to update session active for {ticket_id} ({project_id}/{state}):")
            traceback.print_exc()
        finally:
            conn.close()


def enqueue_event(project_id: str, ticket_id: str, ticket_state: str, prompt: str, status: str = "pending") -> int:
    """Insert an event into the queue. Returns the queue item id."""
    ts = _now_iso()
    with _db_lock:
        conn = _ensure_db()
        try:
            cursor = conn.execute(
                "INSERT INTO queue (project_id, ticket_id, ticket_state, prompt, status, enqueued_at) VALUES (?, ?, ?, ?, ?, ?)",
                (project_id, ticket_id, ticket_state, prompt, status, ts),
            )
            conn.commit()
            return cursor.lastrowid
        except Exception:
            import traceback
            print(f"[ERROR] Failed to enqueue event for {ticket_id} ({project_id}/{ticket_state}):")
            traceback.print_exc()
            return -1
        finally:
            conn.close()


def dequeue_next_event(project_id: str) -> tuple | None:
    """Atomically return the oldest pending event for a project and mark it running.

    Returns (id, project_id, ticket_id, ticket_state, prompt) or None if queue is empty.
    """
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
    if row:
        return (row[0], row[1], row[2], row[3], row[4])
    return None


def update_queue_status(queue_id: int, status: Literal["pending", "running", "completed", "failed"]) -> None:
    """Update the status of a queue item."""
    with _db_lock:
        conn = _ensure_db()
        try:
            conn.execute("UPDATE queue SET status = ? WHERE id = ?", (status, queue_id))
            conn.commit()
        except Exception:
            import traceback
            print(f"[ERROR] Failed to update queue status for item {queue_id} to '{status}':")
            traceback.print_exc()
        finally:
            conn.close()


def get_pending_count(project_id: str) -> int:
    """Return the count of pending events for a project (useful for logging)."""
    row = None
    with _db_lock:
        conn = _ensure_db()
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM queue WHERE project_id = ? AND status = 'pending'",
                (project_id,),
            ).fetchone()
        finally:
            conn.close()
    return row[0] if row else 0


def _lookup_session_id(project_id: str, ticket_id: str, state: str) -> str | None:
    """Return the acp_session_id for a (project_id, ticket_id, state) tuple, or None."""
    with _db_lock:
        conn = _ensure_db()
        try:
            row = conn.execute(
                "SELECT acp_session_id FROM sessions WHERE project_id = ? AND ticket_id = ? AND ticket_state = ?",
                (project_id, ticket_id, state),
            ).fetchone()
            return row[0] if row else None
        finally:
            conn.close()
