"""Tests for failure modes: ACP timeouts, error paths, startup recovery, and commentUpdated events."""

import asyncio
import contextlib
import json
import sqlite3
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from poker.webhook import register_webhook_routes, WEBHOOK_SECRET_HEADER
from poker.acp.client import ACPClient
from poker import persistence as _persistence_mod


def _make_db_conn(db_path):
    """Open a sync sqlite3 connection and ensure the tables exist."""
    conn = sqlite3.connect(str(db_path))
    for stmt in _persistence_mod._SCHEMA.strip().split(";"):
        stmt = stmt.strip()
        if stmt:
            conn.execute(stmt)
    conn.commit()
    return conn


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_DEFAULT_WEBHOOK_CONFIG = {
    "agent": {"login": "qwen", "mention": "@qwen"},
    "acp": {"command": ["kimi", "acp"]},
    "youtrack": {"base_url": "http://localhost:8080"},
}

_DEFAULT_POKER_CONFIG = {
    "agents": [
        {"login": "planner", "skills": ["youtrack", "planner"]},
        {"login": "executor", "skills": ["youtrack", "coder"]},
        {"login": "alice", "skills": ["youtrack", "reviewer"]},
    ]
}


def _make_app_for_webhook(tmp_project):
    """Build a FastAPI app with webhook routes and standard mocks.

    Returns ``(app, mocks_dict)``.  The caller MUST enter the returned
    patchers as a context manager (``with mocks["_patchers"]``) before
    sending any requests — the mocks are only active inside that block.
    """
    app = FastAPI()
    register_webhook_routes(app)
    mock_acp = MagicMock()
    mock_sm = MagicMock()

    base_config = {**_DEFAULT_WEBHOOK_CONFIG, "projects": {"PRI": str(tmp_project)}}
    mock_config_p = patch("poker.webhook.get_config", return_value=base_config)
    mock_enqueue_p = patch("poker.webhook.enqueue_event", return_value=1)
    mock_worker_p = patch("poker.webhook.start_queue_worker")
    mock_acp_p = patch("poker.main.get_acp_from_app_state", return_value=mock_sm)

    return app, {
        "config": mock_config_p,
        "enqueue": mock_enqueue_p,
        "worker": mock_worker_p,
        "acp": mock_acp_p,
        "_patchers": [mock_config_p, mock_enqueue_p, mock_worker_p, mock_acp_p],
        "_mock_acp": mock_acp,
        "_mock_sm": mock_sm,
    }


def _sample_payload(event="commentAdded", comment_text="", author_login="alice",
                    issue_id="PRI-42", summary="Test issue", project_key="PRI"):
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


# ---------------------------------------------------------------------------
# ACP Timeout Tests
# ---------------------------------------------------------------------------

