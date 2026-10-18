"""YouTrack webhook handler."""

import asyncio
import hmac
import os
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .config import get_config, load_project_poker_config
from .logging_config import get_logger
from .persistence import enqueue_event
from .prompts import format_mention_prompt
from .roles import resolve_agent_role
from .queue import start_queue_worker

if TYPE_CHECKING:
    from .acp.session_manager import SessionManager

logger = get_logger("poker.webhook")

_secret_warning_logged = False

COMMENT_EVENTS = {"commentAdded", "commentUpdated"}
DEFAULT_WEBHOOK_HEADER = "X-YouTrack-Token"

# Backwards-compatible alias for test imports
WEBHOOK_SECRET_HEADER = DEFAULT_WEBHOOK_HEADER


def _verify_webhook_secret(
    raw_secret: str,
    project_config: dict | None,
    request: Request,
) -> bool:
    """Verify a secret token against the project-local ``youtrack.auth`` config."""
    auth_config = (project_config or {}).get("youtrack", {}).get("auth") or {}
    header = auth_config.get("header", DEFAULT_WEBHOOK_HEADER)
    token = auth_config.get("token", "")

    if not token:
        global _secret_warning_logged
        if not _secret_warning_logged:
            _secret_warning_logged = True
            logger.warning(
                "Webhook auth not configured — skipping authentication "
                "(set youtrack.auth in .poker.user.json)",
            )
        return True

    request_header = request.headers.get(header, "")
    return hmac.compare_digest(request_header, token)


async def handle_youtrack_webhook(request: Request):
    payload = await request.json()

    event      = payload.get("event")
    issue_id   = payload.get("id")
    summary    = payload.get("summary", "")
    project_id = payload.get("project", {}).get("key")
    timestamp  = payload.get("timestamp") or datetime.now(timezone.utc).isoformat()

    if not event or not issue_id or not project_id:
        raise HTTPException(status_code=400, detail="Missing required webhook fields (event, id, project.key)")

    app_config = get_config()
    agent_config = app_config.get("agent", {})
    agent_login = agent_config.get("login", "")
    agent_mention = agent_config.get("mention", f"@{agent_login}")
    project_map  = app_config.get("projects", {})

    # Resolve project path early
    project_path = project_map.get(project_id)
    if not project_path or not os.path.exists(project_path):
        logger.warning("No directory mapping found for project '%s'", project_id)
        raise HTTPException(status_code=404, detail=f"Project path for '{project_id}' not found")

    # Load project config before verifying webhook secret
    project_config = load_project_poker_config(project_path)
    if not project_config:
        logger.warning("Dropping %s — .poker.json not found in '%s'", event, project_path)
        raise HTTPException(
            status_code=400,
            detail=f"Project '{project_id}' missing .poker.json in '{project_path}'",
        )

    # Authenticate the request against project-local youtrack.auth
    raw_secret = request.headers.get(DEFAULT_WEBHOOK_HEADER, "")
    if not _verify_webhook_secret(raw_secret, project_config, request):
        raise HTTPException(status_code=401, detail="Invalid or missing webhook secret")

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

    # Collect all known agent logins from roles
    roles = project_config.get("roles", {})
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
    # Use list + seen set to preserve mention order (first occurrence wins)
    mentioned_logins: list[str] = []
    seen_logins: set[str] = set()
    if agent_logins:
        for login in agent_logins:
            if re.search(rf'@{re.escape(login)}\b', comment_text, re.IGNORECASE):
                lower = login.lower()
                if lower not in seen_logins:
                    seen_logins.add(lower)
                    mentioned_logins.append(login)

    if not mentioned_logins:
        return JSONResponse(content={"status": "ignored", "reason": "no agent mentioned", "event": event})

    # Dispatch one event per mentioned agent (excluding the comment author)
    queued_roles = []
    for mentioned_login in mentioned_logins:
        # Skip if the mentioned agent is the comment author (loop prevention)
        if mentioned_login == author_login.lower():
            logger.info("Dropping %s — %s is the comment author", event, mentioned_login)
            continue

        role_result = resolve_agent_role(project_config, mentioned_login)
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
        acp_session_manager = get_acp_dependencies()
        asyncio.create_task(start_queue_worker(project_id, acp_session_manager=acp_session_manager))

    return JSONResponse(content={
        "status": "queued" if queued_roles else "ignored",
        "event": event,
        "issue": issue_id,
        "roles": queued_roles,
        "reason": "all mentioned agents are the comment author" if not queued_roles else None,
        "project_path": project_path,
    })


def get_acp_dependencies() -> "SessionManager":
    """FastAPI dependency that resolves the ACP session manager.

    Imported lazily inside ``handle_youtrack_webhook`` to avoid circular
    imports (main.py → webhook.py → main.py).
    """
    from .main import get_acp_from_app_state

    return get_acp_from_app_state()


def register_webhook_routes(app: FastAPI) -> None:
    """Register the webhook endpoint on the given FastAPI app."""
    app.post("/webhook/youtrack")(handle_youtrack_webhook)
