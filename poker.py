import asyncio
import json
import os
from pathlib import Path
from datetime import datetime, timezone
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask

app = FastAPI()

CONFIG_PATH    = Path("config.json")
COMMENT_EVENTS = {"commentAdded", "commentUpdated"}


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    with open(CONFIG_PATH, "r") as f:
        return json.load(f)



# ---------------------------------------------------------------------------
# YouTrack REST API Client
# ---------------------------------------------------------------------------

async def fetch_issue_state(issue_id: str, config: dict) -> str | None:
    """Queries YouTrack REST API to fetch the current State of an issue."""
    yt_config = config.get("youtrack", {})
    base_url = yt_config.get("base_url")
    token = yt_config.get("token")
    if not base_url or not token:
        print("[WARN] YouTrack base_url or token missing from config; cannot query issue state")
        return None

    url = f"{base_url.rstrip('/')}/api/issues/{issue_id}?fields=customFields(name,value(name))"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                print(f"[WARN] Failed to fetch issue state from YouTrack (HTTP {resp.status_code}): {resp.text}")
                return None
            data = resp.json()
            for field in data.get("customFields", []):
                if field.get("name") == "State":
                    return (field.get("value") or {}).get("name")
    except Exception as e:
        print(f"[ERROR] Exception while fetching issue state from YouTrack: {e}")
        return None

    return None


# ---------------------------------------------------------------------------
# Prompt formatters
# ---------------------------------------------------------------------------

def format_mention_prompt(
    timestamp: str,
    project_id: str,
    issue_id: str,
    summary: str,
    state: str | None,
    event: str,
    author_name: str,
    author_login: str,
    comment_text: str,
) -> str:
    state_display = state or "Unknown"
    return (
        f"[AUTOMATED YOUTRACK NOTIFICATION]\n\n"
        f"Timestamp: {timestamp}\n"
        f"Project:   {project_id}\n"
        f"Issue:     {issue_id} — \"{summary}\"\n"
        f"State:     {state_display}\n"
        f"Event:     {event}\n"
        f"Author:    {author_name} (@{author_login})\n\n"
        f"User @{author_login} mentioned you in a comment:\n\n"
        f"> {comment_text}\n\n"
        f"---\n\n"
        f"System Reminder:\n"
        f"This is an automated notification.\n"
        f"The user is not actively monitoring this conversation.\n"
        f"Leave a comment on the relevant issue if a response or status update is required."
    )


def format_assignment_prompt(
    timestamp: str,
    project_id: str,
    issue_id: str,
    summary: str,
    state: str | None,
    assigned_by_name: str,
    assigned_by_login: str,
) -> str:
    state_display = state or "Unknown"
    return (
        f"[AUTOMATED YOUTRACK NOTIFICATION]\n\n"
        f"Timestamp: {timestamp}\n"
        f"Project:   {project_id}\n"
        f"Issue:     {issue_id} — \"{summary}\"\n"
        f"State:     {state_display}\n"
        f"Event:     issueUpdated\n"
        f"Author:    {assigned_by_name} (@{assigned_by_login})\n\n"
        f"A new issue has been assigned to you. Please review and act accordingly.\n\n"
        f"---\n\n"
        f"System Reminder:\n"
        f"This is an automated notification.\n"
        f"The user is not actively monitoring this conversation.\n"
        f"Leave a comment on the relevant issue if a response or status update is required."
    )


# ---------------------------------------------------------------------------
# Background task
# ---------------------------------------------------------------------------

async def run_agent(command_template: list[str], project_path: str, issue_id: str, prompt: str):
    """Executes the agent CLI in the target project directory without blocking HTTP response."""
    # Build actual command line
    cmd = []
    has_prompt_placeholder = False
    for arg in command_template:
        if "{prompt}" in arg:
            cmd.append(arg.replace("{prompt}", prompt))
            has_prompt_placeholder = True
        else:
            cmd.append(arg)
    if not has_prompt_placeholder:
        cmd.append(prompt)

    # Execute agent asynchronously with cwd set to project directory
    process = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=project_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )
    
    stdout, stderr = await process.communicate()
    
    if process.returncode == 0:
        print(f"[SUCCESS] Agent finished task for {issue_id}")
    else:
        print(f"[ERROR] Agent failed on {issue_id}:\n{stderr.decode()}")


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

    config           = load_config()
    agent_login      = config.get("agent_login", "")
    agent_mention    = config.get("agent_mention", f"@{agent_login}")
    command_template = config.get("command", ["kimi", "-p", "{prompt}"])
    project_map      = config.get("projects", {})

    prompt = None
    state = None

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
        )

    elif event == "issueUpdated":
        updated_by_login = payload.get("updatedBy", {}).get("login", "")
        changed_fields   = payload.get("changedFields", [])

        if updated_by_login == agent_login:
            print(f"[FILTER] Dropping issueUpdated — triggered by agent")
            return JSONResponse(content={"status": "ignored", "reason": "agent-authored", "event": event})

        # Only act on an Assignee change where the new assignee is the agent
        assignee_change = next(
            (f for f in changed_fields
             if f.get("name") == "Assignee"
             and (f.get("value") or {}).get("login") == agent_login),
            None
        )

        if not assignee_change:
            print(f"[FILTER] Dropping issueUpdated — no relevant field change")
            return JSONResponse(content={"status": "ignored", "reason": "no relevant field change", "event": event})

        # Resolve state from changedFields if present, otherwise fetch from YouTrack API
        state = next(
            ((f.get("value") or {}).get("name") for f in changed_fields if f.get("name") == "State"),
            None
        )
        if state is None:
            state = await fetch_issue_state(issue_id, config)
        print(f"[YOUTRACK] Resolved State for {issue_id}: '{state}'")

        assigned_by_login = payload.get("updatedBy", {}).get("login", "unknown")
        assigned_by_name  = payload.get("updatedBy", {}).get("fullName", "Unknown")

        prompt = format_assignment_prompt(
            timestamp=timestamp,
            project_id=project_id,
            issue_id=issue_id,
            summary=summary,
            state=state,
            assigned_by_name=assigned_by_name,
            assigned_by_login=assigned_by_login,
        )

    else:
        # commentDeleted, issueCreated, and anything unrecognised — silently ignore
        print(f"[FILTER] Dropping {event} — not actionable")
        return JSONResponse(content={"status": "ignored", "event": event})

    # Resolve project path
    project_path = project_map.get(project_id)
    if not project_path or not os.path.exists(project_path):
        print(f"[WARN] No directory mapping found for project '{project_id}'")
        raise HTTPException(status_code=404, detail=f"Project path for '{project_id}' not found")

    return JSONResponse(
        content={
            "status": "accepted",
            "event": event,
            "issue": issue_id,
            "state": state,
            "project_path": project_path,
        },
        background=BackgroundTask(run_agent, command_template, project_path, issue_id, prompt)
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=9000)
