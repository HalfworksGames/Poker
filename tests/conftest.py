"""Shared fixtures for all tests."""

import json
import os
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture()
def tmp_project(tmp_path: Path) -> Path:
    """Create a temporary directory that looks like a project with .poker.json and config.json."""
    poker = {
        "roles": {
            "planner": {"skills": ["youtrack", "planner"], "agent": {"login": "planner"}},
            "executor": {"skills": ["youtrack", "coder"], "agent": {"login": "executor"}},
            "reviewer": {"skills": ["youtrack", "coder"], "agent": {"login": "alice"}},
        }
    }
    (tmp_path / ".poker.json").write_text(json.dumps(poker))

    config = {
        "acp": {"command": ["kimi", "acp"]},
        "youtrack": {"base_url": "http://localhost:8080"},
        "projects": {"PRI": str(tmp_path)},
    }
    (tmp_path / "config.json").write_text(json.dumps(config))

    # .poker.user.json with agent tokens (used by per-role ACP clients)
    user_config = {
        "agents": [
            {"login": "planner", "token": "perm-planner-token"},
            {"login": "executor", "token": "perm-executor-token"},
            {"login": "alice", "token": "perm-alice-token"},
        ]
    }
    (tmp_path / ".poker.user.json").write_text(json.dumps(user_config))
    return tmp_path


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    """Return a path for a test database inside tmp_path."""
    return tmp_path / "poker.db"


@pytest.fixture()
def sample_db(db_path: Path) -> None:
    """Create a database with the current schema.

    Tables are pre-created so async tests can rely on them existing without
    needing to call _ensure_db first.  The sync connection is closed after
    setup so aiosqlite can freely connect to the same file during tests.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            project_id     TEXT,
            ticket_id      TEXT,
            ticket_role    TEXT,
            acp_session_id TEXT PRIMARY KEY,
            created_at     TIMESTAMP,
            last_active_at TIMESTAMP,
            UNIQUE(project_id, ticket_id, ticket_role)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS queue (
            id           INTEGER PRIMARY KEY,
            project_id   TEXT,
            ticket_id    TEXT,
            ticket_role  TEXT,
            prompt       TEXT,
            status       TEXT CHECK(status IN ('pending', 'running', 'completed', 'failed')),
            enqueued_at  TIMESTAMP
        )
        """
    )
    conn.commit()
    conn.close()


@pytest.fixture(autouse=True)
def _clear_config_cache():
    """Clear lru_cache on config loaders so tmp config files are picked up."""
    from poker import config
    config.load_config.cache_clear()
    config.load_project_poker_config.cache_clear()
    yield


def pytest_sessionfinish(session, exitstatus):
    """Close the shared aiosqlite connection at session teardown so its
    background thread does not survive past the test run and cause a hang."""
    import asyncio

    from poker import persistence

    try:
        asyncio.run(persistence.close_db())
    except Exception:
        pass


@pytest.fixture()
def _patch_db(monkeypatch: pytest.MonkeyPatch, db_path: Path):
    """Helper to patch persistence.DB_PATH and _ensure_db for a test."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from poker import persistence

    monkeypatch.setattr(persistence, "DB_PATH", db_path)
    # Re-import to pick up patched DB_PATH in session_manager
    import importlib
    from poker.acp import session_manager as sm
    importlib.reload(sm)
