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
    role_mentioned: str | None = None,
) -> str:
    state_display = state or "Unknown"
    role_display = f"@{role_mentioned}" if role_mentioned else "N/A"
    skills_section = ""
    if skills:
        skills_lines = "\n".join(f"- {s}" for s in skills)
        skills_section = f"Suggested Skills (if available):\n{skills_lines}\n\n"

    return (
        f"[AUTOMATED YOUTRACK NOTIFICATION]\n\n"
        f"Timestamp: {timestamp}\n"
        f"Project:   {project_id}\n"
        f"Issue:     {issue_id} — \"{summary}\"\n"
        f"State:     {state_display}\n"
        f"Role:      {role_display}\n"
        f"Event:     {event}\n"
        f"Author:    {author_name} (@{author_login})\n\n"
        f"---\n\n"
        f"> {comment_text}\n\n"
        f"---\n\n"
        f"{skills_section}"
        f"System Reminder:\n"
        f"This is an automated notification.\n"
        f"The user is not actively monitoring this conversation.\n"
        f"Leave a comment on the relevant issue if a response or status update is required."
    )
