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
