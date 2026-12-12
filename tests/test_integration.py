"""Golden-path integration tests for the webhook → queue → ACP flow.

These tests exercise the full application glue — the webhook handler, queue
drain loop, session manager, and ACP client — with only the real external
calls (YouTrack API and subprocess) mocked out.
"""

import asyncio
import json
from itertools import count
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from poker.webhook import register_webhook_routes, WEBHOOK_SECRET_HEADER
import aiosqlite
from poker.acp.session_manager import SessionManager
from poker.acp.client import ACPClient

_sess_counter = count(1)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _make_mock_acp():
    """Create an ACPClient whose subprocess-boundary methods are stubbed.

    The real constructor is used so the client's internal state stays
    consistent; only the methods that would talk to a real subprocess
    (initialize, close, create_session, send_prompt) are mocked.
    """
    acp = ACPClient(["kimi", "acp"], agent_login="integration-test")
    acp._acp_session_id = "session_test_001"

    def _create_session_side_effect(*a, **kw):
        """Return existing session_id when loading, else create a new one."""
        session_id = kw.get("session_id")
        if session_id:
            return session_id  # session load → reuse existing ID
        return f"session_mock_{next(_sess_counter)}"  # session create → new ID

    acp.initialize = AsyncMock()
    acp.close = AsyncMock()
    acp.create_session = AsyncMock(side_effect=_create_session_side_effect)
    acp.send_prompt = AsyncMock()
    return acp


def _make_mock_sm(db_path: Path, mock_acp: ACPClient) -> SessionManager:
    """Create a real SessionManager pointing at *db_path* with per-role clients."""
    sm = SessionManager(db_path)
    sm.agent_clients.update({"planner": mock_acp, "executor": mock_acp, "alice": mock_acp})
    return sm


