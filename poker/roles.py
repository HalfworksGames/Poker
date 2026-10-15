import re

from .logging_config import get_logger

logger = get_logger("poker.roles")


def validate_agent_roles(poker_config: dict) -> dict[str, tuple[str, list[str]]]:
    """Validate that each agent login maps to exactly one role.

    Roles are dispatched by agent mention, not ticket state.

    Returns a mapping of {agent_login_lower: (role_name, skills)} on success.
    Logs a warning and returns an empty dict if any agent login is duplicated.
    """
    if not poker_config:
        return {}
    roles = poker_config.get("roles", {})
    agent_to_role: dict[str, tuple[str, list[str]]] = {}
    for role_name, role_data in roles.items():
        agent = role_data.get("agent", {})
        if isinstance(agent, dict):
            login = agent.get("login", "")
        else:
            login = str(agent or "")
        if not login:
            continue
        login_lower = login.lower()
        if login_lower in agent_to_role:
            prev_role = agent_to_role[login_lower][0]
            logger.error("Agent '%s' is assigned to both '%s' and '%s' — duplicate agent login rejected", login, prev_role, role_name)
            return {}  # reject entire config
        skills = role_data.get("skills", [])
        agent_to_role[login_lower] = (role_name, skills)
    return agent_to_role


def resolve_agent_role(poker_config: dict, agent_login: str) -> tuple[str, str, list[str]] | None:
    """Find the single role belonging to an agent by login.

    Roles are dispatched by agent mention, not ticket state. Returns
    (role_name, agent_login, skills) or None.
    """
    if not poker_config or not agent_login:
        return None
    roles = poker_config.get("roles", {})
    for role_name, role_data in roles.items():
        agent = role_data.get("agent", {})
        if isinstance(agent, dict):
            role_agent_login = agent.get("login", "").lower()
        else:
            role_agent_login = str(agent or "").lower()
        if role_agent_login == agent_login.lower():
            skills = role_data.get("skills", [])
            return (role_name, agent.get("login", ""), skills)
    return None
