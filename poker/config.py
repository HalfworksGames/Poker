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


@functools.lru_cache(maxsize=64)
def load_project_poker_config(project_path: str) -> dict | None:
    """Loads <project_path>/.poker.json on demand with LRU caching."""
    config_file = Path(project_path) / ".poker.json"
    if not config_file.exists():
        return None

    try:
        with open(config_file, "r") as f:
            config = json.load(f)
        return config
    except Exception as e:
        print(f"[ERROR] Failed to load .poker.json from '{project_path}': {e}")
        return None
