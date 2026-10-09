import asyncio
import functools
import json
import os
from pathlib import Path
from datetime import datetime, timezone
from typing import Literal
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
import sqlite3
import subprocess
import threading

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
            project_id     TEXT,
            ticket_id      TEXT,
            ticket_state   TEXT,
            acp_session_id TEXT PRIMARY KEY,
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


# ---------------------------------------------------------------------------
# Project Lock Manager & Queue Worker
# ---------------------------------------------------------------------------

_lock_manager: ProjectLockManager | None = None
_lock_manager_init_lock = threading.Lock()


class ProjectLockManager:
    """Manages per-project asyncio locks for sequential execution.

    Only one active agent turn may execute inside a project repository
    at any given time. Parallel agent runs in the same repository are
    explicitly forbidden.
    """

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock: asyncio.Lock | None = None  # created lazily in get_lock()

    async def get_lock(self, project_id: str) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if project_id not in self._locks:
                self._locks[project_id] = asyncio.Lock()
            return self._locks[project_id]


def _get_lock_manager() -> ProjectLockManager:
    """Lazy-initialise the global lock manager (avoids event-loop issues at import time)."""
    global _lock_manager
    with _lock_manager_init_lock:
        if _lock_manager is None:
            _lock_manager = ProjectLockManager()
        return _lock_manager


# Tracks which projects currently have an active queue-worker loop.
_queue_workers: dict[str, asyncio.Task] = {}
_worker_spawn_lock = asyncio.Lock()  # guards _queue_workers mutations


async def drain_queue(project_id: str) -> None:
    """Drain pending events for a project in FIFO order.

    Runs the queue-worker loop for *project_id*: dequeues each pending event,
    runs the agent, and updates the queue status before moving to the next.
    """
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


# ---------------------------------------------------------------------------
# ACP Client Implementation (Kimi)
# ---------------------------------------------------------------------------


