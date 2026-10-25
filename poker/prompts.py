def format_mention_prompt(
    timestamp: str,
    project_id: str,
    issue_id: str,
    summary: str,
    author_name: str,
    author_login: str,
    comment_text: str,
    skills: list[str] | None = None,
    agent_login: str | None = None,
) -> str:
    agent_display = agent_login or "N/A"
    skills_section = ""
    if skills:
        skills_lines = "\n".join(f"- {s}" for s in skills)
        skills_section = f"Suggested Skills (if available):\n{skills_lines}"

    quoted_text = "> " + "\n> ".join(comment_text.splitlines())
    return (
        f"You were mentioned in a YouTrack comment.\n"
        f"Respond by posting a comment on the ticket.\n"
        f"The user is not monitoring this conversation.\n\n"
        f"User @{author_login} wrote:\n"
        f"{quoted_text}\n\n"
        f"<metadata>\n"
        f"Timestamp:   {timestamp}\n"
        f"Project:     {project_id}\n"
        f"Issue:       {issue_id} — \"{summary}\"\n"
        f"Agent (you): {agent_display}\n"
        f"Author:      {author_name} (@{author_login})\n\n"
        f"{skills_section}\n"
        f"</metadata>"
    )