@pytest.fixture()
def integration_app(tmp_project, db_path):
    """FastAPI app with all global state patched to use temp paths and mocks.

    Yields (client, mocks_dict) where *client* is a TestClient and *mocks_dict*
    contains references to the mocks so the caller can inspect call history.
    """
    real_acp = _make_mock_acp()
    real_sm = _make_mock_sm(db_path, real_acp)
    global _sess_counter
    _sess_counter = count(1)

    # Patch module-level globals where they are looked up by the application.
    import poker.persistence as persistence_mod
    import poker.acp.session_manager as sm_mod
    import poker.webhook as webhook_mod

    with patch.object(persistence_mod, "DB_PATH", db_path), \
         patch.object(sm_mod, "acp_session_manager", real_sm), \
         patch("poker.config.load_config") as mock_config, \
         patch.object(webhook_mod, "start_queue_worker") as mock_worker, \
         patch("poker.main.get_acp_from_app_state", return_value=real_sm):

        mock_config.return_value = {
            "acp": {"command": ["kimi", "acp"]},
            "youtrack": {"base_url": "http://localhost:8080"},
            "projects": {"PRI": str(tmp_project)},
        }

        # Initialize the database tables
        asyncio.run(persistence_mod.init_db())

        app = FastAPI()
        register_webhook_routes(app)
        # Context-managed TestClient keeps one portal (and event loop) alive
        # for the whole test: the webhook's fire-and-forget
        # ``asyncio.create_task(start_queue_worker(...))`` then actually runs
        # on that loop instead of being orphaned when a per-request portal
        # shuts down (which produced 'coroutine never awaited' warnings).
        with TestClient(app) as client:
            yield client, {
                "config": mock_config,
                "acp": real_acp,
                "session_manager": real_sm,
                "db_path": db_path,
                "role_clients": real_sm.agent_clients,
            }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _payload(event="commentAdded", comment_text="", author_login="bob",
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


async def _drain(project_id: str, session_manager):
    """Drain the queue for *project_id* with ACP dependencies injected."""
    from poker.queue import drain_queue
    await drain_queue(project_id, acp_session_manager=session_manager)


# ---------------------------------------------------------------------------
# Golden-path test: full webhook → queue → ACP session → prompt delivery
# ---------------------------------------------------------------------------

class TestGoldenPath:
    """End-to-end test: a webhook comment triggers the full pipeline."""

    @pytest.mark.asyncio
    async def test_webhook_to_acp_prompt_delivery(self, integration_app):
        """A @mention comment should flow through filtering, queueing, drain,
        session creation, and prompt delivery — with DB recording the session."""
        client, mocks = integration_app

        payload = _payload(
            comment_text="@alice please fix the login bug",
            issue_id="PRI-100",
            summary="Fix login bug",
        )

        # --- Step 1: Hit the webhook endpoint ---
        resp = await asyncio.to_thread(client.post, "/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        assert len(data["roles"]) == 1
        assert data["roles"][0]["role"] == "alice"

        # --- Step 2: Verify queue item was created in DB ---
        db = await aiosqlite.connect(str(mocks["db_path"]))
        try:
            row = await db.execute(
                "SELECT id, project_id, ticket_id, agent_login, status FROM queue WHERE ticket_id = ?",
                ("PRI-100",),
            )
            row = await row.fetchone()
            assert row is not None, "Queue item was not created in DB"
            queue_id, q_project, q_ticket, q_state, q_status = row
            assert q_project == "PRI"
            assert q_ticket == "PRI-100"
            assert q_state == "alice"
            assert q_status == "pending"
        finally:
            await db.close()

        # --- Step 3: Drain the queue (this calls run_agent → ACP) ---
        await _drain("PRI", mocks["session_manager"])

        # --- Step 4: Verify queue item status changed ---
        db = await aiosqlite.connect(str(mocks["db_path"]))
        try:
            row = await db.execute("SELECT status FROM queue WHERE id = ?", (queue_id,))
            row = await row.fetchone()
            assert row[0] == "completed", f"Queue item should be 'completed', got '{row[0]}'"
        finally:
            await db.close()

        # --- Step 5: Verify ACP session was created ---
        mocks["acp"].create_session.assert_called_once()
        create_call = mocks["acp"].create_session.call_args
        assert create_call[1]["project_id"] == "PRI"

        # --- Step 6: Verify prompt was sent to ACP ---
        mocks["acp"].send_prompt.assert_called_once()
        prompt_arg = mocks["acp"].send_prompt.call_args[0][0]
        assert "@alice please fix the login bug" in prompt_arg
        assert "Agent (you): alice" in prompt_arg
        assert "alice" in prompt_arg

        # --- Step 7: Verify session was persisted to DB ---
        db = await aiosqlite.connect(str(mocks["db_path"]))
        try:
            sess_row = await db.execute(
                "SELECT project_id, ticket_id, agent_login, acp_session_id FROM sessions WHERE ticket_id = ? AND agent_login = ?",
                ("PRI-100", "alice"),
            )
            sess_row = await sess_row.fetchone()
            assert sess_row is not None, "Session was not persisted to DB"
            assert sess_row[0] == "PRI"
            assert sess_row[1] == "PRI-100"
            assert sess_row[2] == "alice"
            assert sess_row[3]  # non-empty acp_session_id
        finally:
            await db.close()


# ---------------------------------------------------------------------------
# Integration test: multiple tickets get separate sessions
# ---------------------------------------------------------------------------

class TestMultipleTickets:
    """Two different tickets should get two separate sessions."""

    @pytest.mark.asyncio
    async def test_separate_sessions_for_different_tickets(self, integration_app):
        """Two comments on different tickets should create two DB sessions."""
        client, mocks = integration_app

        # First ticket
        resp1 = await asyncio.to_thread(client.post, "/webhook/youtrack", json=_payload(
            comment_text="@planner fix ticket one",
            issue_id="PRI-300",
            summary="Ticket one",
        ), headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})
        assert resp1.json()["status"] == "queued"

        # Second ticket
        resp2 = await asyncio.to_thread(client.post, "/webhook/youtrack", json=_payload(
            comment_text="@planner fix ticket two",
            issue_id="PRI-301",
            summary="Ticket two",
            timestamp="2026-10-11T14:01:00.000Z",
        ), headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})
        assert resp2.json()["status"] == "queued"

        # Drain both
        await _drain("PRI", mocks["session_manager"])

        # Two different tickets → two sessions in DB
        db = await aiosqlite.connect(str(mocks["db_path"]))
        try:
            rows_cursor = await db.execute(
                "SELECT ticket_id, acp_session_id FROM sessions WHERE ticket_id IN ('PRI-300', 'PRI-301') ORDER BY ticket_id"
            )
            rows = await rows_cursor.fetchall()
            ticket_ids = [r[0] for r in rows]
            assert ticket_ids == ["PRI-300", "PRI-301"]
            # Each ticket has its own session ID
            session_ids = [r[1] for r in rows]
            assert session_ids[0] != session_ids[1]

            # create_session called once per ticket
            assert mocks["acp"].create_session.call_count == 2
            # send_prompt called once per ticket
            assert mocks["acp"].send_prompt.call_count == 2
        finally:
            await db.close()


