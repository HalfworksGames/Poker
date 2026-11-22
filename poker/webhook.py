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
from .roles import resolve_agent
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


def _scan_mentions(comment_text: str, agent_logins: list[str]) -> list[str]:
    """Return the agent logins mentioned in *comment_text*, in order of first
    occurrence (earliest mention in the text wins; stable across restarts —
    set iteration order is not).

    Matching is case-insensitive with strict boundaries: the lookbehind
    rejects word/dot/hyphen neighbours (so an email local part does not
    dispatch), and the lookahead rejects word/hyphen neighbours (so
    ``@planner`` does not also dispatch on ``@planner-x``) while allowing
    sentence punctuation such as ``@alice.`` at end of sentence.
    """
    mentioned: list[str] = []
    seen: set[str] = set()
    if agent_logins:
        positions: list[tuple[int, str]] = []
        for login in agent_logins:
            match = re.search(
                rf'(?<![\w.-])@{re.escape(login)}(?![\w-])',
                comment_text,
                re.IGNORECASE,
            )
            if match:
                positions.append((match.start(), login))
        positions.sort(key=lambda item: (item[0], item[1]))
        for _, login in positions:
            lower = login.lower()
            if lower not in seen:
                seen.add(lower)
                mentioned.append(login)
    return mentioned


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
    if not _verify_webhook_secret(project_config, request):
        raise HTTPException(status_code=401, detail="Invalid or missing webhook secret")

    # Only comments are actionable — drop everything else silently
    if event not in COMMENT_EVENTS:
        logger.info("Dropping %s — not actionable", event)
        return JSONResponse(content={"status": "ignored", "event": event})

    comments = payload.get("comments", [])
    if not comments:
        return JSONResponse(content={"status": "ignored", "reason": "no comments", "event": event})

    # Collect all known agent logins from agents[] list
    agent_logins = set()
    for agent in project_config.get("agents", []):
        login = agent.get("login", "")
        if login:
            agent_logins.add(login.lower())
    agent_logins = list(agent_logins)

    # Dispatch one event per (comment, mentioned agent) pair — every comment
    # in the payload is scanned, not just comments[0].
    queued_agents = []
    enqueue_errors: list[str] = []
    any_mentioned = False
    for comment in comments:
        comment_text = comment.get("text", "")
        author_login = comment.get("author", {}).get("login", "")
        author_name = comment.get("author", {}).get("fullName", "Unknown")

        mentioned_logins = _scan_mentions(comment_text, agent_logins)
        if not mentioned_logins:
            continue
        any_mentioned = True

        for mentioned_login in mentioned_logins:
            # Skip if the mentioned agent is the comment author (loop prevention)
            if mentioned_login == author_login.lower():
                logger.info("Dropping %s — %s is the comment author", event, mentioned_login)
                continue

            agent_result = resolve_agent(project_config, mentioned_login)
            if not agent_result:
                continue
            agent_login, skills = agent_result
            prompt = format_mention_prompt(
                timestamp=timestamp,
                project_id=project_id,
                issue_id=issue_id,
                summary=summary,
                author_name=author_name,
                author_login=author_login,
                comment_text=comment_text,
                skills=skills,
                agent_login=agent_login,
            )
            queue_id = await enqueue_event(project_id, issue_id, agent_login, prompt, "pending")
            if queue_id < 0:
                # enqueue_event swallows DB errors and returns -1 — surface
                # the failure instead of logging "Enqueued event -1" and
                # dropping the event silently.
                logger.error(
                    "Failed to enqueue event for %s (%s/%s) — DB error; not dispatching",
                    agent_login, issue_id, project_id,
                )
                enqueue_errors.append(agent_login)
                continue
            logger.info("Enqueued event %s for %s (project=%s, agent=%s)", queue_id, issue_id, project_id, agent_login)
            queued_agents.append({"role": agent_login, "queue_id": queue_id})

    if queued_agents:
        # Resolve ACP dependencies via DI and pass them to the queue worker.
        acp_session_manager = get_acp_dependencies()
        asyncio.create_task(start_queue_worker(project_id, acp_session_manager=acp_session_manager))

    if queued_agents:
        status, reason = "queued", None
    elif enqueue_errors:
        # Nothing was persisted. Return 500 so YouTrack retries the webhook;
        # answering 200 here would drop the event silently.
        return JSONResponse(status_code=500, content={
            "status": "error",
            "event": event,
            "issue": issue_id,
            "reason": "enqueue failed (DB error) — event was not queued",
            "errors": enqueue_errors,
        })
    elif any_mentioned:
        status, reason = "ignored", "all mentioned agents are the comment author"
    else:
        status, reason = "ignored", "no agent mentioned"

    return JSONResponse(content={
        "status": status,
        "event": event,
        "issue": issue_id,
        "roles": queued_agents,
        "reason": reason,
        "errors": enqueue_errors or None,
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
