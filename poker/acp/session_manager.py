import asyncio
from pathlib import Path

from .client import ACPClient
from ..persistence import (
    DB_PATH,
    get_or_create_session,
    get_existing_session,
)
from ..logging_config import get_logger

logger = get_logger("acp.session_manager")


# ---------------------------------------------------------------------------
# Global ACP client instances (module-level mutable state)
# ---------------------------------------------------------------------------

acp_session_manager: "SessionManager | None" = None


class SessionManager:
    """Manages ACP sessions mapped to ``(project_id, ticket_id, ticket_role)`` tuples.

    The database holds the durable *session_id → acp_session_id* mapping.
    *active_sessions* tracks which sessions currently have an alive ACP client
    so that the webhook handler can distinguish "agent working" from "agent idle".

    *role_clients* holds one ACPClient per role, each running its own subprocess
    with a unique ``YOUTRACK_AGENT_TOKEN`` so agents authenticate as themselves.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.active_sessions: dict[str, ACPClient] = {}
        self.role_clients: dict[str, ACPClient] = {}
        self._session_lock = asyncio.Lock()

    # -- lifecycle ----------------------------------------------------------

    async def initialize(
        self,
        roles: dict[str, tuple[str, str | None]],
        command: list[str] | None = None,
    ) -> None:
        """Create one ACPClient per role and initialise them.

        *roles* is ``{role_name: (agent_login, token)}``.  Each client gets
        its own subprocess with ``YOUTRACK_AGENT_TOKEN`` injected.

        When *roles* is empty or ``None``, falls back to a single default
        client using the supplied *command* (backward-compatible mode).
        """
        if roles:
            for role_name, (agent_login, token) in roles.items():
                client = ACPClient(command or ["kimi", "acp"], agent_login=agent_login, token=token)
                await client.initialize()
                self.role_clients[role_name] = client
                logger.info("Initialised role client '%s' (agent=%s)", role_name, agent_login)
        else:
            # Backward-compatible: single default client
            default_client = ACPClient(command or ["kimi", "acp"])
            await default_client.initialize()
            self.role_clients["default"] = default_client
            logger.info("Initialised default ACP client (backward-compatible mode)")

    async def close(self) -> None:
        """Terminate all role clients and clean up resources."""
        for role_name, client in self.role_clients.items():
            try:
                await client.close()
                logger.debug("Closed role client '%s'", role_name)
            except Exception:
                logger.exception("Error closing role client '%s'", role_name)
        self.role_clients.clear()

    # -- public API ---------------------------------------------------------

    async def get_or_create_acp_session(
        self, project_id: str, ticket_id: str, role: str,
    ) -> ACPClient:
        """Return the ACP client for *role* and ensure a session exists.

        Looks up the correct ACPClient from *role_clients* based on the role.
        Creates a new ACP session (or loads an existing one) for the
        ``(project_id, ticket_id, role)`` tuple.

        Returns the ACPClient that owns the session.
        """
        client = self.role_clients.get(role)
        if client is None:
            raise RuntimeError(
                f"No ACP client for role '{role}' — call initialize() with role definitions first"
            )

        async with self._session_lock:
            # Check in-memory first (fast path during active runs).
            existing = await get_existing_session(project_id, ticket_id, role)
            if existing and existing in self.active_sessions:
                return client
            if existing:
                # DB has a session but agent is idle — load it into the client.
                acp_id = await client.create_session(session_id=existing, project_id=project_id)
                return client

            # No existing session — create a new one and persist it.
            acp_id = await client.create_session(project_id=project_id)
            try:
                await get_or_create_session(
                    project_id, ticket_id, role, acp_id,
                )
            except Exception:
                logger.exception("Failed to persist session %s for %s (%s/%s)", acp_id, ticket_id, project_id, role)
            return client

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


async def init_acp(
    roles: dict[str, tuple[str, str | None]] | None = None,
    command: list[str] | None = None,
) -> None:
    """Start the ACP clients and session manager.

    *roles* is ``{role_name: (agent_login, token)}`` for per-role mode.
    When *roles* is ``None``, falls back to a single default client
    using *command* (backward-compatible mode).
    """
    global acp_session_manager
    acp_session_manager = SessionManager(DB_PATH)
    await acp_session_manager.initialize(roles, command)
    logger.info("Client initialised and handshake complete.")
