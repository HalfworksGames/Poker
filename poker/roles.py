from .logging_config import get_logger

logger = get_logger("poker.roles")


def validate_agents(poker_config: dict) -> dict[str, tuple[str, list[str]]] | None:
    """Validate that each agent login is unique.

    Returns a mapping of {agent_login_lower: (login, skills)} on success,
    ``None`` if any agent login is duplicated (reject the entire config),
    or an empty dict when no agents are defined.
    """
    if not poker_config:
        return {}
    agents = poker_config.get("agents", [])
    if not agents:
        return {}
    agent_map: dict[str, tuple[str, list[str]]] = {}
    for agent in agents:
        login = agent.get("login", "")
        if not login:
            continue
        login_lower = login.lower()
        if login_lower in agent_map:
            logger.error("Duplicate agent login '%s' — rejecting config", login)
            return None  # reject entire config
        skills = agent.get("skills", [])
        agent_map[login_lower] = (login, skills)
    return agent_map


def resolve_agent(poker_config: dict, agent_login: str) -> tuple[str, list[str]] | None:
    """Find an agent by login and return (login, skills).

    Returns ``(login, skills)`` or ``None`` if not found.
    """
    if not poker_config or not agent_login:
        return None
    agents = poker_config.get("agents", [])
    if not agents:
        return None
    for agent in agents:
        login = agent.get("login", "")
        if login.lower() == agent_login.lower():
            skills = agent.get("skills", [])
            return (login, skills)
    return None