# ---------------------------------------------------------------------------
# Integration test: session reuse for same ticket (steering simulation)
# ---------------------------------------------------------------------------

class TestSessionReuse:
    """Two comments on the same ticket should reuse the same session."""

    @pytest.mark.asyncio
    async def test_same_ticket_reuses_session(self, integration_app):
        """Two @mentions on the same ticket should share one ACP session."""
        client, mocks = integration_app

        # First comment
        await asyncio.to_thread(client.post, "/webhook/youtrack", json=_payload(
            comment_text="@planner first comment",
            issue_id="PRI-400",
            summary="Shared ticket",
        ), headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})

        # Second comment (different timestamp to simulate real timing)
        await asyncio.to_thread(client.post, "/webhook/youtrack", json=_payload(
            comment_text="@planner second comment",
            issue_id="PRI-400",
            summary="Shared ticket",
            timestamp="2026-10-11T15:01:00.000Z",
        ), headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})

        # Drain both queue items
        await _drain("PRI", mocks["session_manager"])

        # Session is reused — create_session called twice (once to create,
        # once to load the existing session), two prompts sent.
        assert mocks["acp"].create_session.call_count == 2
        assert mocks["acp"].send_prompt.call_count == 2

        # Only one session in DB for this ticket
        db = await aiosqlite.connect(str(mocks["db_path"]))
        try:
            sess_row = await db.execute(
                "SELECT project_id, ticket_id, agent_login, acp_session_id FROM sessions WHERE ticket_id = ? AND agent_login = ?",
                ("PRI-400", "planner"),
            )
            sess_row = await sess_row.fetchone()
            assert sess_row is not None
            assert sess_row[0] == "PRI"
            assert sess_row[1] == "PRI-400"
            assert sess_row[2] == "planner"
            assert sess_row[3]  # non-empty acp_session_id
        finally:
            await db.close()


# ---------------------------------------------------------------------------
# Integration test: filtering drops non-actionable events
# ---------------------------------------------------------------------------

