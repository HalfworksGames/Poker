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
    """Manages ACP sessions mapped to ``(project_id, ticket_id, agent_login)`` tuples.

    The database holds the durable *session_id → acp_session_id* mapping.
    *active_sessions* tracks which sessions currently have an alive ACP client
    so that the webhook handler can distinguish "agent working" from "agent idle".

    *agent_clients* holds one ACPClient per agent, each running its own subprocess
    with a unique ``YOUTRACK_AGENT_TOKEN`` so agents authenticate as themselves.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.active_sessions: dict[str, ACPClient] = {}
        self.agent_clients: dict[str, ACPClient] = {}
        self._session_lock = asyncio.Lock()

    # -- lifecycle ----------------------------------------------------------

    async def initialize(
        self,
        agents: dict[str, tuple[str, str | None]] | None = None,
        command: list[str] | None = None,
        timeout: float = 300.0,
    ) -> None:
        """Create one ACPClient per agent and initialise them.

        *agents* is ``{agent_login: (login, token)}``.  Each client gets
        its own subprocess with ``YOUTRACK_AGENT_TOKEN`` injected.

        When *agents* is empty or ``None``, falls back to a single default
        client using the supplied *command* (backward-compatible mode).

        *timeout* is the request timeout in seconds (default 300).
        """
        if agents:
            for agent_login, (login, token) in agents.items():
                client = ACPClient(
                    command or ["kimi", "acp"],
                    agent_login=login,
                    token=token,
                    timeout=timeout,
                )
                await client.initialize()
                self.agent_clients[agent_login] = client
                logger.info("Initialised agent client '%s'", agent_login)
        else:
            # Backward-compatible: single default client
            default_client = ACPClient(
                command or ["kimi", "acp"],
                timeout=timeout,
            )
            await default_client.initialize()
            self.agent_clients["default"] = default_client
            logger.info("Initialised default ACP client (backward-compatible mode)")

    async def close(self) -> None:
        """Terminate all agent clients and clean up resources."""
        for agent_login, client in self.agent_clients.items():
            try:
                await client.close()
                logger.debug("Closed agent client '%s'", agent_login)
            except Exception:
                logger.exception("Error closing agent client '%s'", agent_login)
        self.agent_clients.clear()

    # -- public API ---------------------------------------------------------

    async def get_or_create_acp_session(
        self, project_id: str, ticket_id: str, agent_login: str,
    ) -> tuple[ACPClient, str]:
        """Return the ACP client for *agent_login* and ensure a session exists.

        Looks up the correct ACPClient from *agent_clients* based on the agent.
        Creates a new ACP session (or loads an existing one) for the
        ``(project_id, ticket_id, agent_login)`` tuple.

        Returns ``(client, acp_session_id)``.  The session ID is handed back
        explicitly so callers can pass it to ``send_prompt`` instead of
        relying on the client's mutable current-session field — one client is
        shared across projects, and an interleaved run could otherwise
        clobber that field and reroute this run's prompt.
        """
        # The client registry is keyed by lowercase login; normalize
        # defensively so original-case callers (e.g. queue rows written
        # before the enqueue-boundary normalization) still resolve, and
        # sessions stay keyed consistently.
        agent_login = agent_login.lower()
        client = self.agent_clients.get(agent_login)
        if client is None:
            raise RuntimeError(
                f"No ACP client for agent '{agent_login}' — call initialize() with agent definitions first"
            )

        async with self._session_lock:
            # Check in-memory first (fast path during active runs).
            existing = await get_existing_session(project_id, ticket_id, agent_login)
            if existing and existing in self.active_sessions:
                return client, existing
            if existing:
                # DB has a session but agent is idle — load it into the client.
                acp_id = await client.create_session(session_id=existing, project_id=project_id)
                return client, acp_id

            # No existing session — create a new one and persist it.
            acp_id = await client.create_session(project_id=project_id)
            try:
                await get_or_create_session(
                    project_id, ticket_id, agent_login, acp_id,
                )
            except Exception:
                logger.exception("Failed to persist session %s for %s (%s/%s)", acp_id, ticket_id, project_id, agent_login)
            return client, acp_id

    def get_active_client(self, acp_session_id: str) -> ACPClient | None:
        """Return the active ACP client for a session, or *None*."""
        return self.active_sessions.get(acp_session_id)

    def register_active(self, acp_session_id: str, client: ACPClient) -> None:
        """Mark a session as actively running an agent turn."""
        self.active_sessions[acp_session_id] = client

    def unregister_active(self, acp_session_id: str) -> None:
        """Mark a session as no longer running an agent turn."""
        self.active_sessions.pop(acp_session_id, None)

    async def is_session_active(self, project_id: str, ticket_id: str, agent_login: str) -> bool:
        """Check whether a ticket has an active ACP session right now."""
        row = await get_existing_session(project_id, ticket_id, agent_login)
        if not row:
            return False
        return row in self.active_sessions


async def init_acp(
    agents: dict[str, tuple[str, str | None]] | None = None,
    command: list[str] | None = None,
    timeout: float = 300.0,
) -> None:
    """Start the ACP clients and session manager.

    *agents* is ``{agent_login: (login, token)}`` for per-agent mode.
    When *agents* is ``None``, falls back to a single default client
    using *command* (backward-compatible mode).

    *timeout* is the request timeout in seconds (default 300).
    """
    global acp_session_manager
    acp_session_manager = SessionManager(DB_PATH)
    await acp_session_manager.initialize(agents, command, timeout)
    logger.info("Client initialised and handshake complete.")
