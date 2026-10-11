"""Golden-path integration tests for the webhook → queue → ACP flow.

These tests exercise the full application glue — the webhook handler, queue
drain loop, session manager, and ACP client — with only the real external
calls (YouTrack API and subprocess) mocked out.
"""

import asyncio
import json
import sys
from itertools import count
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from poker.webhook import register_webhook_routes
from poker.persistence import _ensure_db
from poker.acp.session_manager import SessionManager
from poker.acp.client import ACPClient

_sess_counter = count(1)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_mock_acp():
    """Create a minimally-mocked ACPClient with all async methods stubbed."""
    acp = ACPClient.__new__(ACPClient)
    acp._command = ["kimi", "acp"]
    acp._process = None
    acp._acp_session_id = "session_test_001"
    acp._write_loop = None
    acp._request_id = 0
    acp._pending_responses = {}
    acp._lock = asyncio.Lock()
    acp._reader_task = None
    acp.initialize = AsyncMock()
    acp.close = AsyncMock()
    def _create_session_side_effect(*a, **kw):
        """Return existing session_id when loading, else create a new one."""
        session_id = kw.get("session_id")
        if session_id:
            return session_id  # session load → reuse existing ID
        return f"session_mock_{next(_sess_counter)}"  # session create → new ID

    acp.create_session = AsyncMock(side_effect=_create_session_side_effect)
    acp.send_prompt = AsyncMock()
    return acp


def _make_mock_sm(db_path: Path) -> SessionManager:
    """Create a SessionManager pointing at *db_path* with no ACP client attached."""
    sm = SessionManager.__new__(SessionManager)
    sm.db_path = db_path
    sm.active_sessions = {}
    sm._session_lock = asyncio.Lock()
    return sm


