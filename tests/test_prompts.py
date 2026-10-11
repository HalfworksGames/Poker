"""Tests for prompt formatting."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from poker.prompts import format_mention_prompt


SAMPLE_TIMESTAMP = "2026-10-11T12:00:00.000Z"
SAMPLE_PROJECT = "PRI"
SAMPLE_ISSUE = "PRI-42"
SAMPLE_SUMMARY = "Fix login bug"
SAMPLE_STATE = "Ready"
SAMPLE_AUTHOR_NAME = "Alice Admin"
SAMPLE_AUTHOR_LOGIN = "alice"
SAMPLE_COMMENT = "Please fix the login form validation."
SAMPLE_SKILLS = ["youtrack", "coder"]


def _build_prompt(**overrides) -> str:
    kwargs = {
        "timestamp": SAMPLE_TIMESTAMP,
        "project_id": SAMPLE_PROJECT,
        "issue_id": SAMPLE_ISSUE,
        "summary": SAMPLE_SUMMARY,
        "state": SAMPLE_STATE,
        "author_name": SAMPLE_AUTHOR_NAME,
        "author_login": SAMPLE_AUTHOR_LOGIN,
        "comment_text": SAMPLE_COMMENT,
        "skills": SAMPLE_SKILLS,
        "role_name": "executor",
    }
    kwargs.update(overrides)
    return format_mention_prompt(**kwargs)


# -- Structure tests ---------------------------------------------------------

class TestPromptStructure:
    """Verify the prompt has the expected sections and dividers."""

    def test_has_header(self):
        prompt = _build_prompt()
        assert prompt.startswith("[AUTOMATED YOUTRACK NOTIFICATION]\n\n")

    def test_has_metadata_fields(self):
        prompt = _build_prompt()
        assert f"Timestamp: {SAMPLE_TIMESTAMP}" in prompt
        assert f"Project:   {SAMPLE_PROJECT}" in prompt
        assert f"Issue:     {SAMPLE_ISSUE}" in prompt
        assert f"State:     {SAMPLE_STATE}" in prompt
        assert f"Author:    {SAMPLE_AUTHOR_NAME} (@{SAMPLE_AUTHOR_LOGIN})" in prompt

    def test_has_role_field(self):
        prompt = _build_prompt(role_name="reviewer")
        assert "Role:      reviewer" in prompt

    def test_role_defaults_to_n_a(self):
        prompt = _build_prompt(role_name=None)
        assert "Role:      N/A" in prompt

    def test_has_mention_context_line(self):
        prompt = _build_prompt()
        assert f"User @{SAMPLE_AUTHOR_LOGIN} mentioned you in a comment:\n\n" in prompt

    def test_has_comment_blockquote(self):
        prompt = _build_prompt()
        assert "> Please fix the login form validation." in prompt

    def test_has_suggested_skills(self):
        prompt = _build_prompt()
        assert "Suggested Skills (if available):" in prompt
        assert "- youtrack" in prompt
        assert "- coder" in prompt

    def test_no_skills_when_empty(self):
        prompt = _build_prompt(skills=None)
        assert "Suggested Skills" not in prompt

    def test_has_system_reminder(self):
        prompt = _build_prompt()
        assert "System Reminder:" in prompt
        assert "The user is not actively monitoring this conversation." in prompt

    def test_has_dividers(self):
        prompt = _build_prompt()
        # Two --- dividers: one after metadata, one after comment
        assert prompt.count("\n---\n") == 2

    def test_no_event_field(self):
        """Event field should not exist — it was removed."""
        prompt = _build_prompt()
        assert "Event:" not in prompt


# -- Content tests -----------------------------------------------------------

class TestPromptContent:
    """Verify dynamic content is rendered correctly."""

    def test_custom_state(self):
        prompt = _build_prompt(state="Review")
        assert "State:     Review" in prompt

    def test_null_state_shows_unknown(self):
        prompt = _build_prompt(state=None)
        assert "State:     Unknown" in prompt

    def test_custom_issue(self):
        prompt = _build_prompt(issue_id="PRI-99", summary="Different title")
        assert 'Issue:     PRI-99 — "Different title"' in prompt

    def test_custom_comment(self):
        prompt = _build_prompt(comment_text="New comment\nwith two lines")
        assert "> New comment\nwith two lines" in prompt

    def test_multiple_skills(self):
        prompt = _build_prompt(skills=["a", "b", "c"])
        assert prompt.index("- a") < prompt.index("- b") < prompt.index("- c")
