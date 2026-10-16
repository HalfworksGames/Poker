"""Tests for role resolution functions."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from poker.roles import (
    validate_agent_roles,
    resolve_agent_role,
)


def _poker_config() -> dict:
    return {
        "roles": {
            "planner": {"skills": ["youtrack", "planner"], "agent": {"login": "qwen"}},
            "executor": {"skills": ["youtrack", "coder"], "agent": {"login": "qwen"}},
            "reviewer": {"skills": ["youtrack", "reviewer"], "agent": {"login": "alice"}},
        }
    }


# -- validate_agent_roles ----------------------------------------------------

class TestValidateAgentRoles:
    def test_unique_logins_succeeds(self):
        config = {
            "roles": {
                "planner": {"skills": ["youtrack"], "agent": {"login": "qwen"}},
                "reviewer": {"skills": ["youtrack"], "agent": {"login": "alice"}},
            }
        }
        result = validate_agent_roles(config)
        assert "qwen" in result
        assert "alice" in result
        assert result["qwen"] == ("planner", ["youtrack"])
        assert result["alice"] == ("reviewer", ["youtrack"])

    def test_duplicate_logins_rejected(self):
        config = {
            "roles": {
                "planner": {"skills": ["youtrack"], "agent": {"login": "qwen"}},
                "reviewer": {"skills": ["youtrack"], "agent": {"login": "qwen"}},
            }
        }
        result = validate_agent_roles(config)
        assert result is None

    def test_empty_config_returns_empty(self):
        result = validate_agent_roles({})
        assert result == {}

    def test_none_config_returns_empty(self):
        result = validate_agent_roles(None)
        assert result == {}

    def test_case_insensitive_login_match(self):
        config = {
            "roles": {
                "planner": {"skills": ["youtrack"], "agent": {"login": "Qwen"}},
                "reviewer": {"skills": ["youtrack"], "agent": {"login": "qwen"}},
            }
        }
        result = validate_agent_roles(config)
        assert result is None  # Qwen and qwen are duplicates

    def test_role_without_agent_login_skipped(self):
        config = {
            "roles": {
                "planner": {"skills": ["youtrack"], "agent": {"login": "qwen"}},
                "orphan": {"skills": ["youtrack"]},  # no agent.login
            }
        }
        result = validate_agent_roles(config)
        assert "qwen" in result
        assert len(result) == 1


# -- resolve_agent_role ------------------------------------------------------

class TestResolveAgentRole:
    def test_resolves_known_login(self):
        result = resolve_agent_role(_poker_config(), "qwen")
        assert result is not None
        role_name, agent_login, skills = result
        # qwen owns both planner and executor — should return the first one found
        assert role_name in ("planner", "executor")
        assert agent_login == "qwen"

    def test_resolves_other_agent(self):
        result = resolve_agent_role(_poker_config(), "alice")
        assert result is not None
        assert result[0] == "reviewer"
        assert result[1] == "alice"

    def test_unknown_login_returns_none(self):
        result = resolve_agent_role(_poker_config(), "bob")
        assert result is None

    def test_case_insensitive_login(self):
        result = resolve_agent_role(_poker_config(), "QWEN")
        assert result is not None
        assert result[1] == "qwen"

    def test_empty_config_returns_none(self):
        result = resolve_agent_role({}, "qwen")
        assert result is None

    def test_none_config_returns_none(self):
        result = resolve_agent_role(None, "qwen")
        assert result is None

    def test_empty_login_returns_none(self):
        result = resolve_agent_role(_poker_config(), "")
        assert result is None

    def test_resolves_string_format_agent_config(self):
        """Regression: string-format agent values must not raise AttributeError.

        When the config uses ``"agent": "qwen"`` instead of
        ``"agent": {"login": "qwen"}``, ``resolve_agent_role`` should
        still return the correct role tuple.
        """
        config = {
            "roles": {
                "planner": {"skills": ["youtrack"], "agent": "qwen"},
                "reviewer": {"skills": ["youtrack"], "agent": {"login": "alice"}},
            }
        }
        result = resolve_agent_role(config, "qwen")
        assert result is not None
        assert result[0] == "planner"
        assert result[1] == "qwen"
        assert result[2] == ["youtrack"]

        result = resolve_agent_role(config, "alice")
        assert result is not None
        assert result[0] == "reviewer"
        assert result[1] == "alice"
        assert result[2] == ["youtrack"]
