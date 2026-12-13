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

_auth_disabled_warned = False

COMMENT_EVENTS = {"commentAdded", "commentUpdated"}
DEFAULT_WEBHOOK_HEADER = "X-YouTrack-Token"

# Backwards-compatible alias for test imports
WEBHOOK_SECRET_HEADER = DEFAULT_WEBHOOK_HEADER


def _verify_webhook_secret(
    project_config: dict | None,
    request: Request,
) -> tuple[bool, str]:
    """Verify a request against the project-local ``youtrack.auth`` config.

    Returns ``(ok, detail)``; *detail* explains a rejection and is only
    meaningful when *ok* is False.

    Three branches:

    - ``youtrack.auth`` absent, or the ``token`` key missing → rejected
      (401). Auth is mandatory: this server binds 0.0.0.0, so a silently
      open webhook would let anyone who can reach the port trigger agent
      runs.
    - ``token`` explicitly ``""`` → accepted, with a loud one-time warning.
      An empty token is the user's explicit "I'm ok with no auth" choice —
      it is deliberately distinct from an absent one.
    - non-empty ``token`` → constant-time compare against the header.
    """
    auth_config = (project_config or {}).get("youtrack", {}).get("auth")
    if not isinstance(auth_config, dict) or "token" not in auth_config:
        return False, (
            "Webhook auth is not configured — set youtrack.auth "
            "(header + token) in .poker.user.json"
        )

    token = auth_config["token"]

    if token == "":
        global _auth_disabled_warned
        if not _auth_disabled_warned:
            _auth_disabled_warned = True
            logger.warning(
                "Webhook auth is EXPLICITLY DISABLED (youtrack.auth.token is "
                "empty) — every request that can reach this server can "
                "trigger agent runs. Set youtrack.auth.token to enable "
                "authentication."
            )
        return True, ""

    if not isinstance(token, str):
        logger.warning("youtrack.auth.token is not a string — rejecting webhook request")
        return False, "Invalid or missing webhook secret"

    header = auth_config.get("header", DEFAULT_WEBHOOK_HEADER)
    request_header = request.headers.get(header, "")
    # Compare UTF-8 bytes: compare_digest(str, str) raises TypeError on
    # non-ASCII input (a user-configured non-ASCII secret, or malformed
    # raw-socket header bytes), which would 500 every webhook delivery.
    # Encoding never raises — both sides are str by construction here.
    if hmac.compare_digest(request_header.encode("utf-8"), token.encode("utf-8")):
        return True, ""
    return False, "Invalid or missing webhook secret"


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
    # PKR-67: guard the body before anything else touches it.  Both failure
    # modes below used to escape as unhandled exceptions (500) instead of a
    # 400 client error: ``request.json()`` raises on invalid JSON — and on
    # invalid UTF-8, since json.loads decodes bytes (both ValueError
    # subclasses) — and a syntactically valid but non-object body (array,
    # string, number, null) then crashes on ``payload.get(...)``.  The guard
    # sits above every field access, config lookup, auth check, and enqueue,
    # so a rejected body leaves no side effects.  Parsing deliberately stays
    # ahead of auth: the project-local auth config is resolved from the
    # project key inside the payload, so auth cannot run first.
    try:
        payload = await request.json()
    except ValueError as exc:
        # json.JSONDecodeError and UnicodeDecodeError are both ValueError.
        logger.warning("Rejecting webhook — malformed JSON body: %s", exc)
        raise HTTPException(status_code=400, detail="Malformed JSON body") from exc

    if not isinstance(payload, dict):
        logger.warning(
            "Rejecting webhook — payload is %s, expected a JSON object",
            type(payload).__name__,
        )
        raise HTTPException(
            status_code=400,
            detail="Webhook payload must be a JSON object",
        )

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
    auth_ok, auth_detail = _verify_webhook_secret(project_config, request)
    if not auth_ok:
        raise HTTPException(status_code=401, detail=auth_detail)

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

    # Collect one enqueue per (comment, mentioned agent) pair — every comment
    # in the payload is scanned, not just comments[0].  Enqueueing happens in
    # a second pass, only after the ACP dependencies resolved successfully
    # (PKR-66), so a dependency failure can never strand events in the queue.
    pending_enqueues: list[tuple[str, str, str | None, str]] = []
    # Each entry: (routing login (lowercase), prompt, comment id, display login)
    enqueue_errors: list[str] = []
    any_mentioned = False
    for comment in comments:
        comment_text = comment.get("text", "")
        author_login = comment.get("author", {}).get("login", "")
        author_name = comment.get("author", {}).get("fullName", "Unknown")
        # YouTrack comment entities carry a stable id ("$id" in the native
        # payload, "id" in normalized ones).  It keys queue dedupe (PKR-66);
        # comments without one are enqueued without dedupe — NULL never
        # collides in the unique index, so nothing gets dropped.
        comment_id = comment.get("$id") or comment.get("id")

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
            # Normalize the routing key to lowercase — the ACP client
            # registry is keyed by lowercase login (main.py lifespan).  The
            # original-case login is kept in the prompt for display.
            pending_enqueues.append((agent_login.lower(), prompt, comment_id, agent_login))

    queued_agents: list[dict] = []
    if pending_enqueues:
        # Resolve ACP dependencies BEFORE the first enqueue (PKR-66): if this
        # fails (e.g. session manager not initialised during startup), nothing
        # is stranded in the queue and YouTrack's retry starts from a clean
        # slate instead of enqueueing the same event twice.  Resolved once
        # per request and passed to the queue worker below.
        try:
            acp_session_manager = get_acp_dependencies()
        except Exception:
            logger.exception(
                "ACP dependencies unavailable — refusing to enqueue %d event(s) for %s; YouTrack will retry",
                len(pending_enqueues), issue_id,
            )
            return JSONResponse(status_code=500, content={
                "status": "error",
                "event": event,
                "issue": issue_id,
                "reason": "ACP dependencies unavailable — events were not queued",
            })

        for routing_login, prompt, comment_id, display_login in pending_enqueues:
            queue_id = await enqueue_event(
                project_id, issue_id, routing_login, prompt, "pending",
                comment_id=comment_id, event=event,
            )
            if queue_id < 0:
                # enqueue_event swallows DB errors and returns -1 — surface
                # the failure instead of logging "Enqueued event -1" and
                # dropping the event silently.
                logger.error(
                    "Failed to enqueue event for %s (%s/%s) — DB error; not dispatching",
                    display_login, issue_id, project_id,
                )
                enqueue_errors.append(display_login)
                continue
            if queue_id == 0:
                # Idempotent no-op: this exact delivery is already queued
                # (YouTrack retry / duplicate webhook).  Not an error — the
                # existing row will be processed; the worker is still kicked
                # below in case the first worker already exited.
                logger.info(
                    "Duplicate delivery for %s (%s/%s) — already queued; skipping",
                    display_login, issue_id, project_id,
                )
                queued_agents.append({"role": display_login, "queue_id": 0, "deduplicated": True})
                continue
            logger.info("Enqueued event %s for %s (project=%s, agent=%s)", queue_id, issue_id, project_id, display_login)
            queued_agents.append({"role": display_login, "queue_id": queue_id, "deduplicated": False})

    if queued_agents:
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
