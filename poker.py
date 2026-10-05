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


async def fetch_issue_assignee(issue_id: str, config: dict) -> str | None:
    """Queries YouTrack REST API to fetch the current Assignee login of an issue."""
    yt_config = config.get("youtrack", {})
    base_url = yt_config.get("base_url")
    token = yt_config.get("token")
    if not base_url or not token:
        print("[WARN] YouTrack base_url or token missing from config; cannot query assignee")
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
                print(f"[WARN] Failed to fetch issue assignee from YouTrack (HTTP {resp.status_code}): {resp.text}")
                return None
            data = resp.json()
            for field in data.get("customFields", []):
                if field.get("name") == "Assignee":
                    return (field.get("value") or {}).get("name")
    except Exception as e:
        print(f"[ERROR] Exception while fetching issue assignee from YouTrack: {e}")
        return None


# ---------------------------------------------------------------------------
# On-Demand Project Poker Config (.poker.json)
# ---------------------------------------------------------------------------

_POKER_CONFIG_CACHE: dict[str, tuple[float, dict]] = {}
MAX_CONFIG_CACHE_SIZE = 64


def load_project_poker_config(project_path: str) -> dict | None:
    """Loads <project_path>/.poker.json on demand with mtime-based in-memory caching."""
    config_file = Path(project_path) / ".poker.json"
    if not config_file.exists():
        return None

    try:
        mtime = config_file.stat().st_mtime
        if project_path in _POKER_CONFIG_CACHE:
            cached_mtime, cached_config = _POKER_CONFIG_CACHE[project_path]
            if cached_mtime == mtime:
                return cached_config

        with open(config_file, "r") as f:
            config = json.load(f)

        if len(_POKER_CONFIG_CACHE) >= MAX_CONFIG_CACHE_SIZE:
            oldest_key = next(iter(_POKER_CONFIG_CACHE))
            _POKER_CONFIG_CACHE.pop(oldest_key, None)

        _POKER_CONFIG_CACHE[project_path] = (mtime, config)
        return config
    except Exception as e:
        print(f"[ERROR] Failed to load .poker.json from '{project_path}': {e}")
        return None


def resolve_role_for_state(poker_config: dict, state: str | None) -> tuple[str, list[str]] | None:
    """Matches ticket state against roles defined in .poker.json.

    Returns (role_name, skills_list) if a matching role is found, otherwise None.
    """
    if not poker_config or not state:
        return None

    normalized_state = state.strip().lower()
    roles = poker_config.get("roles", {})
    for role_name, role_data in roles.items():
        handled_states = role_data.get("states", [])
        if any(s.strip().lower() == normalized_state for s in handled_states):
            skills = role_data.get("skills", [])
            return role_name, skills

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
    skills: list[str] | None = None,
) -> str:
    state_display = state or "Unknown"
    skills_section = ""
    if skills:
        skills_lines = "\n".join(f"- {s}" for s in skills)
        skills_section = f"---\n\nSuggested Skills (if available):\n{skills_lines}\n\n"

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
        f"{skills_section}"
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
    skills: list[str] | None = None,
) -> str:
    state_display = state or "Unknown"
    skills_section = ""
    if skills:
        skills_lines = "\n".join(f"- {s}" for s in skills)
        skills_section = f"---\n\nSuggested Skills (if available):\n{skills_lines}\n\n"

    return (
        f"[AUTOMATED YOUTRACK NOTIFICATION]\n\n"
        f"Timestamp: {timestamp}\n"
        f"Project:   {project_id}\n"
        f"Issue:     {issue_id} — \"{summary}\"\n"
        f"State:     {state_display}\n"
        f"Event:     issueUpdated\n"
        f"Author:    {assigned_by_name} (@{assigned_by_login})\n\n"
        f"> A new issue has been assigned to you. Please review and act accordingly.\n\n"
        f"{skills_section}"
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

    print(f"--- PROMPT ---\n{prompt}\n--------------")
    # Execute agent asynchronously with cwd set to project directory
    #process = await asyncio.create_subprocess_exec(
    #    *cmd,
    #    cwd=project_path,
    #    stdout=asyncio.subprocess.PIPE,
    #    stderr=asyncio.subprocess.PIPE
    #)
    #
    #stdout, stderr = await process.communicate()
    #
    #if process.returncode == 0:
    #    print(f"[SUCCESS] Agent finished task for {issue_id}")
    #else:
    #    print(f"[ERROR] Agent failed on {issue_id}:\n{stderr.decode()}")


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

    return JSONResponse(
        content={
            "status": "accepted",
            "event": event,
            "issue": issue_id,
            "state": state,
            "role": role_name,
            "skills": skills,
            "project_path": project_path,
        },
        background=BackgroundTask(run_agent, command_template, project_path, issue_id, prompt)
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=9000)
