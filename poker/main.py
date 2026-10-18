"""FastAPI application entry point."""

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI

from .acp import init_acp, session_manager
from .config import get_config, load_project_poker_config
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


def get_acp_from_app_state() -> "SessionManager":
    """Resolve the session manager from *app.state* at request time.

    Called by dependency-injection consumers.  The lifespan populates
    ``app.state.acp_session_manager`` during startup.
    """
    # Lazy import to avoid circular dependencies.
    from .acp.session_manager import SessionManager

    state = app.state
    acp_session_manager: SessionManager | None = getattr(state, "acp_session_manager", None)

    if acp_session_manager is None:
        raise RuntimeError(
            "ACP session manager not initialised — call init_acp() inside lifespan first"
        )
    return acp_session_manager


async def run_agent(
    ticket_id: str,
    prompt: str,
    project_id: str,
    role: str,
    acp_session_manager: "SessionManager | None" = None,
) -> None:
    """Send *prompt* to the ACP client for the given (project, ticket, role) tuple.

    Accepts an optional *acp_session_manager* parameter for dependency
    injection (testing).  When not provided, falls back to the
    module-level globals.
    """
    if acp_session_manager is None:
        try:
            acp_session_manager = get_acp_from_app_state()
        except RuntimeError:
            # Outside lifespan context (e.g. startup recovery) — fall back
            # to module-level globals set by init_acp().
            from .acp import session_manager as _acp_sm
            acp_session_manager = _acp_sm.acp_session_manager

    if acp_session_manager is None:
        raise RuntimeError("ACP session manager not initialised — call init_acp() first")

    # Get or create an ACP session for this (project, ticket, role) tuple.
    # This returns the correct ACPClient for the role.
    client = await acp_session_manager.get_or_create_acp_session(
        project_id, ticket_id, role,
    )

    # Determine which acp_session_id to use for active tracking.
    acp_session_id = client.acp_session_id or str(id(client))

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
    """Called once on server startup — initialise persistence and the ACP clients."""
    setup_logging()
    await init_db()

    # Build per-role ACP clients from project configs.
    config = get_config()
    projects = config.get("projects", {})
    command = config.get("acp", {}).get("command", ["kimi", "acp"])

    # Load .poker.user.json from the first project to get agent tokens.
    agent_tokens: dict[str, str] = {}
    for pid, ppath in projects.items():
        user_config = _load_user_config(ppath)
        if user_config and "agents" in user_config:
            for agent in user_config["agents"]:
                login = agent.get("login", "").lower()
                token = agent.get("token", "")
                if login and token:
                    agent_tokens[login] = token
        # Only use first project's user config for tokens (agents are shared)
        break

    # Collect all unique roles across projects.
    roles: dict[str, tuple[str, str | None]] = {}
    for pid, ppath in projects.items():
        project_config = load_project_poker_config(ppath)
        if not project_config:
            continue
        for role_name, role_data in project_config.get("roles", {}).items():
            if role_name in roles:
                continue  # already seen this role
            agent = role_data.get("agent", {})
            if isinstance(agent, dict):
                login = agent.get("login", "")
            else:
                login = str(agent or "")
            if not login:
                continue
            login_lower = login.lower()
            token = agent_tokens.get(login_lower)
            if token is None:
                logger.warning(
                    "No token found for role '%s' (agent '%s') — "
                    "client will run without YOUTRACK_AGENT_TOKEN",
                    role_name, login,
                )
            roles[role_name] = (login, token)

    if roles:
        logger.info("Initialising %d per-role ACP clients: %s", len(roles), list(roles.keys()))
    await init_acp(roles=roles if roles else None, command=command)

    # Store session manager in app.state for DI consumption.
    _app.state.acp_session_manager = session_manager.acp_session_manager
    await recover_pending_queue()
    yield
    logger.info("Shutting down — all queue workers will finish current events.")
    if session_manager.acp_session_manager:
        await session_manager.acp_session_manager.close()
    await close_db()


def _load_user_config(project_path: str) -> dict | None:
    """Load .poker.user.json from *project_path*, return *None* on failure."""
    config_file = Path(project_path) / ".poker.user.json"
    if not config_file.exists():
        return None
    try:
        with open(config_file, "r") as f:
            return json.load(f)
    except Exception as e:
        logger.error("Failed to load .poker.user.json from '%s': %s", project_path, e)
        return None


app.router.lifespan_context = lifespan


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=9000)