class TestACPTimout:
    """Test ACP client timeout behaviour on _request."""

    def test_timeout_stored_on_client(self):
        """ACPClient should store the timeout value passed at construction."""
        acp = ACPClient(["kimi", "acp"], timeout=600.0)
        assert acp._timeout == 600.0

    def test_timeout_defaults_to_300(self):
        """When no timeout is provided, the default should be 300.0."""
        acp = ACPClient(["kimi", "acp"])
        assert acp._timeout == 300.0

    def test_request_times_out(self):
        """A request that does not receive a response within the timeout should raise RuntimeError."""
        acp = ACPClient(["kimi", "acp"])
        mock_process = MagicMock()
        mock_process.stdin = MagicMock()
        mock_process.stdin.write = MagicMock()
        mock_process.stdin.drain = AsyncMock()
        acp._process = mock_process

        async def _coro():
            acp._write_loop = asyncio.get_running_loop()
            acp._lock = asyncio.Lock()
            with patch("asyncio.wait_for", side_effect=asyncio.TimeoutError):
                try:
                    await acp._request("session/prompt", {"sessionId": "test", "prompt": []})
                except RuntimeError as exc:
                    return str(exc)
            return None

        result = asyncio.run(_coro())
        assert result is not None
        assert "timed out" in result

    def test_request_timeout_cleans_up_pending(self):
        """After a timeout the pending response should be removed from _pending_responses."""
        acp = ACPClient(["kimi", "acp"])
        mock_process = MagicMock()
        mock_process.stdin = MagicMock()
        mock_process.stdin.write = MagicMock()
        mock_process.stdin.drain = AsyncMock()
        acp._process = mock_process

        async def _coro():
            acp._write_loop = asyncio.get_running_loop()
            acp._lock = asyncio.Lock()
            with patch("asyncio.wait_for", side_effect=asyncio.TimeoutError):
                try:
                    await acp._request("session/prompt", {})
                except RuntimeError:
                    pass
            # Timeout path should have removed the entry
            return len(acp._pending_responses)

        result = asyncio.run(_coro())
        assert result == 0

    def test_request_timeout_terminates_process(self):
        """A timeout should terminate the subprocess to avoid zombie processes."""
        acp = ACPClient(["kimi", "acp"])
        mock_process = MagicMock()
        mock_process.stdin = MagicMock()
        mock_process.stdin.write = MagicMock()
        mock_process.stdin.drain = AsyncMock()
        mock_process.stdout = MagicMock()
        mock_process.returncode = None
        acp._process = mock_process

        async def _coro():
            acp._write_loop = asyncio.get_running_loop()
            acp._lock = asyncio.Lock()

            # First call to wait_for (request timeout) raises;
            # second call (process terminate wait) returns normally.
            call_count = [0]

            def side_effect(*args, **kwargs):
                call_count[0] += 1
                if call_count[0] == 1:
                    raise asyncio.TimeoutError()
                return asyncio.sleep(0)

            with patch("asyncio.wait_for", side_effect=side_effect):
                try:
                    await acp._request("session/prompt", {})
                except RuntimeError:
                    pass
            return mock_process.terminate.called

        result = asyncio.run(_coro())
        assert result is True


# ---------------------------------------------------------------------------
# ACP Error Path Tests
# ---------------------------------------------------------------------------

