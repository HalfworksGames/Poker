import asyncio
import json
import os
from pathlib import Path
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
# Prompt formatters
# ---------------------------------------------------------------------------

def format_mention_prompt(event: str, issue_id: str, summary: str, author: str, comment_text: str) -> str:
    return (
        f"[AUTOMATED YOUTRACK NOTIFICATION]\n"
        f"Event:  {event}\n"
        f"Issue:  {issue_id} — \"{summary}\"\n"
        f"\n"
        f"User {author} mentioned you in a comment:\n"
        f"\n"
        f"> {comment_text}\n"
        f"\n---\n"
        f"System Reminder: The user is not actively monitoring this conversation. Post a comment on the issue if a response is required."
    )


def format_assignment_prompt(issue_id: str, summary: str, assigned_by: str) -> str:
    return (
        f"[AUTOMATED YOUTRACK NOTIFICATION]\n"
        f"Event:       issueUpdated\n"
        f"Issue:       {issue_id} — \"{summary}\"\n"
        f"Assigned by: {assigned_by}\n"
        f"\n"
        f"A new issue has been assigned to you. Please review and act accordingly.\n"
        f"\n---\n"
        f"System Reminder: The user is not actively monitoring this conversation. Post a comment on the issue if a response is required."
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

    if not event or not issue_id or not project_id:
        raise HTTPException(status_code=400, detail="Missing required webhook fields (event, id, project.key)")

    config           = load_config()
    agent_login      = config.get("agent_login", "")
    agent_mention    = config.get("agent_mention", f"@{agent_login}")
    command_template = config.get("command", ["kimi", "-p", "{prompt}"])
    project_map      = config.get("projects", {})

    prompt = None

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

        prompt = format_mention_prompt(event, issue_id, summary, f"@{author_login} ({author_name})", comment_text)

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

        assigned_by = payload.get("updatedBy", {}).get("fullName", "Unknown")
        prompt = format_assignment_prompt(issue_id, summary, assigned_by)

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
        content={"status": "accepted", "event": event, "issue": issue_id, "project_path": project_path},
        background=BackgroundTask(run_agent, command_template, project_path, issue_id, prompt)
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=9000)
