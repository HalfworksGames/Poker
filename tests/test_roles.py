"""Tests for agent resolution functions."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from poker.roles import (
    validate_agents,
    resolve_agent,
)


def _poker_config() -> dict:
    return {
        "agents": [
            {"login": "qwen", "skills": ["youtrack", "planner"]},
            {"login": "alice", "skills": ["youtrack", "reviewer"]},
        ]
    }


# -- validate_agents ---------------------------------------------------------

class TestValidateAgents:
    def test_unique_logins_succeeds(self):
        config = {
            "agents": [
                {"login": "qwen", "skills": ["youtrack"]},
                {"login": "alice", "skills": ["youtrack"]},
            ]
        }
        result = validate_agents(config)
        assert "qwen" in result
        assert "alice" in result
        assert result["qwen"] == ("qwen", ["youtrack"])
        assert result["alice"] == ("alice", ["youtrack"])

    def test_duplicate_logins_rejected(self):
        config = {
            "agents": [
                {"login": "qwen", "skills": ["youtrack"]},
                {"login": "QWEN", "skills": ["youtrack"]},
            ]
        }
        result = validate_agents(config)
        assert result is None

    def test_empty_config_returns_empty(self):
        result = validate_agents({})
        assert result == {}

    def test_none_config_returns_empty(self):
        result = validate_agents(None)
        assert result == {}

    def test_case_insensitive_login_match(self):
        config = {
            "agents": [
                {"login": "Qwen", "skills": ["youtrack"]},
                {"login": "qwen", "skills": ["youtrack"]},
            ]
        }
        result = validate_agents(config)
        assert result is None  # Qwen and qwen are duplicates

    def test_agent_without_login_skipped(self):
        config = {
            "agents": [
                {"login": "qwen", "skills": ["youtrack"]},
                {"skills": ["youtrack"]},  # no login
            ]
        }
        result = validate_agents(config)
        assert "qwen" in result
        assert len(result) == 1


# -- resolve_agent -----------------------------------------------------------

class TestResolveAgent:
    def test_resolves_known_login(self):
        result = resolve_agent(_poker_config(), "qwen")
        assert result is not None
        agent_login, skills = result
        assert agent_login == "qwen"

    def test_resolves_other_agent(self):
        result = resolve_agent(_poker_config(), "alice")
        assert result is not None
        agent_login, skills = result
        assert agent_login == "alice"

    def test_unknown_login_returns_none(self):
        result = resolve_agent(_poker_config(), "bob")
        assert result is None

    def test_case_insensitive_login(self):
        result = resolve_agent(_poker_config(), "QWEN")
        assert result is not None
        assert result[0] == "qwen"

    def test_empty_config_returns_none(self):
        result = resolve_agent({}, "qwen")
        assert result is None

    def test_none_config_returns_none(self):
        result = resolve_agent(None, "qwen")
        assert result is None

    def test_empty_login_returns_none(self):
        result = resolve_agent(_poker_config(), "")
        assert result is None
