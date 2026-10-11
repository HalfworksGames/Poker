import re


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


def resolve_role_by_name(poker_config: dict, role_name: str) -> tuple[str, list[str], str] | None:
    """Look up a role by name. Returns (role_name, skills, state) or None.

    Since each role maps to exactly one state, returns that state too.
    """
    if not poker_config:
        return None

    roles = poker_config.get("roles", {})
    for name, role_data in roles.items():
        if name.strip().lower() == role_name.strip().lower():
            skills = role_data.get("skills", [])
            states = role_data.get("states", [])
            # Each role maps to exactly one state
            state = states[0] if states else None
            return name, skills, state

    return None


def resolve_role_mention_in_text(poker_config: dict, text: str) -> tuple[str, list[str], str] | None:
    """Scan text for @<rolename> mentions (case-insensitive word-boundary match).

    Returns (role_name, skills, state) for the first match, or None.
    """
    if not poker_config:
        return None

    roles = poker_config.get("roles", {})
    role_names = list(roles.keys())
    if not role_names:
        return None

    # Build regex: @<rolename> preceded by whitespace/start and followed by whitespace/punctuation/end
    escaped = [re.escape(r) for r in role_names]
    pattern = re.compile(r"(?<=\s|^)@(" + "|".join(escaped) + r")(?=\s|$|[^\w])", re.IGNORECASE)

    match = pattern.search(text)
    if match:
        return resolve_role_by_name(poker_config, match.group(1))

    return None
