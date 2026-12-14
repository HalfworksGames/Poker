import functools
import json
import os
from pathlib import Path

from .logging_config import get_logger

logger = get_logger("poker.config")


# Config files in ascending precedence — later files override earlier ones.
# ETC_CONFIG_PATH is a module constant so tests can redirect it.
CONFIG_PATH = Path("config.json")
ETC_CONFIG_PATH = Path("/etc/poker/config.json")


def config_paths() -> list[Path]:
    """Return all config files in ascending precedence order.

    1. ``/etc/poker/config.json`` — system-wide operator defaults
    2. ``$XDG_CONFIG_HOME/poker/config.json``, falling back to
       ``~/.config/poker/config.json`` when ``XDG_CONFIG_HOME`` is unset
    3. ``config.json`` in the current working directory — local overrides

    Resolved at call time (reads ``XDG_CONFIG_HOME`` / ``HOME`` from the
    environment), so tests can redirect the paths without touching the
    real filesystem.
    """
    xdg_home = os.environ.get("XDG_CONFIG_HOME")
    if xdg_home:
        base = Path(xdg_home)
    else:
        base = Path.home() / ".config"
    return [ETC_CONFIG_PATH, base / "poker" / "config.json", CONFIG_PATH]


def _load_config(path: Path) -> dict | None:
    """Load one config file.

    Returns ``None`` when the file is missing (skipped silently) or when it
    cannot be used — malformed or non-object files are logged and skipped so
    a broken config file can never crash startup.
    """
    if not path.is_file():
        return None
    try:
        with open(path, "r") as f:
            data = json.load(f)
    except Exception as e:
        logger.error("Failed to load config %s: %s — skipping", path, e)
        return None
    if not isinstance(data, dict):
        logger.error("Config %s is not a JSON object — skipping", path)
        return None
    return data


@functools.lru_cache(maxsize=64)
def load_config() -> dict:
    """Load the application config from layered files, deep-merged.

    Iterates :func:`config_paths` in order, deep-merging each file that
    loads successfully over the accumulated config (see
    :func:`_deep_merge`). Later files win on conflicts, so the local
    ``config.json`` overrides user and system config.

    Missing files are skipped silently; malformed files are logged and
    skipped, so a broken config file can never crash startup — the
    remaining files still apply.
    """
    config: dict = {}
    for path in config_paths():
        data = _load_config(path)
        if data is not None:
            config = _deep_merge(config, data)
    return config


def get_config() -> dict:
    """Return the application config.

    This is the **stable API surface** for config access — all modules
    should call ``get_config()`` instead of invoking ``load_config()``
    directly, which may change or be removed in future versions.

    The config is loaded once and cached indefinitely via ``lru_cache``.
    Subsequent calls return the cached value without re-reading the files,
    so on-disk changes will not be reflected until the process is restarted
    or the cache is cleared with ``load_config.cache_clear()``.

    Returns an empty dict when none of the config files exist or all are
    unusable. Malformed files in any layer are logged and skipped, so a
    broken config degrades to "no config" rather than crashing. Callers
    should treat an empty result as "no config configured" rather than an
    error.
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