class TestACPErrorPaths:
    """Test ACP client error handling for various failure modes."""

    def test_initialize_failure_closes_process(self):
        """If the initialize handshake fails, close() should be called to clean up the process."""
        acp = ACPClient(["kimi", "acp"])
        mock_process = MagicMock()
        mock_process.stdin = MagicMock()
        mock_process.stdout = MagicMock()
        mock_process.stdout.readline = AsyncMock(side_effect=ConnectionResetError("broken pipe"))
        mock_process.returncode = None  # ensure returncode is None so close() thinks process is alive
        mock_process.wait = AsyncMock()  # make wait() awaitable for close()

        with patch("asyncio.create_subprocess_exec", return_value=mock_process):
            with patch.object(acp, "_request", side_effect=RuntimeError("handshake failed")):
                with pytest.raises(RuntimeError, match="handshake failed"):
                    asyncio.run(acp.initialize())
                mock_process.terminate.assert_called()

    def test_send_prompt_without_session_raises(self):
        """send_prompt should raise RuntimeError if no session has been created."""
        acp = ACPClient(["kimi", "acp"])
        with pytest.raises(RuntimeError, match="No ACP session"):
            asyncio.run(acp.send_prompt("hello"))

    def test_send_prompt_propagates_request_error(self):
        """send_prompt should propagate exceptions from the underlying _request call."""
        acp = ACPClient(["kimi", "acp"])
        acp._acp_session_id = "test_session"
        acp._lock = asyncio.Lock()

        async def _coro():
            with patch.object(acp, "_request", side_effect=RuntimeError("agent error")):
                try:
                    await acp.send_prompt("hello")
                except RuntimeError as exc:
                    return str(exc)
            return None

        result = asyncio.run(_coro())
        assert result == "agent error"

    def test_read_loop_skips_bad_json(self):
        """The _read_loop should silently skip lines that are not valid JSON."""
        acp = ACPClient(["kimi", "acp"])
        acp._process = MagicMock()
        acp._process.stdout = MagicMock()
        # First call returns garbage JSON, second returns EOF.
        bad_line = b"not json at all\x00\xff"
        acp._process.stdout.readline = AsyncMock(side_effect=[bad_line, b""])
        acp._pending_responses = {}

        # Should not raise — bad lines are silently skipped.
        asyncio.run(acp._read_loop())

    def test_read_loop_handles_json_decode_error(self):
        """The _read_loop should skip lines that fail JSON decoding."""
        acp = ACPClient(["kimi", "acp"])
        acp._process = MagicMock()
        acp._process.stdout = MagicMock()
        acp._process.stdout.readline = AsyncMock(side_effect=[b"{\x00bad", b""])
        acp._pending_responses = {}

        asyncio.run(acp._read_loop())

    def test_read_loop_handles_unicode_decode_error(self):
        """The _read_loop should skip lines that fail UTF-8 decoding."""
        acp = ACPClient(["kimi", "acp"])
        acp._process = MagicMock()
        acp._process.stdout = MagicMock()
        acp._process.stdout.readline = AsyncMock(side_effect=[b"\xff\xfe", b""])
        acp._pending_responses = {}

        asyncio.run(acp._read_loop())

    def test_read_loop_sets_result_on_response(self):
        """A valid JSON-RPC response should resolve the corresponding future."""
        acp = ACPClient(["kimi", "acp"])
        acp._process = MagicMock()
        acp._process.stdout = MagicMock()
        acp._lock = asyncio.Lock()
        acp._request_id = 0

        response_msg = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"sessionId": "abc123"}}).encode()
        acp._process.stdout.readline = AsyncMock(side_effect=[response_msg, b""])

        async def _coro():
            loop = asyncio.get_running_loop()
            future = loop.create_future()

            acp._pending_responses[1] = future
            asyncio.create_task(acp._read_loop())
            await asyncio.sleep(0.05)
            return future.result() if future.done() and not future.exception() else None

        result = asyncio.run(_coro())
        assert result == {"sessionId": "abc123"}

    def test_read_loop_sets_exception_on_error_response(self):
        """A JSON-RPC response with an 'error' key should set an exception on the future."""
        acp = ACPClient(["kimi", "acp"])
        acp._process = MagicMock()
        acp._process.stdout = MagicMock()
        acp._lock = asyncio.Lock()
        acp._request_id = 0

        error_msg = json.dumps({"jsonrpc": "2.0", "id": 1, "error": "session not found"})
        acp._process.stdout.readline = AsyncMock(side_effect=[error_msg.encode(), b""])

        async def _coro():
            loop = asyncio.get_running_loop()
            future = loop.create_future()

            acp._pending_responses[1] = future
            asyncio.create_task(acp._read_loop())
            await asyncio.sleep(0.05)
            if future.done() and future.exception():
                return str(future.exception())
            return None

        result = asyncio.run(_coro())
        assert result is not None
        assert "session not found" in result

    def test_close_cancels_reader_task(self):
        """close() should cancel the reader task and set it to None."""
        acp = ACPClient(["kimi", "acp"])

        async def _coro():
            # Create a real coroutine that we can cancel
            async def dummy_reader():
                await asyncio.sleep(10)

            task = asyncio.create_task(dummy_reader())
            acp._reader_task = task
            await acp.close()
            # close() sets _reader_task to None after cancelling
            assert acp._reader_task is None
            # The original task should be cancelled
            return task.cancelled()

        result = asyncio.run(_coro())
        assert result is True

    def test_close_with_timeout_kills_process(self):
        """If the process does not exit within the timeout, close() should kill it."""
        acp = ACPClient(["kimi", "acp"])
        mock_process = MagicMock()
        mock_process.returncode = None
        mock_process.wait = AsyncMock()  # make wait() awaitable
        acp._process = mock_process
        acp._reader_task = None

        async def _coro():
            with patch("asyncio.wait_for", side_effect=asyncio.TimeoutError):
                await acp.close()
            return mock_process.kill.called

        result = asyncio.run(_coro())
        assert result is True

    @pytest.mark.asyncio
    async def test_initialize_injects_token_as_env_var(self):
        """When a token is provided, initialize() must set YOUTRACK_AGENT_TOKEN in the subprocess env."""
        acp = ACPClient(
            ["kimi", "acp"],
            agent_login="test-agent",
            token="secret-token-123",
        )
        mock_process = MagicMock()
        mock_process.stdin = MagicMock()
        mock_process.stdout = MagicMock()
        mock_process.stdin.write = MagicMock()
        mock_process.stdin.drain = AsyncMock()

        async def mock_request(method, params=None):
            if method == "initialize":
                return {"protocolVersion": 1}
            return {}

        with patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec, \
             patch.object(acp, "_request", side_effect=mock_request):
            await acp.initialize()

        # Verify create_subprocess_exec was called with env containing the token
        mock_exec.assert_called_once()
        call_kwargs = mock_exec.call_args
        env = call_kwargs.kwargs.get("env", {})
        assert env.get("YOUTRACK_AGENT_TOKEN") == "secret-token-123"

    @pytest.mark.asyncio
    async def test_initialize_without_token_does_not_set_env_var(self):
        """When no token is provided, YOUTRACK_AGENT_TOKEN must not be set."""
        acp = ACPClient(["kimi", "acp"])
        mock_process = MagicMock()
        mock_process.stdin = MagicMock()
        mock_process.stdout = MagicMock()
        mock_process.stdin.write = MagicMock()
        mock_process.stdin.drain = AsyncMock()

        async def mock_request(method, params=None):
            if method == "initialize":
                return {"protocolVersion": 1}
            return {}

        with patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec, \
             patch.object(acp, "_request", side_effect=mock_request):
            await acp.initialize()

        env = mock_exec.call_args.kwargs.get("env", {})
        assert "YOUTRACK_AGENT_TOKEN" not in env


