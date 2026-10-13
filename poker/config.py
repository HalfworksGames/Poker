import functools
import json
import os
from pathlib import Path


CONFIG_PATH = Path("config.json")


@functools.lru_cache(maxsize=64)
def load_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    with open(CONFIG_PATH, "r") as f:
        return json.load(f)


def _load_json_file(project_path: str, filename: str) -> dict | None:
    """Load a JSON file from *project_path*/*filename*, return *None* on failure."""
    config_file = Path(project_path) / filename
    if not config_file.exists():
        return None
    try:
        with open(config_file, "r") as f:
            return json.load(f)
    except Exception as e:
        print(f"[ERROR] Failed to load {filename} from '{project_path}': {e}")
        return None


def _deep_merge(base: dict, override: dict) -> dict:
    """Deep merge *override* into *base*. Returns a new dict."""
    result = base.copy()
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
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
    if not user:
        return base
    if not base:
        return user
    merged = _deep_merge(base, user)

    # Validate: each agent login must map to exactly one role
    from .roles import validate_agent_roles
    agent_map = validate_agent_roles(merged)
    if not agent_map and merged.get("roles"):
        print(f"[ERROR] Agent role validation failed for '{project_path}' — rejecting config")
        return None
    return merged