class TestFilteringIntegration:
    """Events that should be filtered must not create queue/DB entries."""

    @pytest.mark.asyncio
    async def test_drops_non_comment_event(self, integration_app):
        """issueUpdated should be silently ignored."""
        client, mocks = integration_app

        payload = {
            "event": "issueUpdated",
            "id": "PRI-500",
            "summary": "Should be ignored",
            "project": {"key": "PRI"},
            "timestamp": "2026-10-11T16:00:00.000Z",
        }
        resp = await asyncio.to_thread(client.post, "/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})
        assert resp.status_code == 200
        assert resp.json()["status"] == "ignored"

        # No queue items should exist
        db = await aiosqlite.connect(str(mocks["db_path"]))
        try:
            count_cursor = await db.execute(
                "SELECT COUNT(*) FROM queue WHERE ticket_id = 'PRI-500'"
            )
            count = await count_cursor.fetchone()
            assert count[0] == 0
        finally:
            await db.close()

    @pytest.mark.asyncio
    async def test_drops_when_no_agent_mentioned(self, integration_app):
        """Comments without any agent mention should be ignored."""
        client, mocks = integration_app

        payload = _payload(
            comment_text="just a regular comment",
            issue_id="PRI-501",
            summary="No mention",
        )
        resp = await asyncio.to_thread(client.post, "/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})
        assert resp.status_code == 200
        assert resp.json()["status"] == "ignored"

        db = await aiosqlite.connect(str(mocks["db_path"]))
        try:
            count_cursor = await db.execute(
                "SELECT COUNT(*) FROM queue WHERE ticket_id = 'PRI-501'"
            )
            count = await count_cursor.fetchone()
            assert count[0] == 0
        finally:
            await db.close()


# ---------------------------------------------------------------------------
# Integration test: queue persistence and recovery
# ---------------------------------------------------------------------------

class TestQueuePersistence:
    """Queue items should survive across drain calls and reflect correct status."""

    @pytest.mark.asyncio
    async def test_queue_status_transitions(self, integration_app):
        """Queue items should transition: pending → running → completed."""
        client, mocks = integration_app

        # Enqueue two items
        await asyncio.to_thread(client.post, "/webhook/youtrack", json=_payload(
            comment_text="@planner first",
            issue_id="PRI-600",
            summary="First",
        ), headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})
        await asyncio.to_thread(client.post, "/webhook/youtrack", json=_payload(
            comment_text="@planner second",
            issue_id="PRI-601",
            summary="Second",
            timestamp="2026-10-11T17:01:00.000Z",
        ), headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})

        # Verify both are pending
        db = await aiosqlite.connect(str(mocks["db_path"]))
        try:
            pending_cursor = await db.execute(
                "SELECT COUNT(*) FROM queue WHERE status = 'pending' AND project_id = 'PRI'"
            )
            pending = await pending_cursor.fetchone()
            assert pending[0] == 2
        finally:
            await db.close()

        # Drain all
        await _drain("PRI", mocks["session_manager"])

        # All should be completed
        db = await aiosqlite.connect(str(mocks["db_path"]))
        try:
            completed_cursor = await db.execute(
                "SELECT COUNT(*) FROM queue WHERE status = 'completed' AND project_id = 'PRI'"
            )
            completed = await completed_cursor.fetchone()
            running_cursor = await db.execute(
                "SELECT COUNT(*) FROM queue WHERE status = 'running' AND project_id = 'PRI'"
            )
            running = await running_cursor.fetchone()
            assert completed[0] == 2
            assert running[0] == 0
        finally:
            await db.close()


# ---------------------------------------------------------------------------
# Integration test: multiple mentions dispatch multiple events
# ---------------------------------------------------------------------------