# ---------------------------------------------------------------------------
# commentUpdated Event Tests
# ---------------------------------------------------------------------------

class TestReadLoopClassification:
    """_read_loop must classify every JSON-RPC message: known ids resolve
    their future, server→client requests get an error reply (so the agent
    can't hang waiting for one), and everything else is logged, not the
    cause of a silent hang."""

    @staticmethod
    def _make_acp(lines: list[bytes]):
        from unittest.mock import AsyncMock, MagicMock

        from poker.acp.client import ACPClient

        acp = ACPClient(["kimi", "acp"])
        process = MagicMock()
        process.stdout.readline = AsyncMock(side_effect=list(lines))
        process.stdin.write = MagicMock()
        process.stdin.drain = AsyncMock()
        acp._process = process
        return acp, process

    @pytest.mark.asyncio
    async def test_server_request_gets_error_reply(self):
        acp, process = self._make_acp([
            b'{"jsonrpc": "2.0", "id": 7, "method": "session/request_permission", "params": {}}\n',
            b'{"jsonrpc": "2.0", "id": 0, "method": "fs/read_text_file", "params": {}}\n',
            b'',
        ])
        await acp._read_loop()

        written = [w.args[0] for w in process.stdin.write.call_args_list]
        # Both server requests — including the id=0 one — get an error reply.
        assert len(written) == 2
        replies = [json.loads(line) for line in written]
        assert [r["id"] for r in replies] == [7, 0]
        assert all(r["error"]["code"] == -32601 for r in replies)
        assert all(r["jsonrpc"] == "2.0" for r in replies)

    @pytest.mark.asyncio
    async def test_unknown_response_and_notification_are_dropped_not_answered(self):
        acp, process = self._make_acp([
            b'{"jsonrpc": "2.0", "id": 99}\n',
            b'{"jsonrpc": "2.0", "method": "notifications/agent_message", "params": {}}\n',
            b'',
        ])
        await acp._read_loop()
        # Nothing to answer — no writes at all.
        process.stdin.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_known_id_still_resolves_future(self):
        acp, process = self._make_acp([
            b'{"jsonrpc": "2.0", "id": 1, "result": {"sessionId": "s1"}}\n',
            b'',
        ])
        future = asyncio.get_running_loop().create_future()
        acp._pending_responses[1] = future
        await acp._read_loop()
        assert future.result() == {"sessionId": "s1"}
        process.stdin.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_server_request_with_colliding_id_does_not_resolve_future(self):
        """A server→client request that reuses a pending client id (two
        independent counters both starting at 1 — the common implementation)
        must be answered with an error reply, and the pending future must
        only resolve when the real response arrives.  Per JSON-RPC 2.0 a
        message with both id and method is a request, never a response."""
        acp, process = self._make_acp([
            b'{"jsonrpc": "2.0", "id": 1, "method": "session/request_permission", "params": {}}\n',
            b'{"jsonrpc": "2.0", "id": 1, "result": {"stopReason": "end_turn"}}\n',
            b'',
        ])
        future = asyncio.get_running_loop().create_future()
        acp._pending_responses[1] = future
        await acp._read_loop()

        # The colliding request got an error reply, not a resolution.
        written = [json.loads(w.args[0]) for w in process.stdin.write.call_args_list]
        assert len(written) == 1
        assert written[0]["id"] == 1
        assert written[0]["error"]["code"] == -32601
        # The real response (same id, no method) resolves the future.
        assert future.done()
        assert future.result() == {"stopReason": "end_turn"}


