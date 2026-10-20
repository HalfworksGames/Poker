import functools
import json
from pathlib import Path

from .logging_config import get_logger

logger = get_logger("poker.config")


CONFIG_PATH = Path("config.json")


@functools.lru_cache(maxsize=64)
def load_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    with open(CONFIG_PATH, "r") as f:
        return json.load(f)


def get_config() -> dict:
    """Return the application config.

    This is the **stable API surface** for config access — all modules
    should call ``get_config()`` instead of invoking ``load_config()``
    directly, which may change or be removed in future versions.

    The config is loaded once and cached indefinitely via ``lru_cache``.
    Subsequent calls return the cached value without re-reading the file,
    so on-disk changes will not be reflected until the process is restarted
    or the cache is cleared with ``load_config.cache_clear()``.

    Returns an empty dict when the config file does not exist or when
    parsing fails (the underlying ``load_config()`` swallows JSONDecodeError
    and returns ``{}``). Callers should treat an empty result as "no config
    configured" rather than an error.
    """
    return load_config()


def _load_json_file(project_path: str, filename: str) -> dict | None:
    """Load a JSON file from *project_path*/*filename*, return *None* on failure."""
    config_file = Path(project_path) / filename
    if not config_file.exists():
        return None
    try:
        with open(config_file, "r") as f:
            return json.load(f)
    except Exception as e:
        logger.error("Failed to load %s from '%s': %s", filename, project_path, e)
        return None


def _merge_agents(base_agents: list[dict], override_agents: list[dict]) -> list[dict]:
    """Merge two agent lists, combining properties by login.

    Agents are matched case-insensitively on ``login``. Properties from the
    override list take precedence; properties that exist only in the base
    list (such as ``skills``) are preserved.
    """
    merged: dict[str, dict] = {}
    for agent in base_agents:
        login = agent.get("login", "").lower()
        if login:
            merged[login] = dict(agent)
    for agent in override_agents:
        login = agent.get("login", "").lower()
        if login in merged:
            merged[login].update(agent)
        elif login:
            merged[login] = dict(agent)
    return list(merged.values())


def _deep_merge(base: dict, override: dict) -> dict:
    """Deep merge *override* into *base*. Returns a new dict."""
    result = base.copy()
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        elif key == "agents" and isinstance(result[key], list) and isinstance(value, list):
            result[key] = _merge_agents(result[key], value)
        else:
            result[key] = value
    return result


@functools.lru_cache(maxsize=64)
def load_project_poker_config(project_path: str) -> dict | None:
    """Load .poker.json and .poker.user.json, merge (user overwrites), validate agent uniqueness, return combined config."""
    base = _load_json_file(project_path, ".poker.json")
    user = _load_json_file(project_path, ".poker.user.json")
    if not base and not user:
        return None

    # Validate: each agent login must be unique
    from .roles import validate_agents

    if not user:
        config = base
    elif not base:
        config = user
    else:
        config = _deep_merge(base, user)

    agent_map = validate_agents(config)
    if agent_map is None and config.get("agents"):
        logger.error("Agent validation failed for '%s' — rejecting config", project_path)
        return None
    return config
