"""YouTrack webhook handler."""

import asyncio
import hmac
import os
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .config import get_config, load_project_poker_config
from .logging_config import get_logger
from .persistence import enqueue_event
from .prompts import format_mention_prompt
from .roles import resolve_agent_role
from .queue import start_queue_worker

if TYPE_CHECKING:
    from .acp.client import ACPClient
    from .acp.session_manager import SessionManager

logger = get_logger("poker.webhook")

_secret_warning_logged = False

COMMENT_EVENTS = {"commentAdded", "commentUpdated"}
WEBHOOK_SECRET_HEADER = "X-Webhook-Secret"


def _verify_webhook_secret(secret: str) -> bool:
    """Verify a secret token against the configured webhook secret using constant-time comparison."""
    config_secret = get_config().get("webhook", {}).get("secret", "")
    if not config_secret:
        global _secret_warning_logged
        if not _secret_warning_logged:
            _secret_warning_logged = True
            logger.warning("Webhook secret not configured — skipping authentication")
        return True
    return hmac.compare_digest(secret, config_secret)


async def handle_youtrack_webhook(request: Request):
    # Authenticate the request
    raw_secret = request.headers.get(WEBHOOK_SECRET_HEADER, "")
    if not _verify_webhook_secret(raw_secret):
        raise HTTPException(status_code=401, detail="Invalid or missing webhook secret")

    payload = await request.json()

    event      = payload.get("event")
    issue_id   = payload.get("id")
    summary    = payload.get("summary", "")
    project_id = payload.get("project", {}).get("key")
    timestamp  = payload.get("timestamp") or datetime.now(timezone.utc).isoformat()

    if not event or not issue_id or not project_id:
        raise HTTPException(status_code=400, detail="Missing required webhook fields (event, id, project.key)")

    config       = get_config()
    agent_config = config.get("agent", {})
    agent_login = agent_config.get("login", "")
    agent_mention = agent_config.get("mention", f"@{agent_login}")
    project_map  = config.get("projects", {})

    # Resolve project path early
    project_path = project_map.get(project_id)
    if not project_path or not os.path.exists(project_path):
        logger.warning("No directory mapping found for project '%s'", project_id)
        raise HTTPException(status_code=404, detail=f"Project path for '{project_id}' not found")

    # Only comments are actionable — drop everything else silently
    if event not in COMMENT_EVENTS:
        logger.info("Dropping %s — not actionable", event)
        return JSONResponse(content={"status": "ignored", "event": event})

    comments = payload.get("comments", [])
    if not comments:
        return JSONResponse(content={"status": "ignored", "reason": "no comments", "event": event})

    comment      = comments[0]
    comment_text = comment.get("text", "")
    author_login = comment.get("author", {}).get("login", "")
    author_name  = comment.get("author", {}).get("fullName", "Unknown")

    # Load merged project config (includes roles, youtrack from .poker.user.json)
    poker_config = load_project_poker_config(project_path)
    if not poker_config:
        logger.warning("Dropping %s — .poker.json not found in '%s'", event, project_path)
        return JSONResponse(content={"status": "ignored", "reason": "no .poker.json in project", "event": event, "issue": issue_id})

    # Collect all known agent logins from roles
    roles = poker_config.get("roles", {})
    agent_logins = set()
    for role_data in roles.values():
        agent = role_data.get("agent", {})
        if isinstance(agent, dict):
            login = agent.get("login", "")
        else:
            login = str(agent or "")
        if login:
            agent_logins.add(login.lower())
    agent_logins = list(agent_logins)

    # Scan for @<agent_login> mentions (case-insensitive word-boundary match)
    mentioned_logins = set()
    if agent_logins:
        for login in agent_logins:
            if re.search(rf'@{re.escape(login)}\b', comment_text, re.IGNORECASE):
                mentioned_logins.add(login)

    if not mentioned_logins:
        return JSONResponse(content={"status": "ignored", "reason": "no agent mentioned", "event": event})

    # Dispatch one event per mentioned agent (excluding the comment author)
    queued_roles = []
    for mentioned_login in mentioned_logins:
        # Skip if the mentioned agent is the comment author (loop prevention)
        if mentioned_login == author_login.lower():
            logger.info("Dropping %s — %s is the comment author", event, mentioned_login)
            continue

        role_result = resolve_agent_role(poker_config, mentioned_login)
        if role_result:
            role_name, role_agent_login, skills = role_result
            prompt = format_mention_prompt(
                timestamp=timestamp,
                project_id=project_id,
                issue_id=issue_id,
                summary=summary,
                author_name=author_name,
                author_login=author_login,
                comment_text=comment_text,
                skills=skills,
                role_name=role_name,
            )
            queue_id = await enqueue_event(project_id, issue_id, role_name, prompt, "pending")
            logger.info("Enqueued event %s for %s (project=%s, role=%s)", queue_id, issue_id, project_id, role_name)
            queued_roles.append({"role": role_name, "queue_id": queue_id})

    if queued_roles:
        # Resolve ACP dependencies via DI and pass them to the queue worker.
        acp_client, acp_session_manager = get_acp_dependencies()
        asyncio.create_task(start_queue_worker(project_id, acp_client, acp_session_manager))

    return JSONResponse(content={
        "status": "queued" if queued_roles else "ignored",
        "event": event,
        "issue": issue_id,
        "roles": queued_roles,
        "reason": "all mentioned agents are the comment author" if not queued_roles else None,
        "project_path": project_path,
    })


def get_acp_dependencies() -> tuple["ACPClient", "SessionManager"]:
    """FastAPI dependency that resolves ACP client and session manager.

    Imported lazily inside ``handle_youtrack_webhook`` to avoid circular
    imports (main.py → webhook.py → main.py).
    """
    from .main import get_acp_from_app_state

    return get_acp_from_app_state()


def register_webhook_routes(app: FastAPI) -> None:
    """Register the webhook endpoint on the given FastAPI app."""
    app.post("/webhook/youtrack")(handle_youtrack_webhook)
