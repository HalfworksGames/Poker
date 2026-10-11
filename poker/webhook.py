"""YouTrack webhook handler."""

import asyncio
import os
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from poker.acp.session_manager import acp_client, acp_session_manager

from .config import load_config, load_project_poker_config
from .persistence import enqueue_event
from .prompts import format_mention_prompt
from .roles import resolve_role_for_state, resolve_role_mention_in_text
from .youtrack import fetch_issue_state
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

    # Only comments are actionable — drop everything else silently
    if event not in COMMENT_EVENTS:
        print(f"[FILTER] Dropping {event} — not actionable")
        return JSONResponse(content={"status": "ignored", "event": event})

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

    # On-demand .poker.json role resolution
    poker_config = load_project_poker_config(project_path)
    if not poker_config:
        print(f"[FILTER] Dropping {event} — .poker.json not found in '{project_path}'")
        return JSONResponse(content={"status": "ignored", "reason": "no .poker.json in project", "event": event, "issue": issue_id})

    # 1. Try role mention first (e.g. @reviewer)
    role_match = resolve_role_mention_in_text(poker_config, comment_text)

    if role_match:
        role_name, skills, routing_state = role_match
        print(f"[ROLE] Role mention '{role_name}' resolved to state '{routing_state}'")
        state = routing_state
        role_mentioned = role_name
    else:
        # 2. Fall back to account mention → use ticket's current state
        if agent_mention.lower() not in comment_text.lower():
            print(f"[FILTER] Dropping {event} — agent not mentioned")
            return JSONResponse(content={"status": "ignored", "reason": "agent not mentioned", "event": event})

        state = await fetch_issue_state(issue_id, config)
        print(f"[YOUTRACK] Resolved State for {issue_id}: '{state}'")
        role_mentioned = None

        if not state:
            print(f"[FILTER] Dropping {event} — could not resolve state for {issue_id}")
            return JSONResponse(content={"status": "ignored", "reason": "unresolved state", "event": event, "issue": issue_id})

    # Resolve role for the determined state
    matched_role = resolve_role_for_state(poker_config, state)
    if not matched_role:
        print(f"[FILTER] Dropping {event} — state '{state}' has no responsible role in .poker.json")
        return JSONResponse(content={"status": "ignored", "reason": f"unhandled state '{state}'", "event": event, "issue": issue_id, "state": state})

    role_name, skills = matched_role
    print(f"[ROLE] Matched role '{role_name}' with skills {skills} for state '{state}'")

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
        role_mentioned=role_mentioned,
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