class ACPClient:
    """Lightweight async ACP client communicating with Kimi via subprocess stdio JSON-RPC.

    The client manages a single subprocess whose stdio carries a JSON-RPC 2.0
    protocol.  It provides methods to initialise the connection, create / load
    sessions, send prompts (blocking until the agent finishes), and inject
    mid-turn steering messages.
    """

    # JSON-RPC method names used by the ACP protocol.
    _INIT          = "initialize"
    _SESSION_NEW   = "session/new"
    _SESSION_LOAD  = "session/load"
    _PROMPT        = "session/prompt"
    _MESSAGE       = "session/message"

    def __init__(self, command: list[str]) -> None:
        """Create the client. *command* is the subprocess command to launch Kimi in ACP mode."""
        self._command = command
        self._process: subprocess.Process | None = None
        self._acp_session_id: str | None = None
        self._write_loop: asyncio.AbstractEventLoop | None = None
        self._request_id: int = 0
        self._pending_responses: dict[int, asyncio.Future] = {}
        self._lock = asyncio.Lock()
        self._reader_task: asyncio.Task[None] | None = None

    # -- lifecycle ----------------------------------------------------------

    async def initialize(self) -> None:
        """Start the subprocess and perform the JSON-RPC initialisation handshake."""
        self._process = await asyncio.create_subprocess_exec(
            *self._command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        assert self._process.stdin is not None
        assert self._process.stdout is not None
        self._write_loop = asyncio.get_running_loop()

        # Background task that reads incoming JSON-RPC messages.
        self._reader_task = asyncio.create_task(self._read_loop())

        # Handshake
        try:
            await self._request("initialize", {"protocolVersion": 1})
            await self._notification("notifications/initialized")
        except Exception:
            await self.close()
            raise

    async def close(self) -> None:
        """Terminate the subprocess and clean up resources."""
        if self._reader_task:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
            self._reader_task = None

        if self._process and self._process.returncode is None:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                self._process.kill()
                await self._process.wait()

    # -- internal helpers ---------------------------------------------------

    async def _read_loop(self) -> None:
        """Read JSON-RPC responses/notifications from stdout."""
        assert self._process is not None and self._process.stdout is not None
        while True:
            line = await self._process.stdout.readline()
            if not line:
                break  # EOF — subprocess exited
            try:
                message = json.loads(line.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            req_id = message.get("id")
            if req_id and req_id in self._pending_responses:
                future = self._pending_responses[req_id]
                if not future.done():
                    if "error" in message:
                        future.set_exception(Exception(message["error"]))
                    else:
                        future.set_result(message.get("result", {}))
            elif not req_id:
                print(f"[ACP] Unmatched notification: {message}")
            else:
                print(f"[ACP] Unmatched message (id={req_id}): {message}")

    async def _notification(self, method: str, params: dict | None = None) -> None:
        """Send a JSON-RPC notification (no response expected)."""
        payload = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params or {},
        }
        request_line = json.dumps(payload) + "\n"
        assert self._process is not None and self._process.stdin is not None
        self._process.stdin.write(request_line.encode("utf-8"))  # type: ignore[arg-type]
        await self._process.stdin.drain()

    async def _request(self, method: str, params: dict | None = None) -> dict:
        """Send a JSON-RPC request and wait for the corresponding response."""
        async with self._lock:
            self._request_id += 1
            req_id = self._request_id
            future: asyncio.Future[dict] = asyncio.get_event_loop().create_future()
            self._pending_responses[req_id] = future
            payload = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": params or {},
            }
            request_line = json.dumps(payload) + "\n"
            loop = self._write_loop or asyncio.get_running_loop()
            assert self._process is not None and self._process.stdin is not None
            self._process.stdin.write(request_line.encode("utf-8"))  # type: ignore[arg-type]
            await self._process.stdin.drain()

        # Release lock so _read_loop can process responses
        try:
            response = await asyncio.wait_for(future, timeout=300.0)
        except asyncio.TimeoutError:
            self._pending_responses.pop(req_id, None)
            raise RuntimeError(f"ACP request '{method}' (id={req_id}) timed out")

        self._pending_responses.pop(req_id, None)
        if "error" in response:
            raise RuntimeError(f"ACP error {req_id}: {response['error']}")
        return response

    # -- public API ---------------------------------------------------------

    @property
    def acp_session_id(self) -> str | None:
        return self._acp_session_id

    async def create_session(
        self, session_id: str | None = None, project_id: str | None = None,
    ) -> str:
        """Create a new ACP session (or load an existing one) and return its ID."""
        # Build cwd/mcpServers from project config (needed for both new and load).
        load_params: dict[str, object] = {}
        if project_id:
            projects = load_config().get("projects", {})
            cwd = projects.get(project_id)
            if cwd:
                load_params["cwd"] = cwd
                load_params["mcpServers"] = []

        if session_id:
            result = await self._request(self._SESSION_LOAD, {"sessionId": session_id, **load_params})
        else:
            result = await self._request(self._SESSION_NEW, load_params)
        self._acp_session_id = result.get("sessionId") or session_id or str(self._request_id)

        # Set auto mode so kimi doesn't ask for permission on tool calls.
        # Non-fatal — session still works without it.
        try:
            await self._request(
                "session/set_mode",
                {"sessionId": self._acp_session_id, "modeId": "auto"},
            )
        except Exception:
            print("[WARN] session/set_mode failed — permission prompts may occur")
            import traceback
            traceback.print_exc()

        return self._acp_session_id  # type: ignore[return-value]

    async def send_prompt(self, prompt: str) -> None:
        """Send a prompt to the current session and wait for the agent to finish."""
        if not self._acp_session_id:
            raise RuntimeError("No ACP session — call create_session() first")
        await self._request(
            self._PROMPT,
            {"sessionId": self._acp_session_id, "prompt": [{"type": "text", "text": prompt}]},
        )

    async def inject_message(self, message: str) -> None:
        """Inject a steering message into the active session without aborting the turn."""
        if not self._acp_session_id:
            raise RuntimeError("No ACP session — cannot inject message")
        payload = {
            "jsonrpc": "2.0",
            "method": self._MESSAGE,
            "params": {"sessionId": self._acp_session_id, "message": message},
        }
        request_line = json.dumps(payload) + "\n"
        assert self._process is not None and self._process.stdin is not None
        self._process.stdin.write(request_line.encode("utf-8"))  # type: ignore[arg-type]
        await self._process.stdin.drain()


# ---------------------------------------------------------------------------
# Session Manager
# ---------------------------------------------------------------------------