@pytest.fixture()
def integration_app(tmp_project, db_path):
    """FastAPI app with all global state patched to use temp paths and mocks.

    Yields (client, mocks_dict) where *client* is a TestClient and *mocks_dict*
    contains references to the patchers so the caller can inspect call history.
    """
    real_acp = _make_mock_acp()
    real_sm = _make_mock_sm(db_path)
    global _sess_counter
    _sess_counter = count(1)

    # Patch module-level globals where they are looked up by the application.
    import poker.persistence as persistence_mod
    import poker.acp.session_manager as sm_mod
    import poker.webhook as webhook_mod

    with patch.object(persistence_mod, "DB_PATH", db_path), \
         patch.object(sm_mod, "acp_client", real_acp), \
         patch.object(sm_mod, "acp_session_manager", real_sm), \
         patch.object(webhook_mod, "load_config") as mock_config, \
         patch.object(webhook_mod, "load_project_poker_config") as mock_poker, \
         patch.object(webhook_mod, "fetch_issue_state") as mock_state, \
         patch.object(webhook_mod, "start_queue_worker") as mock_worker:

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

        app = FastAPI()
        register_webhook_routes(app)
        client = TestClient(app)

        yield client, {
            "config": mock_config,
            "poker": mock_poker,
            "state": mock_state,
            "acp": real_acp,
            "session_manager": real_sm,
            "db_path": db_path,
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _payload(event="commentAdded", comment_text="", author_login="alice",
             issue_id="PRI-42", summary="Test issue", project_key="PRI",
             timestamp="2026-10-11T12:00:00.000Z"):
    return {
        "event": event,
        "id": issue_id,
        "summary": summary,
        "project": {"key": project_key},
        "timestamp": timestamp,
        "comments": [
            {
                "text": comment_text,
                "author": {"login": author_login, "fullName": "Alice Admin"},
            }
        ],
    }


def _drain(project_id: str, mocks: dict):
    """Drain the queue for *project_id* with session_manager patched in main."""
    import poker.main as main_mod
    with patch.object(main_mod.session_manager, "acp_client", mocks["acp"]), \
         patch.object(main_mod.session_manager, "acp_session_manager", mocks["session_manager"]):
        from poker.queue import drain_queue
        asyncio.run(drain_queue(project_id))


# ---------------------------------------------------------------------------
# Golden-path test: full webhook → queue → ACP session → prompt delivery
# ---------------------------------------------------------------------------

class TestGoldenPath:
    """End-to-end test: a webhook comment triggers the full pipeline."""

    def test_webhook_to_acp_prompt_delivery(self, integration_app):
        """A @mention comment should flow through filtering, queueing, drain,
        session creation, and prompt delivery — with DB recording the session."""
        client, mocks = integration_app

        payload = _payload(
            comment_text="@qwen please fix the login bug",
            issue_id="PRI-100",
            summary="Fix login bug",
        )

        # --- Step 1: Hit the webhook endpoint ---
        resp = client.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        assert data["role"] == "executor"
        assert data["state"] == "Ready"

        # --- Step 2: Verify queue item was created in DB ---
        db = _ensure_db()
        row = db.execute(
            "SELECT id, project_id, ticket_id, ticket_state, status FROM queue WHERE ticket_id = ?",
            ("PRI-100",),
        ).fetchone()
        db.close()
        assert row is not None, "Queue item was not created in DB"
        queue_id, q_project, q_ticket, q_state, q_status = row
        assert q_project == "PRI"
        assert q_ticket == "PRI-100"
        assert q_state == "Ready"
        assert q_status == "pending"

        # --- Step 3: Drain the queue (this calls run_agent → ACP) ---
        _drain("PRI", mocks)

        # --- Step 4: Verify queue item status changed ---
        db = _ensure_db()
        row = db.execute("SELECT status FROM queue WHERE id = ?", (queue_id,)).fetchone()
        db.close()
        assert row[0] == "completed", f"Queue item should be 'completed', got '{row[0]}'"

        # --- Step 5: Verify ACP session was created ---
        mocks["acp"].create_session.assert_called_once()
        create_call = mocks["acp"].create_session.call_args
        assert create_call[1]["project_id"] == "PRI"

        # --- Step 6: Verify prompt was sent to ACP ---
        mocks["acp"].send_prompt.assert_called_once()
        prompt_arg = mocks["acp"].send_prompt.call_args[0][0]
        assert "@qwen please fix the login bug" in prompt_arg
        assert "Role:" in prompt_arg
        assert "executor" in prompt_arg

        # --- Step 7: Verify session was persisted to DB ---
        db = _ensure_db()
        sess_row = db.execute(
            "SELECT project_id, ticket_id, ticket_state, acp_session_id FROM sessions WHERE ticket_id = ? AND ticket_state = ?",
            ("PRI-100", "Ready"),
        ).fetchone()
        db.close()
        assert sess_row is not None, "Session was not persisted to DB"
        assert sess_row[0] == "PRI"
        assert sess_row[1] == "PRI-100"
        assert sess_row[2] == "Ready"
        assert sess_row[3]  # non-empty acp_session_id


# ---------------------------------------------------------------------------
# Integration test: role mention routing through the full pipeline
# ---------------------------------------------------------------------------

class TestRoleMentionGoldenPath:
    """A @role mention should route to the correct state and create a separate session."""

    def test_role_mention_creates_separate_session(self, integration_app):
        """@reviewer mention should route to Review state and create a Review session."""
        client, mocks = integration_app

        payload = _payload(
            comment_text="@reviewer please review class Auth",
            issue_id="PRI-200",
            summary="Code review needed",
            author_login="bob",
        )

        # Webhook should NOT call fetch_issue_state for role mentions
        resp = client.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        assert data["role"] == "reviewer"
        assert data["state"] == "Review"
        mocks["state"].assert_not_called()

        # Drain queue
        _drain("PRI", mocks)

        # Verify prompt went to reviewer
        prompt_arg = mocks["acp"].send_prompt.call_args[0][0]
        assert "reviewer" in prompt_arg
        assert "please review class Auth" in prompt_arg

        # Verify session persisted for Review state
        db = _ensure_db()
        sess_row = db.execute(
            "SELECT ticket_state, acp_session_id FROM sessions WHERE ticket_id = ?",
            ("PRI-200",),
        ).fetchone()
        db.close()
        assert sess_row is not None
        assert sess_row[0] == "Review"


# ---------------------------------------------------------------------------
# Integration test: multiple tickets get separate sessions
# ---------------------------------------------------------------------------

class TestMultipleTickets:
    """Two different tickets should get two separate sessions."""

    def test_separate_sessions_for_different_tickets(self, integration_app):
        """Two comments on different tickets should create two DB sessions."""
        client, mocks = integration_app

        # First ticket
        resp1 = client.post("/webhook/youtrack", json=_payload(
            comment_text="@qwen fix ticket one",
            issue_id="PRI-300",
            summary="Ticket one",
        ))
        assert resp1.json()["status"] == "queued"

        # Second ticket
        resp2 = client.post("/webhook/youtrack", json=_payload(
            comment_text="@qwen fix ticket two",
            issue_id="PRI-301",
            summary="Ticket two",
            timestamp="2026-10-11T14:01:00.000Z",
        ))
        assert resp2.json()["status"] == "queued"

        # Drain both
        _drain("PRI", mocks)

        # Two different tickets → two sessions in DB
        db = _ensure_db()
        rows = db.execute(
            "SELECT ticket_id, acp_session_id FROM sessions WHERE ticket_id IN ('PRI-300', 'PRI-301') ORDER BY ticket_id"
        ).fetchall()
        db.close()
        ticket_ids = [r[0] for r in rows]
        assert ticket_ids == ["PRI-300", "PRI-301"]
        # Each ticket has its own session ID
        session_ids = [r[1] for r in rows]
        assert session_ids[0] != session_ids[1]

        # create_session called once per ticket
        assert mocks["acp"].create_session.call_count == 2
        # send_prompt called once per ticket
        assert mocks["acp"].send_prompt.call_count == 2


# ---------------------------------------------------------------------------
# Integration test: session reuse for same ticket (steering simulation)
# ---------------------------------------------------------------------------

class TestSessionReuse:
    """Two comments on the same ticket should reuse the same session."""

    def test_same_ticket_reuses_session(self, integration_app):
        """Two @mentions on the same ticket should share one ACP session."""
        client, mocks = integration_app

        # First comment
        client.post("/webhook/youtrack", json=_payload(
            comment_text="@qwen first comment",
            issue_id="PRI-400",
            summary="Shared ticket",
        ))

        # Second comment (different timestamp to simulate real timing)
        client.post("/webhook/youtrack", json=_payload(
            comment_text="@qwen second comment",
            issue_id="PRI-400",
            summary="Shared ticket",
            timestamp="2026-10-11T15:01:00.000Z",
        ))

        # Drain both queue items
        _drain("PRI", mocks)

        # Session is reused — create_session called once, two prompts sent.
        assert mocks["acp"].create_session.call_count == 1
        assert mocks["acp"].send_prompt.call_count == 2

        # Only one session in DB for this ticket
        db = _ensure_db()
        sess_row = db.execute(
            "SELECT project_id, ticket_id, ticket_state, acp_session_id FROM sessions WHERE ticket_id = ? AND ticket_state = ?",
            ("PRI-400", "Ready"),
        ).fetchone()
        db.close()
        assert sess_row is not None
        assert sess_row[0] == "PRI"
        assert sess_row[1] == "PRI-400"
        assert sess_row[2] == "Ready"
        assert sess_row[3]  # non-empty acp_session_id


# ---------------------------------------------------------------------------
# Integration test: filtering drops non-actionable events
# ---------------------------------------------------------------------------

class TestFilteringIntegration:
    """Events that should be filtered must not create queue/DB entries."""

    def test_drops_non_comment_event(self, integration_app):
        """issueUpdated should be silently ignored."""
        client, mocks = integration_app

        payload = {
            "event": "issueUpdated",
            "id": "PRI-500",
            "summary": "Should be ignored",
            "project": {"key": "PRI"},
            "timestamp": "2026-10-11T16:00:00.000Z",
        }
        resp = client.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 200
        assert resp.json()["status"] == "ignored"

        # No queue items should exist
        db = _ensure_db()
        count = db.execute(
            "SELECT COUNT(*) FROM queue WHERE ticket_id = 'PRI-500'"
        ).fetchone()[0]
        db.close()
        assert count == 0

    def test_drops_agent_self_comment(self, integration_app):
        """Comments by the agent itself should be ignored."""
        client, mocks = integration_app

        payload = _payload(
            comment_text="@qwen I'm working on this",
            issue_id="PRI-501",
            summary="Agent self-comment",
            author_login="qwen",
        )
        resp = client.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 200
        assert resp.json()["status"] == "ignored"

        db = _ensure_db()
        count = db.execute(
            "SELECT COUNT(*) FROM queue WHERE ticket_id = 'PRI-501'"
        ).fetchone()[0]
        db.close()
        assert count == 0


# ---------------------------------------------------------------------------
# Integration test: queue persistence and recovery
# ---------------------------------------------------------------------------

class TestQueuePersistence:
    """Queue items should survive across drain calls and reflect correct status."""

    def test_queue_status_transitions(self, integration_app):
        """Queue items should transition: pending → running → completed."""
        client, mocks = integration_app

        # Enqueue two items
        client.post("/webhook/youtrack", json=_payload(
            comment_text="@qwen first",
            issue_id="PRI-600",
            summary="First",
        ))
        client.post("/webhook/youtrack", json=_payload(
            comment_text="@qwen second",
            issue_id="PRI-601",
            summary="Second",
            timestamp="2026-10-11T17:01:00.000Z",
        ))

        # Verify both are pending
        db = _ensure_db()
        pending = db.execute(
            "SELECT COUNT(*) FROM queue WHERE status = 'pending' AND project_id = 'PRI'"
        ).fetchone()[0]
        db.close()
        assert pending == 2

        # Drain all
        _drain("PRI", mocks)

        # All should be completed
        db = _ensure_db()
        completed = db.execute(
            "SELECT COUNT(*) FROM queue WHERE status = 'completed' AND project_id = 'PRI'"
        ).fetchone()[0]
        running = db.execute(
            "SELECT COUNT(*) FROM queue WHERE status = 'running' AND project_id = 'PRI'"
        ).fetchone()[0]
        db.close()
        assert completed == 2
        assert running == 0
