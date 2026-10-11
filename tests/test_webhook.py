"""Tests for the webhook handler — routing, filtering, and prompt generation."""

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from poker.webhook import handle_youtrack_webhook, register_webhook_routes


def _make_app() -> FastAPI:
    app = FastAPI()
    register_webhook_routes(app)
    return app


def _make_client(app: FastAPI) -> TestClient:
    return TestClient(app)


def _sample_payload(event="commentAdded", comment_text="", author_login="alice",
                    issue_id="PRI-42", summary="Test issue", project_key="PRI",
                    project_path="/nonexistent"):
    return {
        "event": event,
        "id": issue_id,
        "summary": summary,
        "project": {"key": project_key},
        "timestamp": "2026-10-11T12:00:00.000Z",
        "comments": [
            {
                "text": comment_text,
                "author": {"login": author_login, "fullName": "Alice Admin"},
            }
        ],
    }


@pytest.fixture()
def client(tmp_project):
    """FastAPI TestClient with config pointing to tmp_project."""
    app = _make_app()
    # Patch config to use tmp_project path
    with patch("poker.webhook.load_config") as mock_config, \
         patch("poker.webhook.load_project_poker_config") as mock_poker, \
         patch("poker.webhook.fetch_issue_state") as mock_state, \
         patch("poker.webhook.enqueue_event") as mock_enqueue, \
         patch("poker.webhook.start_queue_worker") as mock_worker:

        mock_config.return_value = {
            "agent": {"login": "qwen", "mention": "@qwen"},
            "acp": {"command": ["kimi", "acp"]},
            "youtrack": {"base_url": "http://localhost:8080", "token": "perm-test"},
            "projects": {"PRI": str(tmp_project)},
        }
        mock_poker.return_value = {
            "roles": {
                "planner": {"states": ["Plan"], "skills": ["youtrack", "planner"]},
                "executor": {"states": ["Ready"], "skills": ["youtrack", "coder"]},
                "reviewer": {"states": ["Review"], "skills": ["youtrack", "coder"]},
            }
        }
        mock_state.return_value = "Ready"
        mock_enqueue.return_value = 1
        mock_worker.return_value = None

        client = TestClient(app)
        yield client, {
            "config": mock_config,
            "poker": mock_poker,
            "state": mock_state,
            "enqueue": mock_enqueue,
            "worker": mock_worker,
        }


# -- Filtering tests ---------------------------------------------------------

class TestWebhookFiltering:
    def test_drops_non_comment_events(self, client):
        c, mocks = client
        payload = _sample_payload(event="issueUpdated")
        resp = c.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ignored"
        assert data["event"] == "issueUpdated"

    def test_drops_comments_without_author(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="hello", author_login="")
        # Empty author_login should not match agent_login "qwen"
        resp = c.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 200
        # Should proceed to mention check and fail

    def test_drops_agent_self_comments(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="I'm working on this", author_login="qwen")
        resp = c.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ignored"
        assert data["reason"] == "agent-authored"

    def test_drops_when_agent_not_mentioned(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="just a regular comment")
        resp = c.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ignored"
        assert data["reason"] == "agent not mentioned"

    def test_missing_required_fields_returns_400(self, client):
        c, mocks = client
        resp = c.post("/webhook/youtrack", json={})
        assert resp.status_code == 400

    def test_missing_project_returns_404(self, client):
        c, mocks = client
        payload = _sample_payload(project_key="NONEXIST", project_path="/nope")
        resp = c.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 404


# -- Role mention routing ----------------------------------------------------

class TestRoleMentionRouting:
    def test_role_mention_routes_to_role_state(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="hey @reviewer please check this")
        resp = c.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        assert data["role"] == "reviewer"
        assert data["state"] == "Review"
        # Should NOT call fetch_issue_state since role mention bypasses it
        mocks["state"].assert_not_called()

    def test_executor_role_mention(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@executor fix the bug")
        resp = c.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["role"] == "executor"
        assert data["state"] == "Ready"

    def test_planner_role_mention(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@planner update the spec")
        resp = c.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["role"] == "planner"
        assert data["state"] == "Plan"


# -- Account mention routing -------------------------------------------------

class TestAccountMentionRouting:
    def test_account_mention_routes_by_state(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@qwen can you look at this")
        resp = c.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        # Should call fetch_issue_state to determine routing
        mocks["state"].assert_called_once_with("PRI-42", mocks["config"].return_value)

    def test_account_mention_case_insensitive(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@QWEN help me")
        resp = c.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"


# -- Enqueue and prompt tests ------------------------------------------------

class TestEnqueueAndPrompt:
    def test_enqueues_with_correct_data(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@reviewer review this")
        resp = c.post("/webhook/youtrack", json=payload)

        assert resp.status_code == 200
        data = resp.json()
        assert data["issue"] == "PRI-42"
        assert data["state"] == "Review"
        assert data["role"] == "reviewer"
        assert data["skills"] == ["youtrack", "coder"]

        # Verify enqueue was called
        mocks["enqueue"].assert_called_once()
        call_args = mocks["enqueue"].call_args
        assert call_args[0][0] == "PRI"
        assert call_args[0][1] == "PRI-42"
        assert call_args[0][2] == "Review"
        assert call_args[0][4] == "pending"

    def test_prompt_contains_role(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@executor fix it")
        resp = c.post("/webhook/youtrack", json=payload)

        prompt = mocks["enqueue"].call_args[0][3]
        assert "Role:      executor" in prompt

    def test_prompt_contains_mention_context(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@qwen hello")
        resp = c.post("/webhook/youtrack", json=payload)

        prompt = mocks["enqueue"].call_args[0][3]
        assert "User @alice mentioned you in a comment:" in prompt

    def test_prompt_contains_comment(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@qwen Please fix the login form.")
        resp = c.post("/webhook/youtrack", json=payload)

        prompt = mocks["enqueue"].call_args[0][3]
        assert "> @qwen Please fix the login form." in prompt

    def test_prompt_no_event_field(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@reviewer check")
        resp = c.post("/webhook/youtrack", json=payload)

        prompt = mocks["enqueue"].call_args[0][3]
        assert "Event:" not in prompt

    def test_kicks_off_queue_worker(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@executor go")
        resp = c.post("/webhook/youtrack", json=payload)

        assert resp.status_code == 200
        mocks["worker"].assert_called_once_with("PRI")


# -- Edge cases --------------------------------------------------------------

class TestEdgeCases:
    def test_unhandled_state_returns_ignored(self, client):
        c, mocks = client
        mocks["state"].return_value = "Blocked"
        payload = _sample_payload(comment_text="@qwen help")
        resp = c.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ignored"
        assert "unhandled state" in data["reason"]

    def test_no_comments_returns_ignored(self, client):
        c, mocks = client
        payload = _sample_payload()
        payload["comments"] = []
        resp = c.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ignored"
        assert data["reason"] == "no comments"