class SessionManager:
    """Manages ACP sessions mapped to ``(project_id, ticket_id, ticket_state)`` tuples.

    The database holds the durable *session_id → acp_session_id* mapping.
    *active_sessions* tracks which sessions currently have an alive ACP client
    so that the webhook handler can distinguish "agent working" from "agent idle".
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.active_sessions: dict[str, ACPClient] = {}
        self._session_lock = asyncio.Lock()

    # -- public API ---------------------------------------------------------

    async def get_or_create_acp_session(
        self, project_id: str, ticket_id: str, state: str, client: ACPClient,
    ) -> str:
        """Return an existing *acp_session_id* or create a new one for the tuple."""
        async with self._session_lock:
            # Check in-memory first (fast path during active runs).
            existing = get_existing_session(project_id, ticket_id, state)
            if existing and existing in self.active_sessions:
                return existing
            if existing:
                # DB has a session but agent is idle — load it into the client.
                acp_id = await client.create_session(session_id=existing, project_id=project_id)
                return acp_id

            # No existing session — create a new one and persist it.
            acp_id = await client.create_session(project_id=project_id)
            try:
                get_or_create_session(
                    project_id, ticket_id, state, acp_id,
                )
            except Exception:
                import traceback
                print(f"[ERROR] Failed to persist session {acp_id} for {ticket_id} ({project_id}/{state}):")
                traceback.print_exc()
            return acp_id

    def get_active_client(self, acp_session_id: str) -> ACPClient | None:
        """Return the active ACP client for a session, or *None*."""
        return self.active_sessions.get(acp_session_id)

    def register_active(self, acp_session_id: str, client: ACPClient) -> None:
        """Mark a session as actively running an agent turn."""
        self.active_sessions[acp_session_id] = client

    def unregister_active(self, acp_session_id: str) -> None:
        """Mark a session as no longer running an agent turn."""
        self.active_sessions.pop(acp_session_id, None)

    def is_session_active(self, project_id: str, ticket_id: str, state: str) -> bool:
        """Check whether a ticket has an active ACP session right now."""
        row = None
        with _db_lock:
            conn = _ensure_db()
            try:
                row = conn.execute(
                    "SELECT acp_session_id FROM sessions WHERE project_id = ? AND ticket_id = ? AND ticket_state = ?",
                    (project_id, ticket_id, state),
                ).fetchone()
            finally:
                conn.close()
        if not row:
            return False
        return row[0] in self.active_sessions if row[0] else False


# ---------------------------------------------------------------------------
# Global ACP client instances
# ---------------------------------------------------------------------------

acp_client: ACPClient | None = None
acp_session_manager: SessionManager | None = None


async def init_acp() -> None:
    """Start the global ACP client and session manager."""
    global acp_client, acp_session_manager
    config = load_config()
    command = config.get("acp", {}).get("command", ["kimi", "acp"])
    acp_client = ACPClient(command)
    acp_session_manager = SessionManager(DB_PATH)
    await acp_client.initialize()
    print("[ACP] Client initialised and handshake complete.")


app = FastAPI()

CONFIG_PATH    = Path("config.json")
COMMENT_EVENTS = {"commentAdded", "commentUpdated"}


@functools.lru_cache(maxsize=64)
def load_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    with open(CONFIG_PATH, "r") as f:
        return json.load(f)



# ---------------------------------------------------------------------------
# YouTrack REST API Client
# ---------------------------------------------------------------------------

async def fetch_issue_state(issue_id: str, config: dict) -> str | None:
    """Queries YouTrack REST API to fetch the current State of an issue."""
    yt_config = config.get("youtrack", {})
    base_url = yt_config.get("base_url")
    token = yt_config.get("token")
    if not base_url or not token:
        print("[WARN] YouTrack base_url or token missing from config; cannot query issue state")
        return None

    url = f"{base_url.rstrip('/')}/api/issues/{issue_id}?fields=customFields(name,value(name))"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                print(f"[WARN] Failed to fetch issue state from YouTrack (HTTP {resp.status_code}): {resp.text}")
                return None
            data = resp.json()
            for field in data.get("customFields", []):
                if field.get("name") == "State":
                    return (field.get("value") or {}).get("name")
    except Exception as e:
        print(f"[ERROR] Exception while fetching issue state from YouTrack: {e}")
        return None


async def fetch_issue_assignee(issue_id: str, config: dict) -> str | None:
    """Queries YouTrack REST API to fetch the current Assignee login of an issue."""
    yt_config = config.get("youtrack", {})
    base_url = yt_config.get("base_url")
    token = yt_config.get("token")
    if not base_url or not token:
        print("[WARN] YouTrack base_url or token missing from config; cannot query assignee")
        return None

    url = f"{base_url.rstrip('/')}/api/issues/{issue_id}?fields=customFields(name,value(name))"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                print(f"[WARN] Failed to fetch issue assignee from YouTrack (HTTP {resp.status_code}): {resp.text}")
                return None
            data = resp.json()
            for field in data.get("customFields", []):
                if field.get("name") == "Assignee":
                    return (field.get("value") or {}).get("name")
    except Exception as e:
        print(f"[ERROR] Exception while fetching issue assignee from YouTrack: {e}")
        return None


# ---------------------------------------------------------------------------
# On-Demand Project Poker Config (.poker.json)
# ---------------------------------------------------------------------------

@functools.lru_cache(maxsize=64)
def load_project_poker_config(project_path: str) -> dict | None:
    """Loads <project_path>/.poker.json on demand with LRU caching."""
    config_file = Path(project_path) / ".poker.json"
    if not config_file.exists():
        return None

    try:
        with open(config_file, "r") as f:
            config = json.load(f)
        return config
    except Exception as e:
        print(f"[ERROR] Failed to load .poker.json from '{project_path}': {e}")
        return None


def resolve_role_for_state(poker_config: dict, state: str | None) -> tuple[str, list[str]] | None:
    """Matches ticket state against roles defined in .poker.json.

    Returns (role_name, skills_list) if a matching role is found, otherwise None.
    """
    if not poker_config or not state:
        return None

    normalized_state = state.strip().lower()
    roles = poker_config.get("roles", {})
    for role_name, role_data in roles.items():
        handled_states = role_data.get("states", [])
        if any(s.strip().lower() == normalized_state for s in handled_states):
            skills = role_data.get("skills", [])
            return role_name, skills

    return None


# ---------------------------------------------------------------------------
# Prompt formatters
# ---------------------------------------------------------------------------

def format_mention_prompt(
    timestamp: str,
    project_id: str,
    issue_id: str,
    summary: str,
    state: str | None,
    event: str,
    author_name: str,
    author_login: str,
    comment_text: str,
    skills: list[str] | None = None,
) -> str:
    state_display = state or "Unknown"
    skills_section = ""
    if skills:
        skills_lines = "\n".join(f"- {s}" for s in skills)
        skills_section = f"Suggested Skills (if available):\n{skills_lines}\n\n"

    return (
        f"[AUTOMATED YOUTRACK NOTIFICATION]\n\n"
        f"Timestamp: {timestamp}\n"
        f"Project:   {project_id}\n"
        f"Issue:     {issue_id} — \"{summary}\"\n"
        f"State:     {state_display}\n"
        f"Event:     {event}\n"
        f"Author:    {author_name} (@{author_login})\n\n"
        f"---\n\n"
        f"User @{author_login} mentioned you in a comment:\n\n"
        f"> {comment_text}\n\n"
        f"---\n\n"
        f"{skills_section}"
        f"System Reminder:\n"
        f"This is an automated notification.\n"
        f"The user is not actively monitoring this conversation.\n"
        f"Leave a comment on the relevant issue if a response or status update is required."
    )


def format_assignment_prompt(
    timestamp: str,
    project_id: str,
    issue_id: str,
    summary: str,
    state: str | None,
    assigned_by_name: str,
    assigned_by_login: str,
    skills: list[str] | None = None,
) -> str:
    state_display = state or "Unknown"
    skills_section = ""
    if skills:
        skills_lines = "\n".join(f"- {s}" for s in skills)
        skills_section = f"Suggested Skills (if available):\n{skills_lines}\n\n"

    return (
        f"[AUTOMATED YOUTRACK NOTIFICATION]\n\n"
        f"Timestamp: {timestamp}\n"
        f"Project:   {project_id}\n"
        f"Issue:     {issue_id} — \"{summary}\"\n"
        f"State:     {state_display}\n"
        f"Event:     issueUpdated\n"
        f"Author:    {assigned_by_name} (@{assigned_by_login})\n\n"
        f"---\n\n"
        f"> A new issue has been assigned to you. Please review and act accordingly.\n\n"
        f"---\n\n"
        f"{skills_section}"
        f"System Reminder:\n"
        f"This is an automated notification.\n"
        f"The user is not actively monitoring this conversation.\n"
        f"Leave a comment on the relevant issue if a response or status update is required."
    )


# ---------------------------------------------------------------------------
# Background task
# ---------------------------------------------------------------------------

async def run_agent(
    ticket_id: str,
    prompt: str,
    project_id: str,
    state: str,
) -> None:
    """Send *prompt* to the ACP client for the given (project, ticket, state) tuple.

    Uses the global *acp_client* and *acp_session_manager* to create or reuse
    an ACP session, then sends the prompt and waits for the agent to finish.
    """
    if not acp_client or not acp_session_manager:
        raise RuntimeError("ACP client not initialised — call init_acp() first")

    # Get or create an ACP session for this (project, ticket, state) tuple.
    acp_session_id = await acp_session_manager.get_or_create_acp_session(
        project_id, ticket_id, state, acp_client,
    )
    client = acp_session_manager.get_active_client(acp_session_id) or acp_client

    print(f"--- PROMPT (ACP session {acp_session_id}) ---\n{prompt}\n------------------------------------------------")

    # Register this session as active while the agent runs.
    acp_session_manager.register_active(acp_session_id, client)

    try:
        await client.send_prompt(prompt)
    finally:
        update_session_active(project_id, ticket_id, state, acp_session_id)
        acp_session_manager.unregister_active(acp_session_id)
    print(f"[ACP] Agent finished for {ticket_id} (session {acp_session_id})")


# ---------------------------------------------------------------------------
# Webhook endpoint
# ---------------------------------------------------------------------------

@app.post("/webhook/youtrack")
async def handle_youtrack_webhook(request: Request):
    payload = await request.json()

    event      = payload.get("event")
    issue_id   = payload.get("id")
    summary    = payload.get("summary", "")
    project_id = payload.get("project", {}).get("key")
    timestamp  = payload.get("timestamp") or datetime.now(timezone.utc).isoformat()

    if not event or not issue_id or not project_id:
        raise HTTPException(status_code=400, detail="Missing required webhook fields (event, id, project.key)")

    config       = load_config()
    agent_config = config.get("agent", {})
    agent_login = agent_config.get("login", "")
    agent_mention = agent_config.get("mention", f"@{agent_login}")
    project_map  = config.get("projects", {})

    # Resolve project path early
    project_path = project_map.get(project_id)
    if not project_path or not os.path.exists(project_path):
        print(f"[WARN] No directory mapping found for project '{project_id}'")
        raise HTTPException(status_code=404, detail=f"Project path for '{project_id}' not found")

    prompt = None
    state = None
    comment_text = None
    author_login = None
    author_name = None
    assigned_by_login = None
    assigned_by_name = None

    if event in COMMENT_EVENTS:
        comments = payload.get("comments", [])
        if not comments:
            return JSONResponse(content={"status": "ignored", "reason": "no comments", "event": event})

        comment      = comments[0]
        comment_text = comment.get("text", "")
        author_login = comment.get("author", {}).get("login", "")
        author_name  = comment.get("author", {}).get("fullName", "Unknown")

        if author_login == agent_login:
            print(f"[FILTER] Dropping {event} — authored by agent")
            return JSONResponse(content={"status": "ignored", "reason": "agent-authored", "event": event})

        if agent_mention.lower() not in comment_text.lower():
            print(f"[FILTER] Dropping {event} — agent not mentioned")
            return JSONResponse(content={"status": "ignored", "reason": "agent not mentioned", "event": event})

        # Resolve issue state from YouTrack API
        state = await fetch_issue_state(issue_id, config)
        print(f"[YOUTRACK] Resolved State for {issue_id}: '{state}'")

    elif event == "issueUpdated":
        updated_by_login = payload.get("updatedBy", {}).get("login", "")
        changed_fields   = payload.get("changedFields", [])

        if updated_by_login == agent_login:
            print(f"[FILTER] Dropping issueUpdated — triggered by agent")
            return JSONResponse(content={"status": "ignored", "reason": "agent-authored", "event": event})

        agent_login_lower = agent_login.lower()

        # --- Detect Assignee change ---
        assignee_change = next(
            (f for f in changed_fields
             if f.get("name") == "Assignee"
             and (f.get("value") or {}).get("login", "").lower() == agent_login_lower),
            None
        )

        # --- Detect State change ---
        state_change_field = next(
            (f for f in changed_fields if f.get("name") == "State"),
            None
        )
        state_changed = state_change_field is not None

        # Need the agent's login to proceed — from assignee change or current issue state
        current_assignee = None
        if assignee_change:
            current_assignee = (assignee_change.get("value") or {}).get("login", "").lower()
        elif state_changed:
            # Assignee not in payload; fetch from YouTrack API
            current_assignee = await fetch_issue_assignee(issue_id, config)
            if current_assignee:
                current_assignee = current_assignee.lower()
                print(f"[YOUTRACK] Resolved Assignee for {issue_id}: '{current_assignee}'")

        if not current_assignee or current_assignee != agent_login_lower:
            print(f"[FILTER] Dropping issueUpdated — agent not assigned")
            return JSONResponse(content={"status": "ignored", "reason": "agent not assigned", "event": event})

        # --- Resolve the new state ---
        state = None
        if state_changed:
            state = (state_change_field.get("value") or {}).get("name")
        if state is None:
            state = next(
                ((f.get("value") or {}).get("name") for f in changed_fields if f.get("name") == "State"),
                None
            )
        if state is None:
            state = await fetch_issue_state(issue_id, config)
        print(f"[YOUTRACK] Resolved State for {issue_id}: '{state}'")

        assigned_by_login = payload.get("updatedBy", {}).get("login", "unknown")
        assigned_by_name  = payload.get("updatedBy", {}).get("fullName", "Unknown")

    else:
        # commentDeleted, issueCreated, and anything unrecognised — silently ignore
        print(f"[FILTER] Dropping {event} — not actionable")
        return JSONResponse(content={"status": "ignored", "event": event})

    # On-demand .poker.json role resolution
    poker_config = load_project_poker_config(project_path)
    if not poker_config:
        print(f"[FILTER] Dropping {event} — .poker.json not found in '{project_path}'")
        return JSONResponse(content={"status": "ignored", "reason": "no .poker.json in project", "event": event, "issue": issue_id})

    matched_role = resolve_role_for_state(poker_config, state)
    if not matched_role:
        print(f"[FILTER] Dropping {event} — state '{state}' has no responsible role in .poker.json")
        return JSONResponse(content={"status": "ignored", "reason": f"unhandled state '{state}'", "event": event, "issue": issue_id, "state": state})

    role_name, skills = matched_role
    print(f"[ROLE] Matched role '{role_name}' with skills {skills} for state '{state}'")

    if event in COMMENT_EVENTS:
        prompt = format_mention_prompt(
            timestamp=timestamp,
            project_id=project_id,
            issue_id=issue_id,
            summary=summary,
            state=state,
            event=event,
            author_name=author_name,
            author_login=author_login,
            comment_text=comment_text,
            skills=skills,
        )
    else:
        prompt = format_assignment_prompt(
            timestamp=timestamp,
            project_id=project_id,
            issue_id=issue_id,
            summary=summary,
            state=state,
            assigned_by_name=assigned_by_name,
            assigned_by_login=assigned_by_login,
            skills=skills,
        )

    # Mid-turn steering: if an ACP session is active for this ticket, inject
    # the message directly instead of queuing it.
    if (
        acp_client
        and acp_session_manager
        and acp_session_manager.is_session_active(project_id, issue_id, state)
    ):
        try:
            # Prefer the active client from the current ACP session (avoids a
            # stale-ID race window after session replacement).
            client_id = acp_client.acp_session_id
            active_client = acp_session_manager.get_active_client(client_id)
            if not active_client:
                # Fallback: look up the session ID from the DB.
                session_id = _lookup_session_id(project_id, issue_id, state)
                if session_id:
                    active_client = acp_session_manager.get_active_client(session_id)
            if active_client:
                await active_client.inject_message(prompt)
                print(f"[ACP] Injected steering message for {issue_id} (project={project_id})")
                return JSONResponse(
                        content={
                            "status": "injected",
                            "event": event,
                            "issue": issue_id,
                        },
                    )
        except Exception:
            import traceback
            traceback.print_exc()
            print(f"[WARN] Mid-turn injection failed for {issue_id} — falling back to queue")

    # Enqueue the event and kick off the project's queue worker.
    # The webhook returns immediately; actual agent execution happens in drain_queue.
    queue_id = enqueue_event(project_id, issue_id, state, prompt, "pending")
    print(f"[QUEUE] Enqueued event {queue_id} for {issue_id} (project={project_id})")
    asyncio.create_task(start_queue_worker(project_id))

    return JSONResponse(
        content={
            "status": "queued",
            "queue_id": queue_id,
            "event": event,
            "issue": issue_id,
            "state": state,
            "role": role_name,
            "skills": skills,
            "project_path": project_path,
        },
    )


# ---------------------------------------------------------------------------
# Server startup hook
# ---------------------------------------------------------------------------

from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Called once on server startup — initialise persistence and the ACP client."""
    init_db()
    await init_acp()
    await recover_pending_queue()
    yield
    print("[SERVER] Shutting down — all queue workers will finish current events.")
    if acp_client:
        await acp_client.close()


app.router.lifespan_context = lifespan


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=9000)
