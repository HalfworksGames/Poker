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
from .queue import _get_worker_spawn_lock, _queue_workers, recover_pending_queue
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
    agent_login: str,
    acp_session_manager: "SessionManager | None" = None,
) -> None:
    """Send *prompt* to the ACP client for the given agent.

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

    # Get or create an ACP session for this (project, ticket, agent) tuple.
    # This returns the correct ACPClient for the agent together with the
    # session ID acquired for this run — threaded explicitly into
    # send_prompt so an interleaved run sharing this client (an agent
    # listed in two projects) cannot reroute the prompt.
    client, acp_session_id = await acp_session_manager.get_or_create_acp_session(
        project_id, ticket_id, agent_login,
    )

    logger.debug("--- PROMPT (ACP session %s) ---\n%s\n------------------------------------------------", acp_session_id, prompt)

    # Register this session as active while the agent runs.
    acp_session_manager.register_active(acp_session_id, client)

    try:
        await client.send_prompt(prompt, acp_session_id)
    finally:
        await update_session_active(project_id, ticket_id, agent_login, acp_session_id)
        acp_session_manager.unregister_active(acp_session_id)
    logger.info("Agent finished for %s (session %s)", ticket_id, acp_session_id)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Called once on server startup — initialise persistence and the ACP clients."""
    setup_logging()
    await init_db()

    # Build per-agent ACP clients from project configs.
    config = get_config()
    projects = config.get("projects", {})
    command = config.get("acp", {}).get("command", ["kimi", "acp"])
    timeout = config.get("acp", {}).get("timeout", 300.0)

    # Load agent tokens from EVERY project's .poker.user.json and merge them.
    # Agents are usually shared across projects; the first project in config
    # order always wins.  On a token conflict:
    #   - same YouTrack instance (same/unknown base_url)  -> drift: warn loudly
    #   - different instances                              -> legitimate (agents
    #     hold per-instance tokens): info log only, no drift alarm
    # A project that omits youtrack.base_url runs on the app-level default,
    # so it is classified against that default — not treated as unknown.
    app_base_url = config.get("youtrack", {}).get("base_url")
    agent_tokens: dict[str, str] = {}
    token_source: dict[str, tuple[str, str | None]] = {}
    for pid, ppath in projects.items():
        user_config = _load_user_config(ppath)
        if not (user_config and "agents" in user_config):
            continue
        base_url = (user_config.get("youtrack") or {}).get("base_url") or app_base_url
        for agent in user_config["agents"]:
            login = agent.get("login", "").lower()
            token = agent.get("token", "")
            if not login or not token:
                continue
            if login in agent_tokens:
                if agent_tokens[login] != token:
                    src_pid, src_url = token_source[login]
                    if src_url == base_url:
                        logger.warning(
                            "Agent token conflict for '%s': projects '%s' and '%s' "
                            "point at the same YouTrack instance but define "
                            "different tokens — keeping the one from '%s' (first in "
                            "config order). Make the tokens consistent.",
                            login, src_pid, pid, src_pid,
                        )
                    else:
                        logger.info(
                            "Agent '%s' has different tokens in '%s' and '%s' "
                            "(different YouTrack instances) — using the one from "
                            "'%s' (first in config order).",
                            login, src_pid, pid, src_pid,
                        )
                continue
            agent_tokens[login] = token
            token_source[login] = (pid, base_url)

    # Collect all unique agents across projects.
    agent_clients: dict[str, tuple[str, str | None]] = {}
    for pid, ppath in projects.items():
        project_config = load_project_poker_config(ppath)
        if not project_config:
            continue
        for agent in project_config.get("agents", []):
            login = agent.get("login", "")
            if not login:
                continue
            login_lower = login.lower()
            if login_lower in agent_clients:
                continue  # already seen this agent
            token = agent_tokens.get(login_lower)
            if token is None:
                logger.warning(
                    "No token found for agent '%s' — "
                    "client will run without YOUTRACK_AGENT_TOKEN",
                    login,
                )
            agent_clients[login_lower] = (login, token)

    if agent_clients:
        logger.info("Initialising %d per-agent ACP clients: %s", len(agent_clients), list(agent_clients.keys()))
    await init_acp(agents=agent_clients if agent_clients else None, command=command, timeout=timeout)

    # Store session manager in app.state for DI consumption.
    _app.state.acp_session_manager = session_manager.acp_session_manager
    # Thread the session manager into recovery explicitly, matching how
    # start_queue_worker/drain_queue receive it — the recovery workers run
    # as background tasks and should not depend on the app.state fallback.
    await recover_pending_queue(session_manager.acp_session_manager)
    yield
    logger.info("Shutting down — all queue workers will finish current events.")

    # Cancel all queue worker tasks before closing resources.
    async with await _get_worker_spawn_lock():
        for task in _queue_workers.values():
            task.cancel()
        _queue_workers.clear()

    # Close ACP clients — each client close is individually wrapped internally.
    if session_manager.acp_session_manager:
        try:
            await session_manager.acp_session_manager.close()
        except Exception:
            logger.exception("Error closing ACP session manager")

    # Close database — must run even if ACP close fails.
    try:
        await close_db()
    except Exception:
        logger.exception("Error closing database")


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