class TestCommentUpdatedEvent:
    """Verify that the commentUpdated event is handled the same as commentAdded."""

    def test_comment_updated_is_not_dropped(self, tmp_project):
        """commentUpdated events should be processed, not silently dropped."""
        app = FastAPI()
        register_webhook_routes(app)
        mock_acp = MagicMock()
        mock_sm = MagicMock()

        with patch("poker.webhook.get_config", return_value={
                "agent": {"login": "planner", "mention": "@planner"},
                "acp": {"command": ["kimi", "acp"]},
                "youtrack": {"base_url": "http://localhost:8080"},
                "projects": {"PRI": str(tmp_project)},
            }), \
             patch("poker.webhook.enqueue_event", return_value=1), \
             patch("poker.webhook.start_queue_worker"), \
             patch("poker.main.get_acp_from_app_state", return_value=mock_sm):
            client = TestClient(app)

            payload = _sample_payload(
                event="commentUpdated",
                comment_text="@planner I updated my comment",
                issue_id="PRI-100",
            )
            resp = client.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "queued"
            assert data["event"] == "commentUpdated"

    def test_comment_updated_enqueues_with_correct_data(self, tmp_project):
        """commentUpdated should enqueue with the same data shape as commentAdded."""
        app = FastAPI()
        register_webhook_routes(app)
        mock_acp = MagicMock()
        mock_sm = MagicMock()

        with patch("poker.webhook.get_config", return_value={
                "agent": {"login": "planner", "mention": "@planner"},
                "acp": {"command": ["kimi", "acp"]},
                "youtrack": {"base_url": "http://localhost:8080"},
                "projects": {"PRI": str(tmp_project)},
            }), \
             patch("poker.webhook.enqueue_event", return_value=1) as mock_enqueue, \
             patch("poker.webhook.start_queue_worker") as mock_worker, \
             patch("poker.main.get_acp_from_app_state", return_value=mock_sm):
            client = TestClient(app)

            payload = _sample_payload(
                event="commentUpdated",
                comment_text="@planner updated description",
                issue_id="PRI-200",
                summary="Updated issue",
            )
            resp = client.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})
            assert resp.status_code == 200

            # Verify enqueue was called with correct arguments
            call_args = mock_enqueue.call_args
            assert call_args[0][0] == "PRI"
            assert call_args[0][1] == "PRI-200"
            assert call_args[0][2] == "planner"
            assert call_args[0][4] == "pending"

    def test_comment_updated_skips_fetch_issue_state_for_role_mention(self, tmp_project):
        """commentUpdated with an agent mention should not call fetch_issue_state."""
        app, mocks = _make_app_for_webhook(tmp_project)
        with contextlib.ExitStack() as stack:
            for p in mocks["_patchers"]:
                stack.enter_context(p)
            client = TestClient(app)

            payload = _sample_payload(
                event="commentUpdated",
                comment_text="@alice updated the PR",
                author_login="bob",
                issue_id="PRI-300",
            )
            resp = client.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "queued"
            assert len(data["roles"]) == 1
            assert data["roles"][0]["role"] == "alice"

    def test_comment_updated_drops_agent_self_comment(self, tmp_project):
        """commentUpdated by the agent itself should be ignored with correct reason."""
        app = FastAPI()
        register_webhook_routes(app)
        mock_acp = MagicMock()
        mock_sm = MagicMock()

        with patch("poker.webhook.get_config", return_value={
                "agent": {"login": "planner", "mention": "@planner"},
                "acp": {"command": ["kimi", "acp"]},
                "youtrack": {"base_url": "http://localhost:8080"},
                "projects": {"PRI": str(tmp_project)},
            }), \
             patch("poker.webhook.enqueue_event", return_value=1), \
             patch("poker.webhook.start_queue_worker"), \
             patch("poker.main.get_acp_from_app_state", return_value=mock_sm):
            client = TestClient(app)

            payload = _sample_payload(
                event="commentUpdated",
                comment_text="@planner I'm handling this",
                author_login="planner",
                issue_id="PRI-400",
            )
            resp = client.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "ignored"
            assert data["reason"] == "all mentioned agents are the comment author"

    def test_comment_updated_drops_non_mentioned(self, tmp_project):
        """commentUpdated without agent mention should be ignored."""
        app, mocks = _make_app_for_webhook(tmp_project)
        with contextlib.ExitStack() as stack:
            for p in mocks["_patchers"]:
                stack.enter_context(p)
            client = TestClient(app)

            payload = _sample_payload(
                event="commentUpdated",
                comment_text="just updating the description",
                issue_id="PRI-500",
            )
            resp = client.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "ignored"
            assert data["reason"] == "no agent mentioned"

    def test_comment_updated_kicks_queue_worker(self, tmp_project):
        """commentUpdated should kick off the queue worker like commentAdded."""
        app = FastAPI()
        register_webhook_routes(app)
        mock_acp = MagicMock()
        mock_sm = MagicMock()

        with patch("poker.webhook.get_config", return_value={
                "agent": {"login": "planner", "mention": "@planner"},
                "acp": {"command": ["kimi", "acp"]},
                "youtrack": {"base_url": "http://localhost:8080"},
                "projects": {"PRI": str(tmp_project)},
            }), \
             patch("poker.webhook.enqueue_event", return_value=1), \
             patch("poker.webhook.start_queue_worker") as mock_worker, \
             patch("poker.main.get_acp_from_app_state", return_value=mock_sm):
            client = TestClient(app)

            payload = _sample_payload(
                event="commentUpdated",
                comment_text="@planner updated this",
                issue_id="PRI-600",
            )
            resp = client.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: "test-webhook-secret"})
            assert resp.status_code == 200
            assert mock_worker.call_count == 1
            assert mock_worker.call_args[0][0] == "PRI"


