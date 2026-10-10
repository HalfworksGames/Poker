import asyncio
import os
from datetime import datetime, timezone
from typing import Literal
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

# ---------------------------------------------------------------------------
# Phase 1: Imports from extracted modules
# ---------------------------------------------------------------------------

from poker.persistence import (
    DB_PATH, _db_lock, _ensure_db, init_db,
    get_or_create_session, get_existing_session, update_session_active,
    enqueue_event, dequeue_next_event, update_queue_status, get_pending_count,
    _lookup_session_id,
)
from poker.locks import _get_lock_manager, ProjectLockManager
from poker.config import load_config, load_project_poker_config, CONFIG_PATH
from poker.youtrack import fetch_issue_state, fetch_issue_assignee
from poker.prompts import format_mention_prompt, format_assignment_prompt
from poker.roles import resolve_role_for_state
from poker.acp import session_manager, init_acp

# ---------------------------------------------------------------------------
# Project Lock Manager & Queue Worker
# ---------------------------------------------------------------------------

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
app = FastAPI()
COMMENT_EVENTS = {"commentAdded", "commentUpdated"}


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
    if not session_manager.acp_client or not session_manager.acp_session_manager:
        raise RuntimeError("ACP client not initialised — call init_acp() first")

    # Get or create an ACP session for this (project, ticket, state) tuple.
    acp_session_id = await session_manager.acp_session_manager.get_or_create_acp_session(
        project_id, ticket_id, state, session_manager.acp_client,
    )
    client = session_manager.acp_session_manager.get_active_client(acp_session_id) or session_manager.acp_client

    print(f"--- PROMPT (ACP session {acp_session_id}) ---\n{prompt}\n------------------------------------------------")

    # Register this session as active while the agent runs.
    session_manager.acp_session_manager.register_active(acp_session_id, client)

    try:
        await client.send_prompt(prompt)
    finally:
        update_session_active(project_id, ticket_id, state, acp_session_id)
        session_manager.acp_session_manager.unregister_active(acp_session_id)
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
    if session_manager.acp_client:
        await session_manager.acp_client.close()


app.router.lifespan_context = lifespan


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=9000)
