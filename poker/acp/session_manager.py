import asyncio
from pathlib import Path

from .client import ACPClient
from ..persistence import (
    get_or_create_session,
    get_existing_session,
    _db_lock,
    _ensure_db,
)
from ..config import load_config
from ..persistence import DB_PATH


# ---------------------------------------------------------------------------
# Global ACP client instances (module-level mutable state)
# ---------------------------------------------------------------------------

acp_client: ACPClient | None = None
acp_session_manager: "SessionManager | None" = None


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
                # DB has a session but agent is idle — set auto mode on it.
                # Do NOT call create_session (which would create a new session);
                # just ensure the permission mode is auto so the agent can act.
                try:
                    await client.set_mode("auto")
                except Exception:
                    print(f"[WARN] set_mode failed for existing session {existing}")
                return existing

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


async def init_acp() -> None:
    """Start the global ACP client and session manager."""
    global acp_client, acp_session_manager
    config = load_config()
    command = config.get("acp", {}).get("command", ["kimi", "acp"])
    acp_client = ACPClient(command)
    acp_session_manager = SessionManager(DB_PATH)
    await acp_client.initialize()
    print("[ACP] Client initialised and handshake complete.")