class TestMultipleMentions:
    """Multiple agent mentions in one comment should dispatch multiple events."""

    @pytest.mark.asyncio
    async def test_two_mentions_create_two_queue_items(self, integration_app):
        """@alice @qwen should create two queue items with different roles."""
        client, mocks = integration_app

        payload = _payload(
            comment_text="@alice @planner work on this",
            issue_id="PRI-700",
            summary="Multi-mention",
        )
        resp = await asyncio.to_thread(client.post, "/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        assert len(data["roles"]) == 2

        # Verify two queue items in DB
        db = await aiosqlite.connect(str(mocks["db_path"]))
        try:
            rows = await db.execute(
                "SELECT agent_login FROM queue WHERE ticket_id = 'PRI-700' ORDER BY agent_login"
            )
            rows = await rows.fetchall()
            states = [r[0] for r in rows]
            assert len(states) == 2
            assert "alice" in states
            assert "planner" in states
        finally:
            await db.close()


# ---------------------------------------------------------------------------
# Regression test: mixed-case agent logins (PKR-61)
# ---------------------------------------------------------------------------

class TestMixedCaseAgentLogin:
    """An agent configured with uppercase characters in its login must
    still dispatch.

    The ACP client registry is keyed by *lowercase* login (main.py's
    lifespan builds ``agent_clients[login.lower()]``), but the webhook used
    to enqueue the original-case login that ``resolve_agent`` returns.  The
    client lookup then missed (``agent_clients.get("Planner")`` → None),
    ``run_agent`` raised RuntimeError, and the queue item was marked
    'failed'.  The fix normalizes the routing key to lowercase at the
    enqueue boundary and defensively in ``get_or_create_acp_session``; the
    prompt keeps the original-case login for display.
    """

    @pytest.mark.asyncio
    async def test_mixed_case_login_dispatches_to_acp(self, integration_app, tmp_project):
        """A comment mentioning a mixed-case-configured agent must complete."""
        client, mocks = integration_app

        # Reconfigure the project with a mixed-case agent login (the norm
        # for YouTrack logins).  Both files are rewritten because
        # .poker.user.json is merged over .poker.json and its agent entry
        # would otherwise win the login casing.  The client registry stays
        # lowercase, exactly as production builds it.
        (tmp_project / ".poker.json").write_text(json.dumps({
            "agents": [{"login": "Planner", "skills": ["youtrack", "planner"]}],
        }))
        (tmp_project / ".poker.user.json").write_text(json.dumps({
            "agents": [{"login": "Planner", "token": "perm-planner-token"}],
            "youtrack": {"auth": {"header": "X-YouTrack-Token", "token": "test-webhook-secret"}},
        }))
        from poker import config as config_mod
        config_mod.load_project_poker_config.cache_clear()

        # --- Step 1: Webhook comment mentions the agent in mixed case ---
        resp = await asyncio.to_thread(client.post, "/webhook/youtrack", json=_payload(
            comment_text="@Planner please fix the login bug",
            issue_id="PRI-800",
            summary="Mixed-case dispatch",
        ), headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"

        # --- Step 2: Drain — the item must complete, not fail ---
        await _drain("PRI", mocks["session_manager"])

        db = await aiosqlite.connect(str(mocks["db_path"]))
        try:
            row = await db.execute(
                "SELECT agent_login, status FROM queue WHERE ticket_id = ?",
                ("PRI-800",),
            )
            queue_row = await row.fetchone()
            assert queue_row is not None, "Queue item was not created in DB"
            assert queue_row[1] == "completed", (
                f"Queue item should be 'completed', got '{queue_row[1]}' — "
                "a mixed-case login missed the lowercase client registry"
            )
            # The routing key is normalized to lowercase at enqueue time
            assert queue_row[0] == "planner"

            # Session persisted under the normalized key
            sess_row = await db.execute(
                "SELECT agent_login, acp_session_id FROM sessions WHERE ticket_id = ?",
                ("PRI-800",),
            )
            sess_row = await sess_row.fetchone()
            assert sess_row is not None, "Session was not persisted to DB"
            assert sess_row[0] == "planner"
            assert sess_row[1]  # non-empty acp_session_id
        finally:
            await db.close()

        # --- Step 3: Prompt reached the ACP client; original case kept
        #             for display in the prompt ---
        mocks["acp"].send_prompt.assert_called_once()
        prompt_arg = mocks["acp"].send_prompt.call_args[0][0]
        assert "Agent (you): Planner" in prompt_arg
        assert "@Planner please fix the login bug" in prompt_arg


class TestSessionManagerLoginNormalization:
    """Defensive normalization in ``get_or_create_acp_session`` (PKR-61).

    Queue rows written before the enqueue-boundary fix — or any other caller
    passing the original-case login — must still find the client: the
    registry lookup lowercases defensively, and sessions stay keyed by the
    normalized login.
    """

    @pytest.mark.asyncio
    async def test_mixed_case_login_finds_lowercase_client(self, db_path):
        sm = SessionManager(db_path)
        mock_acp = _make_mock_acp()
        sm.agent_clients["planner"] = mock_acp  # registry keyed lowercase, as in production

        client, session_id = await sm.get_or_create_acp_session("PRI", "PRI-900", "Planner")
        assert client is mock_acp

        # The session is persisted under the normalized login, and the ID
        # handed back to the caller is the persisted one.
        from poker.persistence import get_existing_session
        acp_id = await get_existing_session("PRI", "PRI-900", "planner")
        assert acp_id == session_id


# ---------------------------------------------------------------------------
# Regression test: shared-agent session crosstalk (PKR-65)
# ---------------------------------------------------------------------------

class TestSharedAgentSessionCrosstalk:
    """An agent listed in two projects' configs shares a single ACP client,
    and the per-project locks only serialize runs *within* one project — the
    two runs interleave on the same client.

    The client used to keep a single mutable ``_acp_session_id`` field that
    ``create_session`` overwrote and ``send_prompt`` read at call time, so
    ticket A's prompt could be sent into ticket B's conversation whenever B
    acquired its session in between.  The fix threads the session ID
    explicitly: ``get_or_create_acp_session`` returns ``(client, session_id)``
    and ``send_prompt`` takes the ID as an argument.
    """

    @pytest.mark.asyncio
    async def test_send_prompt_targets_requested_session_after_clobber(self, db_path):
        """With both tickets' sessions acquired on the shared client, A's
        prompt must still be routed to A's session — not to the client's
        current-session field, which B's create_session overwrote."""
        acp = ACPClient(["kimi", "acp"], agent_login="planner")
        requests: list[tuple[str, dict]] = []
        counter = count(1)

        async def fake_request(method, params=None):
            requests.append((method, dict(params or {})))
            return {"sessionId": f"acp_sess_{next(counter)}"}

        acp._request = fake_request  # only the subprocess boundary is faked

        sm = SessionManager(db_path)
        sm.agent_clients["planner"] = acp

        with patch("poker.acp.client.get_config", return_value={"projects": {}}):
            # Ticket A (project A) acquires its session…
            _, sess_a = await sm.get_or_create_acp_session("PRJ-A", "A-1", "planner")
            # …then ticket B (project B) interleaves on the same shared
            # client and clobbers the client's current-session state.
            _, sess_b = await sm.get_or_create_acp_session("PRJ-B", "B-1", "planner")

        assert sess_a != sess_b
        # The client now points at B's conversation — the exact state that
        # used to reroute A's prompt into B's ticket.
        assert acp.acp_session_id == sess_b

        await acp.send_prompt("work on ticket A", sess_a)

        prompts = [params for (method, params) in requests if method == "session/prompt"]
        assert len(prompts) == 1
        assert prompts[0]["sessionId"] == sess_a
        assert prompts[0]["sessionId"] != sess_b

    @pytest.mark.asyncio
    async def test_run_agent_sends_acquired_session_id(self, db_path):
        """run_agent must send the prompt under the session ID it acquired —
        not under the client's mutable current-session field, which an
        interleaved run for another project could have overwritten."""
        from poker.main import run_agent
        from poker.persistence import get_existing_session

        sm = SessionManager(db_path)
        acp = _make_mock_acp()
        sm.agent_clients["planner"] = acp
        # Simulate the clobbered state left by an interleaved run.
        acp._acp_session_id = "sess_of_other_project"

        await run_agent("A-1", "work on ticket A", "PRJ-A", "planner", acp_session_manager=sm)

        acp.send_prompt.assert_called_once()
        sent_session_id = acp.send_prompt.call_args.args[1]
        persisted = await get_existing_session("PRJ-A", "A-1", "planner")
        assert sent_session_id == persisted
        assert sent_session_id != "sess_of_other_project"