# ---------------------------------------------------------------------------
# Startup Recovery Tests
# ---------------------------------------------------------------------------

class TestStartupRecovery:
    """Test recover_pending_queue startup behaviour."""

    def test_recovers_pending_items(self, tmp_project, db_path):
        """recover_pending_queue should pick up pending queue items and start drain tasks."""
        import poker.persistence as persistence_mod
        import poker.queue as queue_mod

        original_db_path = persistence_mod.DB_PATH
        persistence_mod.DB_PATH = db_path

        try:
            # Set up database with a pending item
            conn = _make_db_conn(db_path)
            conn.execute(
                "INSERT INTO queue (project_id, ticket_id, agent_login, prompt, status, enqueued_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("PRI", "PRI-1", "planner", "recovery prompt", "pending", "2026-01-01T00:00:00Z"),
            )
            conn.commit()
            conn.close()

            # Patch drain_queue to avoid actually running the agent
            with patch.object(queue_mod, "drain_queue") as mock_drain:
                asyncio.run(queue_mod.recover_pending_queue())
                mock_drain.assert_called_once_with("PRI")
        finally:
            persistence_mod.DB_PATH = original_db_path

    def test_recovers_running_items(self, tmp_project, db_path):
        """recover_pending_queue should also pick up running items (from a crash)."""
        import poker.persistence as persistence_mod
        import poker.queue as queue_mod

        original_db_path = persistence_mod.DB_PATH
        persistence_mod.DB_PATH = db_path

        try:
            conn = _make_db_conn(db_path)
            conn.execute(
                "INSERT INTO queue (project_id, ticket_id, agent_login, prompt, status, enqueued_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("PRI", "PRI-2", "alice", "crash recovery prompt", "running", "2026-01-01T00:00:00Z"),
            )
            conn.commit()
            conn.close()

            with patch.object(queue_mod, "drain_queue") as mock_drain:
                asyncio.run(queue_mod.recover_pending_queue())
                mock_drain.assert_called_once_with("PRI")
        finally:
            persistence_mod.DB_PATH = original_db_path

    def test_no_pending_items_skips_recovery(self, tmp_project, db_path):
        """If there are no pending or running items, recovery should do nothing."""
        import poker.persistence as persistence_mod
        import poker.queue as queue_mod

        original_db_path = persistence_mod.DB_PATH
        persistence_mod.DB_PATH = db_path

        try:
            # Empty DB — no queue items at all
            with patch.object(queue_mod, "drain_queue") as mock_drain:
                asyncio.run(queue_mod.recover_pending_queue())
                mock_drain.assert_not_called()
        finally:
            persistence_mod.DB_PATH = original_db_path

    def test_recovers_multiple_projects(self, tmp_project, db_path):
        """Multiple projects with pending items should each get a drain task."""
        import poker.persistence as persistence_mod
        import poker.queue as queue_mod

        original_db_path = persistence_mod.DB_PATH
        persistence_mod.DB_PATH = db_path

        try:
            conn = _make_db_conn(db_path)
            conn.execute(
                "INSERT INTO queue (project_id, ticket_id, agent_login, prompt, status, enqueued_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("PRI", "PRI-1", "planner", "prompt 1", "pending", "2026-01-01T00:00:00Z"),
            )
            conn.execute(
                "INSERT INTO queue (project_id, ticket_id, agent_login, prompt, status, enqueued_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("SEC", "SEC-1", "executor", "prompt 2", "pending", "2026-01-01T00:00:00Z"),
            )
            conn.commit()
            conn.close()

            with patch.object(queue_mod, "drain_queue") as mock_drain:
                asyncio.run(queue_mod.recover_pending_queue())
                assert mock_drain.call_count == 2
                calls = {c[0][0] for c in mock_drain.call_args_list}
                assert calls == {"PRI", "SEC"}
        finally:
            persistence_mod.DB_PATH = original_db_path

    def test_recovery_resets_running_to_pending(self, tmp_project, db_path):
        """drain_queue should reset running items to pending at the start of a drain loop."""
        import poker.persistence as persistence_mod
        import poker.main as main_mod
        import poker.queue as queue_mod

        original_db_path = persistence_mod.DB_PATH
        persistence_mod.DB_PATH = db_path

        try:
            conn = _make_db_conn(db_path)
            conn.execute(
                "INSERT INTO queue (project_id, ticket_id, agent_login, prompt, status, enqueued_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("PRI", "PRI-1", "planner", "crash prompt", "running", "2026-01-01T00:00:00Z"),
            )
            conn.commit()
            conn.close()

            # Patch run_agent to avoid actually running the agent
            with patch.object(main_mod, "run_agent") as mock_run:
                mock_run.side_effect = Exception("simulated failure")
                with patch.object(queue_mod, "start_queue_worker"):
                    # Need to patch _get_lock_manager to avoid real lock
                    mock_lock = AsyncMock()
                    mock_lock.__aenter__ = AsyncMock()
                    mock_lock.__aexit__ = AsyncMock()
                    with patch.object(queue_mod, "_get_lock_manager") as mock_mgr:
                        mock_mgr.return_value.get_lock = AsyncMock(return_value=mock_lock)
                        asyncio.run(queue_mod.drain_queue("PRI"))

            # After drain, the item should be 'failed' (not 'running')
            conn = _make_db_conn(db_path)
            row = conn.execute(
                "SELECT status FROM queue WHERE ticket_id = 'PRI-1'"
            ).fetchone()
            conn.close()
            assert row[0] == "failed"
        finally:
            persistence_mod.DB_PATH = original_db_path


