"""FastAPI application entry point."""

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI

from .acp import init_acp, session_manager
from .health import register_health_routes
from .persistence import init_db, update_session_active
from .queue import recover_pending_queue
from .webhook import register_webhook_routes


app = FastAPI()
register_health_routes(app)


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
    if not session_manager.acp_client or not session_manager.acp_session_manager:
        raise RuntimeError("ACP client not initialised — call init_acp() first")

    # Get or create an ACP session for this (project, ticket, state) tuple.
    acp_session_id = await session_manager.acp_session_manager.get_or_create_acp_session(
        project_id, ticket_id, state, session_manager.acp_client,
    )
    original_session_id = acp_session_id
    client = session_manager.acp_session_manager.get_active_client(acp_session_id) or session_manager.acp_client

    print(f"--- PROMPT (ACP session {acp_session_id}) ---\n{prompt}\n------------------------------------------------")

    # Register this session as active while the agent runs.
    session_manager.acp_session_manager.register_active(acp_session_id, client)

    try:
        await client.send_prompt(prompt)
    finally:
        await update_session_active(project_id, ticket_id, state, acp_session_id)
        # Only unregister if this session wasn't replaced by a newer one.
        if acp_session_id == original_session_id:
            session_manager.acp_session_manager.unregister_active(acp_session_id)
    print(f"[ACP] Agent finished for {ticket_id} (session {acp_session_id})")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Called once on server startup — initialise persistence and the ACP client."""
    await init_db()
    await init_acp()
    await recover_pending_queue()
    yield
    print("[SERVER] Shutting down — all queue workers will finish current events.")
    if session_manager.acp_client:
        await session_manager.acp_client.close()


app.router.lifespan_context = lifespan


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=9000)
