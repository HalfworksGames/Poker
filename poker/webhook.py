"""YouTrack webhook handler."""

import os
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from poker.acp.session_manager import acp_client, acp_session_manager

from .config import load_config, load_project_poker_config
from .persistence import enqueue_event
from .prompts import format_mention_prompt, format_assignment_prompt
from .roles import resolve_role_for_state
from .youtrack import fetch_issue_state, fetch_issue_assignee
from .queue import start_queue_worker


COMMENT_EVENTS = {"commentAdded", "commentUpdated"}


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


def register_webhook_routes(app: FastAPI) -> None:
    """Register the webhook endpoint on the given FastAPI app."""
    app.post("/webhook/youtrack")(handle_youtrack_webhook)
