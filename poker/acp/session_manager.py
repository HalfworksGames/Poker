import asyncio
from pathlib import Path

from .client import ACPClient
from ..persistence import (
    get_or_create_session,
    get_existing_session,
)
from ..config import get_config
from ..persistence import DB_PATH
from ..logging_config import get_logger

logger = get_logger("acp.session_manager")


# ---------------------------------------------------------------------------
# Global ACP client instances (module-level mutable state)
# ---------------------------------------------------------------------------

acp_client: ACPClient | None = None
acp_session_manager: "SessionManager | None" = None


class SessionManager:
    """Manages ACP sessions mapped to ``(project_id, ticket_id, ticket_role)`` tuples.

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
        self, project_id: str, ticket_id: str, role: str, client: ACPClient,
    ) -> str:
        """Return an existing *acp_session_id* or create a new one for the tuple."""
        async with self._session_lock:
            # Check in-memory first (fast path during active runs).
            existing = await get_existing_session(project_id, ticket_id, role)
            if existing and existing in self.active_sessions:
                return existing
            if existing:
                # DB has a session but agent is idle — load it into the client.
                # create_session(session_id=...) loads the existing session and
                # sets auto mode, ensuring the client points to the correct session.
                acp_id = await client.create_session(session_id=existing, project_id=project_id)
                return acp_id

            # No existing session — create a new one and persist it.
            acp_id = await client.create_session(project_id=project_id)
            try:
                await get_or_create_session(
                    project_id, ticket_id, role, acp_id,
                )
            except Exception:
                logger.exception("Failed to persist session %s for %s (%s/%s)", acp_id, ticket_id, project_id, role)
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

    async def is_session_active(self, project_id: str, ticket_id: str, role: str) -> bool:
        """Check whether a ticket has an active ACP session right now."""
        row = await get_existing_session(project_id, ticket_id, role)
        if not row:
            return False
        return row in self.active_sessions


async def init_acp() -> None:
    """Start the global ACP client and session manager."""
    global acp_client, acp_session_manager
    config = get_config()
    command = config.get("acp", {}).get("command", ["kimi", "acp"])
    acp_client = ACPClient(command)
    acp_session_manager = SessionManager(DB_PATH)
    await acp_client.initialize()
    logger.info("Client initialised and handshake complete.")
