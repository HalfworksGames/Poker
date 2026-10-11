"""Tests for role resolution functions."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from poker.roles import (
    resolve_role_for_state,
    resolve_role_by_name,
    resolve_role_mention_in_text,
)


def _poker_config() -> dict:
    return {
        "roles": {
            "planner": {"states": ["Plan"], "skills": ["youtrack", "planner"]},
            "executor": {"states": ["Ready"], "skills": ["youtrack", "coder"]},
            "reviewer": {"states": ["Review"], "skills": ["youtrack", "coder"]},
        }
    }


# -- resolve_role_for_state --------------------------------------------------

class TestResolveRoleForState:
    def test_matches_known_state(self):
        result = resolve_role_for_state(_poker_config(), "Ready")
        assert result == ("executor", ["youtrack", "coder"])

    def test_case_insensitive(self):
        result = resolve_role_for_state(_poker_config(), "ready")
        assert result is not None
        assert result[0] == "executor"

    def test_returns_none_for_unknown_state(self):
        result = resolve_role_for_state(_poker_config(), "Unknown")
        assert result is None

    def test_returns_none_for_none_state(self):
        result = resolve_role_for_state(_poker_config(), None)
        assert result is None

    def test_returns_none_for_empty_config(self):
        result = resolve_role_for_state({}, "Ready")
        assert result is None

    def test_returns_none_for_none_config(self):
        result = resolve_role_for_state(None, "Ready")
        assert result is None

    def test_multiple_states(self):
        config = {
            "roles": {
                "reviewer": {"states": ["Review", "In Review"], "skills": ["youtrack"]},
            }
        }
        result = resolve_role_for_state(config, "In Review")
        assert result == ("reviewer", ["youtrack"])


# -- resolve_role_by_name ----------------------------------------------------

class TestResolveRoleByName:
    def test_matches_known_role(self):
        result = resolve_role_by_name(_poker_config(), "planner")
        assert result == ("planner", ["youtrack", "planner"], "Plan")

    def test_case_insensitive(self):
        result = resolve_role_by_name(_poker_config(), "PLANNER")
        assert result is not None
        assert result[0] == "planner"

    def test_returns_none_for_unknown_role(self):
        result = resolve_role_by_name(_poker_config(), "unknown")
        assert result is None

    def test_returns_none_for_empty_config(self):
        result = resolve_role_by_name({}, "planner")
        assert result is None

    def test_returns_none_for_none_config(self):
        result = resolve_role_by_name(None, "planner")
        assert result is None


# -- resolve_role_mention_in_text --------------------------------------------

class TestResolveRoleMentionInText:
    def test_mentions_role_at_start(self):
        result = resolve_role_mention_in_text(_poker_config(), "@executor please fix this")
        assert result is not None
        assert result[0] == "executor"

    def test_mentions_role_in_middle(self):
        result = resolve_role_mention_in_text(_poker_config(), "see @reviewer for the code changes")
        assert result is not None
        assert result[0] == "reviewer"

    def test_mentions_role_at_end(self):
        result = resolve_role_mention_in_text(_poker_config(), "looking at the spec @planner")
        assert result is not None
        assert result[0] == "planner"

    def test_case_insensitive_mention(self):
        result = resolve_role_mention_in_text(_poker_config(), "@EXECUTOR do the thing")
        assert result is not None
        assert result[0] == "executor"

    def test_no_mention(self):
        result = resolve_role_mention_in_text(_poker_config(), "just a regular comment")
        assert result is None

    def test_similar_word_not_matched(self):
        """@executor should not match @executives or @pre-executor."""
        result = resolve_role_mention_in_text(_poker_config(), "@executives look at this")
        assert result is None

    def test_first_match_wins(self):
        """If multiple roles are mentioned, the first one wins."""
        result = resolve_role_mention_in_text(_poker_config(), "@planner then @reviewer")
        assert result is not None
        assert result[0] == "planner"

    def test_empty_config(self):
        result = resolve_role_mention_in_text({}, "@executor")
        assert result is None

    def test_none_config(self):
        result = resolve_role_mention_in_text(None, "@executor")
        assert result is None
