"""FastAPI application entry point."""

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from fastapi import Depends, FastAPI

from .acp import init_acp, session_manager
from .logging_config import get_logger, setup_logging
from .health import register_health_routes
from .persistence import close_db, init_db, update_session_active
from .queue import recover_pending_queue
from .webhook import register_webhook_routes

if TYPE_CHECKING:
    from .acp.client import ACPClient
    from .acp.session_manager import SessionManager

logger = get_logger(__name__)


app = FastAPI()
register_health_routes(app)
register_webhook_routes(app)


def get_acp_from_app_state() -> tuple["ACPClient", "SessionManager"]:
    """Resolve ACP client and session manager from *app.state* at request time.

    Called by dependency-injection consumers.  The lifespan populates
    ``app.state.acp_client`` and ``app.state.acp_session_manager`` during
    startup.
    """
    from starlette.applications import Starlette

    # Lazy import to avoid circular dependencies.
    from .acp.client import ACPClient
    from .acp.session_manager import SessionManager

    state = app.state
    acp_client: ACPClient | None = getattr(state, "acp_client", None)
    acp_session_manager: SessionManager | None = getattr(state, "acp_session_manager", None)

    if acp_client is None or acp_session_manager is None:
        raise RuntimeError(
            "ACP dependencies not initialised — call init_acp() inside lifespan first"
        )
    return acp_client, acp_session_manager


async def run_agent(
    ticket_id: str,
    prompt: str,
    project_id: str,
    role: str,
    acp_client: "ACPClient | None" = None,
    acp_session_manager: "SessionManager | None" = None,
) -> None:
    """Send *prompt* to the ACP client for the given (project, ticket, role) tuple.

    Accepts optional *acp_client* and *acp_session_manager* parameters for
    dependency injection (testing).  When not provided, falls back to the
    module-level globals.
    """
    if acp_client is None or acp_session_manager is None:
        try:
            acp_client, acp_session_manager = get_acp_from_app_state()
        except RuntimeError:
            # Outside lifespan context (e.g. startup recovery) — fall back
            # to module-level globals set by init_acp().
            from .acp import session_manager as _acp_sm
            acp_client = acp_client or _acp_sm.acp_client
            acp_session_manager = acp_session_manager or _acp_sm.acp_session_manager

    if not acp_client or not acp_session_manager:
        raise RuntimeError("ACP client not initialised — call init_acp() first")

    # Get or create an ACP session for this (project, ticket, role) tuple.
    acp_session_id = await acp_session_manager.get_or_create_acp_session(
        project_id, ticket_id, role, acp_client,
    )
    client = acp_session_manager.get_active_client(acp_session_id) or acp_client

    logger.debug("--- PROMPT (ACP session %s) ---\n%s\n------------------------------------------------", acp_session_id, prompt)

    # Register this session as active while the agent runs.
    acp_session_manager.register_active(acp_session_id, client)

    try:
        await client.send_prompt(prompt)
    finally:
        await update_session_active(project_id, ticket_id, role, acp_session_id)
        acp_session_manager.unregister_active(acp_session_id)
    logger.info("Agent finished for %s (session %s)", ticket_id, acp_session_id)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Called once on server startup — initialise persistence and the ACP client."""
    setup_logging()
    await init_db()
    await init_acp()
    # Store ACP instances in app.state for DI consumption.
    _app.state.acp_client = session_manager.acp_client
    _app.state.acp_session_manager = session_manager.acp_session_manager
    await recover_pending_queue()
    yield
    logger.info("Shutting down — all queue workers will finish current events.")
    if session_manager.acp_client:
        await session_manager.acp_client.close()
    await close_db()


app.router.lifespan_context = lifespan


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=9000)