# ---------------------------------------------------------------------------
# Queue Drain Error Path Tests
# ---------------------------------------------------------------------------

class TestQueueDrainErrorPaths:
    """Test queue drain behaviour when agent execution fails."""

    def test_drain_marks_failed_and_continues(self, tmp_project, db_path):
        """When run_agent raises, the queue item should be marked failed and drain should continue to the next."""
        import poker.persistence as persistence_mod
        import poker.main as main_mod
        import poker.queue as queue_mod

        original_db_path = persistence_mod.DB_PATH
        persistence_mod.DB_PATH = db_path

        try:
            conn = _make_db_conn(db_path)
            conn.execute(
                "INSERT INTO queue (project_id, ticket_id, agent_login, prompt, status, enqueued_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("PRI", "PRI-1", "planner", "bad prompt", "pending", "2026-01-01T00:00:00Z"),
            )
            conn.execute(
                "INSERT INTO queue (project_id, ticket_id, agent_login, prompt, status, enqueued_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("PRI", "PRI-2", "executor", "good prompt", "pending", "2026-01-01T00:00:00Z"),
            )
            conn.commit()
            conn.close()

            mock_run = AsyncMock(side_effect=RuntimeError("agent crashed"))

            with patch.object(main_mod, "run_agent", mock_run):
                with patch.object(queue_mod, "start_queue_worker"):
                    mock_lock = AsyncMock()
                    mock_lock.__aenter__ = AsyncMock()
                    mock_lock.__aexit__ = AsyncMock()
                    with patch.object(queue_mod, "_get_lock_manager") as mock_mgr:
                        mock_mgr.return_value.get_lock = AsyncMock(return_value=mock_lock)
                        asyncio.run(queue_mod.drain_queue("PRI"))

            # First item failed, second item should be processed (and also fail)
            assert mock_run.call_count == 2

            conn = _make_db_conn(db_path)
            rows = conn.execute(
                "SELECT ticket_id, status FROM queue WHERE project_id = 'PRI' ORDER BY ticket_id"
            ).fetchall()
            conn.close()
            statuses = {r[0]: r[1] for r in rows}
            assert statuses["PRI-1"] == "failed"
            assert statuses["PRI-2"] == "failed"

        finally:
            persistence_mod.DB_PATH = original_db_path

    def test_drain_empty_queue_exits_cleanly(self, tmp_project, db_path):
        """An empty queue should cause drain to exit immediately without errors."""
        import poker.persistence as persistence_mod
        import poker.queue as queue_mod

        original_db_path = persistence_mod.DB_PATH
        persistence_mod.DB_PATH = db_path

        try:
            # DB exists but is empty
            with patch.object(queue_mod, "start_queue_worker"):
                mock_lock = AsyncMock()
                mock_lock.__aenter__ = AsyncMock()
                mock_lock.__aexit__ = AsyncMock()
                with patch.object(queue_mod, "_get_lock_manager") as mock_mgr:
                    mock_mgr.return_value.get_lock = AsyncMock(return_value=mock_lock)
                    # Should not raise
                    asyncio.run(queue_mod.drain_queue("PRI"))
        finally:
            persistence_mod.DB_PATH = original_db_path

    def test_drain_resets_running_to_pending_before_processing(self, tmp_project, db_path):
        """drain_queue should reset running items to pending before starting to drain."""
        import poker.persistence as persistence_mod
        import poker.queue as queue_mod

        original_db_path = persistence_mod.DB_PATH
        persistence_mod.DB_PATH = db_path

        try:
            conn = _make_db_conn(db_path)
            conn.execute(
                "INSERT INTO queue (project_id, ticket_id, agent_login, prompt, status, enqueued_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("PRI", "PRI-1", "planner", "recovery prompt", "running", "2026-01-01T00:00:00Z"),
            )
            conn.commit()
            conn.close()

            with patch.object(queue_mod, "start_queue_worker"):
                mock_lock = AsyncMock()
                mock_lock.__aenter__ = AsyncMock()
                mock_lock.__aexit__ = AsyncMock()
                with patch.object(queue_mod, "_get_lock_manager") as mock_mgr:
                    mock_mgr.return_value.get_lock = AsyncMock(return_value=mock_lock)
                    asyncio.run(queue_mod.drain_queue("PRI"))

            # After drain, the previously-running item should have been processed
            # (it was pending after reset, then drained and marked failed due to missing run_agent)
            conn = _make_db_conn(db_path)
            row = conn.execute(
                "SELECT status FROM queue WHERE ticket_id = 'PRI-1'"
            ).fetchone()
            conn.close()
            assert row[0] in ("completed", "failed")
        finally:
            persistence_mod.DB_PATH = original_db_path
