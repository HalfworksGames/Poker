"""Shared fixtures for all tests."""

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest


@pytest.fixture()
def tmp_project(tmp_path: Path) -> Path:
    """Create a temporary directory that looks like a project with .poker.json and config.json."""
    poker = {
        "agents": [
            {"login": "planner", "skills": ["youtrack", "planner"]},
            {"login": "executor", "skills": ["youtrack", "coder"]},
            {"login": "alice", "skills": ["youtrack", "reviewer"]},
        ]
    }
    (tmp_path / ".poker.json").write_text(json.dumps(poker))

    config = {
        "acp": {"command": ["kimi", "acp"]},
        "youtrack": {"base_url": "http://localhost:8080"},
        "projects": {"PRI": str(tmp_path)},
    }
    (tmp_path / "config.json").write_text(json.dumps(config))

    # .poker.user.json with agent tokens (used by per-role ACP clients) and
    # the shared webhook secret (webhook auth is mandatory by default)
    user_config = {
        "agents": [
            {"login": "planner", "token": "perm-planner-token"},
            {"login": "executor", "token": "perm-executor-token"},
            {"login": "alice", "token": "perm-alice-token"},
        ],
        "youtrack": {
            "auth": {"header": "X-YouTrack-Token", "token": "test-webhook-secret"},
        },
    }
    (tmp_path / ".poker.user.json").write_text(json.dumps(user_config))
    return tmp_path


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    """Return a path for a test database inside tmp_path."""
    return tmp_path / "poker.db"


@pytest.fixture()
def sample_db(db_path: Path) -> None:
    """Create a database with the production schema.

    The DDL comes from ``poker.persistence._SCHEMA`` (the single source of
    truth) instead of a hand-written copy, so this fixture cannot drift from
    the schema the application actually creates.  The sync connection is
    closed after setup so aiosqlite can freely connect to the same file
    during tests.
    """
    import poker.persistence as persistence

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(persistence._SCHEMA)
    conn.commit()
    conn.close()


@pytest.fixture(autouse=True)
def _isolate_db(db_path: Path, monkeypatch):
    """Point the persistence layer at a throwaway database for every test.

    Tests that need their own database file use the ``db_path`` fixture;
    this guarantees that stray persistence calls (e.g. health checks) can
    never touch the real ``~/.cache/poker/poker.db``.
    """
    import poker.persistence as persistence

    monkeypatch.setattr(persistence, "DB_PATH", db_path)
    yield


@pytest.fixture(autouse=True)
def _uninitialise_acp():
    """Reset the ACP session manager global before and after every test.

    ``poker.acp.session_manager.acp_session_manager`` is the single live
    binding that ``init_acp()`` rebinds and production code reads.
    """
    from poker.acp import session_manager as sm_mod

    saved = sm_mod.acp_session_manager
    sm_mod.acp_session_manager = None
    yield
    sm_mod.acp_session_manager = saved


@pytest.fixture(autouse=True)
def _clear_config_cache():
    """Clear lru_cache on config loaders so tmp config files are picked up."""
    from poker import config
    config.load_config.cache_clear()
    config.load_project_poker_config.cache_clear()
    yield


@pytest.fixture(autouse=True)
def _isolate_global_config(tmp_path: Path, monkeypatch):
    """Keep the layered global config search hermetic for every test.

    Points the ``/etc`` layer and the XDG layer at non-existent paths inside
    the test's tmp directory, so the suite behaves identically on hosts that
    have or lack a real ``/etc/poker/config.json`` or
    ``~/.config/poker/config.json``. Tests that want their own global layers
    can monkeypatch ``config.ETC_CONFIG_PATH`` / ``XDG_CONFIG_HOME`` again.
    """
    from poker import config

    monkeypatch.setattr(config, "ETC_CONFIG_PATH", tmp_path / "etc-poker" / "config.json")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-poker"))


def pytest_sessionfinish(session, exitstatus):
    """Close the shared aiosqlite connection at session teardown so its
    background thread does not survive past the test run and cause a hang."""
    from poker import persistence

    try:
        asyncio.run(persistence.close_db())
    except Exception:
        pass