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
            "planner": {"states": ["Plan"], "skills": ["youtrack", "planner"]},
            "executor": {"states": ["Ready"], "skills": ["youtrack", "coder"]},
            "reviewer": {"states": ["Review"], "skills": ["youtrack", "coder"]},
        }
    }
    (tmp_path / ".poker.json").write_text(json.dumps(poker))

    config = {
        "agent": {"login": "qwen", "mention": "@qwen"},
        "acp": {"command": ["kimi", "acp"]},
        "youtrack": {"base_url": "http://localhost:8080", "token": "perm-test"},
        "projects": {"PRI": str(tmp_path)},
    }
    (tmp_path / "config.json").write_text(json.dumps(config))
    return tmp_path


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    """Return a path for a test database inside tmp_path."""
    return tmp_path / "poker.db"


@pytest.fixture()
def sample_db(db_path: Path) -> sqlite3.Connection:
    """Create a database with the current schema and return an open connection."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from poker.persistence import _ensure_db

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = _ensure_db()
    conn.close()

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            project_id     TEXT,
            ticket_id      TEXT,
            ticket_state   TEXT,
            acp_session_id TEXT PRIMARY KEY,
            created_at     TIMESTAMP,
            last_active_at TIMESTAMP,
            UNIQUE(project_id, ticket_id, ticket_state)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS queue (
            id           INTEGER PRIMARY KEY,
            project_id   TEXT,
            ticket_id    TEXT,
            ticket_state TEXT,
            prompt       TEXT,
            status       TEXT CHECK(status IN ('pending', 'running', 'completed', 'failed')),
            enqueued_at  TIMESTAMP
        )
        """
    )
    conn.commit()
    conn.close()
    return sqlite3.connect(str(db_path))


@pytest.fixture()
def legacy_db(db_path: Path) -> sqlite3.Connection:
    """Create a database with the *old* schema (no last_active_at) for backwards-compat tests."""
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE sessions (
            project_id     TEXT,
            ticket_id      TEXT,
            ticket_state   TEXT,
            acp_session_id TEXT PRIMARY KEY,
            created_at     TIMESTAMP,
            UNIQUE(project_id, ticket_id, ticket_state)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE queue (
            id           INTEGER PRIMARY KEY,
            project_id   TEXT,
            ticket_id    TEXT,
            ticket_state TEXT,
            prompt       TEXT,
            status       TEXT CHECK(status IN ('pending', 'running', 'completed', 'failed')),
            enqueued_at  TIMESTAMP
        )
        """
    )
    conn.commit()
    conn.close()
    return sqlite3.connect(str(db_path))


@pytest.fixture()
def populated_db(db_path: Path) -> sqlite3.Connection:
    """Create a database with sample sessions and queue items."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from poker.persistence import _ensure_db

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = _ensure_db()
    conn.execute(
        "INSERT INTO sessions (project_id, ticket_id, ticket_state, acp_session_id, created_at, last_active_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("PRI", "PRI-1", "Plan", "session_abc", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
    )
    conn.execute(
        "INSERT INTO sessions (project_id, ticket_id, ticket_state, acp_session_id, created_at, last_active_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("PRI", "PRI-1", "Ready", "session_def", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
    )
    conn.execute(
        "INSERT INTO queue (project_id, ticket_id, ticket_state, prompt, status, enqueued_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("PRI", "PRI-1", "Plan", "prompt text", "pending", "2026-01-01T00:00:00Z"),
    )
    conn.execute(
        "INSERT INTO queue (project_id, ticket_id, ticket_state, prompt, status, enqueued_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("PRI", "PRI-2", "Review", "prompt text 2", "failed", "2026-01-01T00:00:00Z"),
    )
    conn.commit()
    conn.close()
    return sqlite3.connect(str(db_path))


@pytest.fixture(autouse=True)
def _clear_config_cache():
    """Clear lru_cache on config loaders so tmp config files are picked up."""
    from poker import config
    config.load_config.cache_clear()
    config.load_project_poker_config.cache_clear()
    yield
    config.load_config.cache_clear()
    config.load_project_poker_config.cache_clear()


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
