"""Tests for failure modes: ACP timeouts, error paths, startup recovery, and commentUpdated events."""

import asyncio
import contextlib
import json
import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from poker import persistence as persistence_mod
from poker import queue as queue_mod
from poker.webhook import register_webhook_routes, WEBHOOK_SECRET_HEADER
from poker.acp.client import ACPClient


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_DEFAULT_WEBHOOK_CONFIG = {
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

    Returns ``(app, mocks)``.  ``mocks`` maps short names to ``patch``
    objects; callers MUST enter them with a ``contextlib.ExitStack`` before
    sending any requests — the mocks are only active inside that block.
    Tests that need to inspect a mock enter it by name:
    ``mock_enqueue = stack.enter_context(mocks["enqueue"])``.
    """
    app = FastAPI()
    register_webhook_routes(app)
    mock_sm = MagicMock()

    base_config = {**_DEFAULT_WEBHOOK_CONFIG, "projects": {"PRI": str(tmp_project)}}
    return app, {
        "config": patch("poker.webhook.get_config", return_value=base_config),
        "enqueue": patch("poker.webhook.enqueue_event", return_value=1),
        "worker": patch("poker.webhook.start_queue_worker"),
        "acp": patch("poker.main.get_acp_from_app_state", return_value=mock_sm),
    }


async def _recover_and_settle():
    """Run startup recovery, then await the drain tasks it spawns.

    ``recover_pending_queue()`` starts workers via ``start_queue_worker``;
    tests must gather the spawned tasks before the event loop closes or the
    recovered drains never run to completion.
    """
    await queue_mod.recover_pending_queue()
    others = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    await asyncio.gather(*others, return_exceptions=True)


def _queue_statuses(db_path, project_id="PRI"):
    """Return ``{ticket_id: status}`` for a project's queue rows."""
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT ticket_id, status FROM queue WHERE project_id = ? ORDER BY ticket_id",
            (project_id,),
        ).fetchall()
    finally:
        conn.close()
    return {r[0]: r[1] for r in rows}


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

            # First call to wait_for (request timeout) raises; the second
            # call (the terminate grace period in _terminate_process)
            # returns normally, as if the process exited on SIGTERM.
            call_count = [0]

            async def side_effect(*args, **kwargs):
                call_count[0] += 1
                if call_count[0] == 1:
                    raise asyncio.TimeoutError()
                return None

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
        """send_prompt should raise RuntimeError when given no session ID."""
        acp = ACPClient(["kimi", "acp"])
        with pytest.raises(RuntimeError, match="No ACP session"):
            asyncio.run(acp.send_prompt("hello", ""))

    def test_send_prompt_propagates_request_error(self):
        """send_prompt should propagate exceptions from the underlying _request call."""
        acp = ACPClient(["kimi", "acp"])
        acp._lock = asyncio.Lock()

        async def _coro():
            with patch.object(acp, "_request", side_effect=RuntimeError("agent error")):
                try:
                    await acp.send_prompt("hello", "test_session")
                except RuntimeError as exc:
                    return str(exc)
            return None

        result = asyncio.run(_coro())
        assert result == "agent error"

    @pytest.mark.parametrize(
        "bad_line",
        [
            b"plain text, not json",  # valid UTF-8, fails JSON parsing
            b"{\x00bad",              # truncated JSON
            b"\xff\xfe",              # not valid UTF-8 at all
        ],
        ids=["bad-json", "truncated-json", "invalid-utf8"],
    )
    def test_read_loop_skips_undecodable_lines(self, bad_line):
        """Unparseable lines are skipped and the loop keeps reading.

        A valid response following the garbage line must still resolve its
        future — skipping a bad line must neither abort nor stall the loop.
        """
        acp = ACPClient(["kimi", "acp"])
        acp._process = MagicMock()
        acp._process.stdout = MagicMock()
        good = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}).encode()
        acp._process.stdout.readline = AsyncMock(side_effect=[bad_line, good, b""])
        acp._pending_responses = {}

        async def _coro():
            future = asyncio.get_running_loop().create_future()
            acp._pending_responses[1] = future
            await acp._read_loop()
            return future.result()

        assert asyncio.run(_coro()) == {"ok": True}

    @pytest.mark.asyncio
    async def test_read_loop_sets_exception_on_error_response(self):
        """A JSON-RPC response with an 'error' key sets an exception on the future."""
        acp = ACPClient(["kimi", "acp"])
        acp._process = MagicMock()
        acp._process.stdout = MagicMock()
        error_msg = json.dumps({"jsonrpc": "2.0", "id": 1, "error": "session not found"}).encode()
        acp._process.stdout.readline = AsyncMock(side_effect=[error_msg, b""])

        future = asyncio.get_running_loop().create_future()
        acp._pending_responses[1] = future
        await acp._read_loop()

        assert future.done()
        exc = future.exception()
        assert exc is not None
        assert "session not found" in str(exc)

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
            async def timeout_side_effect(awaitable, *args, **kwargs):
                # The real wait_for drives its argument; consume it here so the
                # coroutine passed by _terminate_process is not orphaned
                # (an un-awaited coroutine triggers a warning when collected).
                if asyncio.iscoroutine(awaitable):
                    await awaitable
                raise asyncio.TimeoutError

            with patch("asyncio.wait_for", side_effect=timeout_side_effect):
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
        mock_process.stdout.readline = AsyncMock(side_effect=[b""])  # clean EOF for the reader task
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
        mock_process.stdout.readline = AsyncMock(side_effect=[b""])  # clean EOF for the reader task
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

class TestReaderExitFailsPendingRequests:
    """When the reader loop exits — subprocess EOF, a crashed read loop
    (e.g. the 64 KB readline ValueError of PKR-59), or termination — every
    pending request must fail fast instead of hanging until acp.timeout
    (hours in production) while the drain loop holds the project lock."""

    @staticmethod
    def _make_client(readline):
        """Build an ACPClient with mocked stdio and the given readline behaviour."""
        acp = ACPClient(["kimi", "acp"], timeout=30)
        mock_process = MagicMock()
        mock_process.stdin = MagicMock()
        mock_process.stdin.write = MagicMock()
        mock_process.stdin.drain = AsyncMock()
        mock_process.stdout = MagicMock()
        mock_process.stdout.readline = readline
        mock_process.returncode = None
        mock_process.wait = AsyncMock()
        acp._process = mock_process
        acp._write_loop = asyncio.get_running_loop()
        acp._lock = asyncio.Lock()
        acp._reader_task = asyncio.create_task(acp._read_loop())
        return acp, mock_process

    @staticmethod
    async def _wait_for_registration(acp, expect=1):
        """Yield until *expect* request futures are registered."""
        for _ in range(200):
            if len(acp._pending_responses) >= expect:
                return
            await asyncio.sleep(0.01)
        raise AssertionError("request future was never registered")

    @pytest.mark.asyncio
    async def test_eof_fails_pending_request_fast(self):
        """A subprocess dying mid-request (EOF) fails the pending future
        promptly — the client timeout is 30 s, the failure must arrive in
        well under that, not via the timeout path."""
        keep = asyncio.Event()

        async def readline():
            await keep.wait()  # subprocess looks alive…
            return b""          # …then exits: EOF

        acp, _ = self._make_client(readline)
        request = asyncio.create_task(acp._request("session/prompt", {"sessionId": "s1"}))
        await self._wait_for_registration(acp)

        keep.set()  # EOF

        with pytest.raises(RuntimeError, match="connection lost"):
            # Generous vs. the ms-scale event-driven failure, tiny vs. the
            # 30 s client timeout: on the unfixed code this raises
            # TimeoutError (the future is orphaned) instead.
            await asyncio.wait_for(request, timeout=5)

    @pytest.mark.asyncio
    async def test_reader_crash_fails_pending_request_fast(self):
        """A read loop killed by an exception (simulating asyncio's 64 KB
        readline limit, PKR-59) fails pending futures the same way as EOF,
        and the reader task must not die holding an unretrieved exception."""
        crash = asyncio.Event()

        async def readline():
            await crash.wait()
            raise ValueError("Separator is found, but chunk is longer than limit")

        acp, _ = self._make_client(readline)
        request = asyncio.create_task(acp._request("session/prompt", {"sessionId": "s1"}))
        await self._wait_for_registration(acp)

        crash.set()  # readline explodes

        with pytest.raises(RuntimeError, match="connection lost"):
            await asyncio.wait_for(request, timeout=5)

        # The reader consumed its own exception — it exits cleanly, so a
        # later close()/_terminate_process() cannot re-raise it.
        reader_task = acp._reader_task
        assert reader_task is not None and reader_task.done()
        assert not reader_task.cancelled()
        reader_task.result()  # must not raise

    @pytest.mark.asyncio
    async def test_request_timeout_terminates_and_fails_other_pending(self):
        """When one request times out and terminates the client, other
        in-flight requests on the same client fail fast instead of hanging
        behind it (clients are shared across projects, so concurrent
        _request calls are real)."""
        keep = asyncio.Event()

        async def readline():
            await keep.wait()  # both requests block on a "live" subprocess
            return b""

        acp, mock_process = self._make_client(readline)

        # Patch before the tasks exist: task_a (created first) reaches
        # wait_for first, so its wait is the one we force into a timeout.
        # The forced timeout waits until request B has also registered, so
        # B is genuinely in flight when the termination sweep runs.
        real_wait_for = asyncio.wait_for
        forced = {"done": False}

        async def patched_wait_for(awaitable, timeout=None):
            if not forced["done"]:
                forced["done"] = True
                while len(acp._pending_responses) < 2:
                    await asyncio.sleep(0.01)
                raise asyncio.TimeoutError
            return await real_wait_for(awaitable, timeout)

        task_a = asyncio.create_task(acp._request("session/new", {}))
        task_b = asyncio.create_task(acp._request("session/prompt", {"sessionId": "s1"}))
        with patch("asyncio.wait_for", side_effect=patched_wait_for):
            exc_a, exc_b = await asyncio.gather(task_a, task_b, return_exceptions=True)

        # gather preserves task order; A's own timeout message names its method.
        assert isinstance(exc_a, RuntimeError) and "session/new" in str(exc_a)
        assert "timed out" in str(exc_a), f"expected timeout for session/new, got {exc_a!r}"
        # B must fail because the connection was terminated — not via its
        # own 30 s timeout (which would arrive as TimeoutError).
        assert isinstance(exc_b, RuntimeError), f"expected RuntimeError for B, got {exc_b!r}"
        assert "connection lost" in str(exc_b), f"got {exc_b!r}"
        assert mock_process.terminate.called

    @pytest.mark.asyncio
    async def test_normal_flow_and_clean_shutdown_unaffected(self):
        """Preservation: a normal response still resolves its future, and
        closing a healthy client with a blocked reader cleans up without
        spurious failures."""
        keep_alive = asyncio.Event()
        lines = iter([json.dumps(
            {"jsonrpc": "2.0", "id": 1, "result": {"stopReason": "end_turn"}}
        ).encode()])

        async def readline():
            try:
                return next(lines)
            except StopIteration:
                await keep_alive.wait()  # subprocess stays alive
                return b""

        acp, mock_process = self._make_client(readline)
        response = await asyncio.wait_for(acp._request("session/prompt", {"sessionId": "s1"}), timeout=5)
        assert response == {"stopReason": "end_turn"}

        await acp.close()  # cancels the blocked reader; must not raise
        assert acp._reader_task is None
        assert mock_process.terminate.called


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
        app, mocks = _make_app_for_webhook(tmp_project)
        with contextlib.ExitStack() as stack:
            for p in mocks.values():
                stack.enter_context(p)
            with TestClient(app) as client:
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
        app, mocks = _make_app_for_webhook(tmp_project)
        with contextlib.ExitStack() as stack:
            stack.enter_context(mocks["config"])
            mock_enqueue = stack.enter_context(mocks["enqueue"])
            stack.enter_context(mocks["worker"])
            stack.enter_context(mocks["acp"])
            with TestClient(app) as client:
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

    def test_comment_updated_drops_agent_self_comment(self, tmp_project):
        """commentUpdated by the agent itself should be ignored with correct reason."""
        app, mocks = _make_app_for_webhook(tmp_project)
        with contextlib.ExitStack() as stack:
            for p in mocks.values():
                stack.enter_context(p)
            with TestClient(app) as client:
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
            for p in mocks.values():
                stack.enter_context(p)
            with TestClient(app) as client:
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
        app, mocks = _make_app_for_webhook(tmp_project)
        with contextlib.ExitStack() as stack:
            stack.enter_context(mocks["config"])
            stack.enter_context(mocks["enqueue"])
            mock_worker = stack.enter_context(mocks["worker"])
            stack.enter_context(mocks["acp"])
            with TestClient(app) as client:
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
    """recover_pending_queue must restart drains for projects with work left
    over from a previous run — asserted through the real drain loop's
    observable DB effects, not mock call counts."""

    @pytest.mark.asyncio
    async def test_recovers_pending_items(self, tmp_project, db_path):
        """A pending item from a previous run is dequeued and completed."""
        import poker.main as main_mod

        await persistence_mod.init_db()
        await persistence_mod.enqueue_event("PRI", "PRI-1", "planner", "recovery prompt")

        with patch.object(main_mod, "run_agent", AsyncMock()) as mock_run:
            await _recover_and_settle()

        mock_run.assert_called_once()
        args = mock_run.call_args[0]
        assert args[0] == "PRI-1"    # ticket_id
        assert args[2] == "PRI"      # project_id
        assert args[3] == "planner"  # agent_login
        assert _queue_statuses(db_path) == {"PRI-1": "completed"}

    @pytest.mark.asyncio
    async def test_recovers_running_items(self, tmp_project, db_path):
        """Items left 'running' by a crash are reset, re-drained, and completed.

        Without the reset an item would stay 'running' forever and never be
        dequeued — so run_agent running at all proves the reset works.
        """
        import poker.main as main_mod

        await persistence_mod.init_db()
        await persistence_mod.enqueue_event(
            "PRI", "PRI-2", "alice", "crash recovery prompt", status="running"
        )

        with patch.object(main_mod, "run_agent", AsyncMock()) as mock_run:
            await _recover_and_settle()

        mock_run.assert_called_once()
        assert _queue_statuses(db_path) == {"PRI-2": "completed"}

    @pytest.mark.asyncio
    async def test_no_pending_items_skips_recovery(self, tmp_project, db_path):
        """If there are no pending or running items, recovery does nothing."""
        import poker.main as main_mod

        await persistence_mod.init_db()

        with patch.object(main_mod, "run_agent", AsyncMock()) as mock_run:
            await _recover_and_settle()

        mock_run.assert_not_called()
        assert _queue_statuses(db_path) == {}

    @pytest.mark.asyncio
    async def test_recovers_multiple_projects(self, tmp_project, db_path):
        """Multiple projects with pending items should each get a drain."""
        import poker.main as main_mod

        await persistence_mod.init_db()
        await persistence_mod.enqueue_event("PRI", "PRI-1", "planner", "prompt 1")
        await persistence_mod.enqueue_event("SEC", "SEC-1", "executor", "prompt 2")

        with patch.object(main_mod, "run_agent", AsyncMock()) as mock_run:
            await _recover_and_settle()

        assert mock_run.call_count == 2
        projects = {c[0][2] for c in mock_run.call_args_list}
        assert projects == {"PRI", "SEC"}
        assert _queue_statuses(db_path, "PRI") == {"PRI-1": "completed"}
        assert _queue_statuses(db_path, "SEC") == {"SEC-1": "completed"}

    @pytest.mark.asyncio
    async def test_recovered_item_that_fails_is_marked_failed(self, tmp_project, db_path):
        """A recovered item whose agent run fails ends 'failed', not stuck 'running'."""
        import poker.main as main_mod

        await persistence_mod.init_db()
        await persistence_mod.enqueue_event(
            "PRI", "PRI-1", "planner", "crash prompt", status="running"
        )

        with patch.object(
            main_mod, "run_agent", AsyncMock(side_effect=Exception("simulated failure"))
        ):
            await _recover_and_settle()

        assert _queue_statuses(db_path) == {"PRI-1": "failed"}

    @pytest.mark.asyncio
    async def test_recovery_workers_are_tracked_and_cancelled_without_respawn(
        self, tmp_project, db_path
    ):
        """Recovery workers must be registered so shutdown can cancel them.

        PKR-64: ``recover_pending_queue`` used to spawn bare
        ``asyncio.create_task(drain_queue(pid))`` tasks that never entered
        ``_queue_workers``.  The lifespan shutdown loop cancels exactly the
        registered tasks, so recovery workers kept running while the ACP
        clients and the database were being closed underneath them.
        Registered workers must also honour the cancellation guard: a
        cancelled recovery worker does not respawn — leftover pending items
        survive to the next startup's recovery instead.
        """
        import poker.main as main_mod

        await persistence_mod.init_db()
        await persistence_mod.enqueue_event("PRI", "PRI-64", "planner", "first prompt")
        await persistence_mod.enqueue_event("PRI", "PRI-65", "planner", "second prompt")

        in_run_agent = asyncio.Event()

        async def blocking_run_agent(*args, **kwargs):
            in_run_agent.set()
            await asyncio.Event().wait()  # stand in for a long agent turn

        strays: list[asyncio.Task] = []
        try:
            with patch.object(main_mod, "run_agent", blocking_run_agent):
                await queue_mod.recover_pending_queue()
                await in_run_agent.wait()  # recovery worker holds the project lock

                # Snapshot every still-running drain task — tracked or not —
                # so the test can always clean them up.
                strays = [
                    t for t in asyncio.all_tasks()
                    if t is not asyncio.current_task() and not t.done()
                ]

                assert "PRI" in queue_mod._queue_workers, (
                    "recovery worker is untracked — the shutdown cancel loop "
                    "iterates _queue_workers and would miss it"
                )

                worker = queue_mod._queue_workers["PRI"]
                worker.cancel()  # simulate the lifespan shutdown cancel loop
                with pytest.raises(asyncio.CancelledError):
                    await worker
        finally:
            for task in list(queue_mod._queue_workers.values()):
                if isinstance(task, asyncio.Task) and not task.done():
                    task.cancel()
            queue_mod._queue_workers.clear()
            for task in strays:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*strays, return_exceptions=True)

        # Cancellation guard: no respawn storm against closed resources;
        # PRI-65 stays pending for the next startup's recovery.
        assert queue_mod._queue_workers == {}
        assert _queue_statuses(db_path) == {"PRI-64": "running", "PRI-65": "pending"}

    @pytest.mark.asyncio
    async def test_webhook_kick_during_recovery_does_not_double_spawn(
        self, tmp_project, db_path
    ):
        """A webhook kick while a recovery worker runs must not double-spawn.

        PKR-64: the untracked recovery task was invisible to
        ``start_queue_worker``'s tracked-check, so a webhook arriving during
        startup spawned a second worker for the same project.
        """
        import poker.main as main_mod

        await persistence_mod.init_db()
        await persistence_mod.enqueue_event("PRI", "PRI-64", "planner", "prompt")

        in_run_agent = asyncio.Event()

        async def blocking_run_agent(*args, **kwargs):
            in_run_agent.set()
            await asyncio.Event().wait()  # stand in for a long agent turn

        # Count how many drain coroutines actually start.  Both
        # recover_pending_queue and start_queue_worker resolve ``drain_queue``
        # from this module's globals, so the patch sees every spawn.
        drain_calls = 0
        real_drain = queue_mod.drain_queue

        async def counting_drain(project_id, acp_session_manager=None):
            nonlocal drain_calls
            drain_calls += 1
            return await real_drain(project_id, acp_session_manager=acp_session_manager)

        strays: list[asyncio.Task] = []
        try:
            with (
                patch.object(main_mod, "run_agent", blocking_run_agent),
                patch.object(queue_mod, "drain_queue", counting_drain),
            ):
                await queue_mod.recover_pending_queue()
                await in_run_agent.wait()  # recovery worker holds the project lock

                strays = [
                    t for t in asyncio.all_tasks()
                    if t is not asyncio.current_task() and not t.done()
                ]

                # The webhook arrives while the recovery worker is mid-turn:
                # its kick must be deduped against the registered worker.
                await queue_mod.start_queue_worker("PRI")
                await asyncio.sleep(0)  # let a freshly spawned task start

                assert drain_calls == 1, (
                    f"webhook kick double-spawned the worker "
                    f"({drain_calls} drains started for project PRI)"
                )
        finally:
            for task in list(queue_mod._queue_workers.values()):
                if isinstance(task, asyncio.Task) and not task.done():
                    task.cancel()
            queue_mod._queue_workers.clear()
            for task in strays:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*strays, return_exceptions=True)


# ---------------------------------------------------------------------------
# Queue Drain Error Path Tests
# ---------------------------------------------------------------------------

class TestQueueDrainErrorPaths:
    """drain_queue must survive agent failures and leave no item stuck 'running'."""

    @pytest.mark.asyncio
    async def test_drain_marks_failed_and_continues(self, tmp_project, db_path):
        """When run_agent raises, the item is marked failed and the loop continues."""
        import poker.main as main_mod

        await persistence_mod.init_db()
        await persistence_mod.enqueue_event("PRI", "PRI-1", "planner", "bad prompt")
        await persistence_mod.enqueue_event("PRI", "PRI-2", "executor", "good prompt")

        with patch.object(
            main_mod, "run_agent", AsyncMock(side_effect=RuntimeError("agent crashed"))
        ) as mock_run:
            await queue_mod.drain_queue("PRI")

        assert mock_run.call_count == 2
        assert _queue_statuses(db_path) == {"PRI-1": "failed", "PRI-2": "failed"}

    @pytest.mark.asyncio
    async def test_drain_empty_queue_exits_cleanly(self, tmp_project, db_path):
        """An empty queue should cause drain to exit immediately without errors."""
        import poker.main as main_mod

        await persistence_mod.init_db()

        with patch.object(main_mod, "run_agent", AsyncMock()) as mock_run:
            await queue_mod.drain_queue("PRI")  # must not raise

        mock_run.assert_not_called()

    @pytest.mark.asyncio
    async def test_drain_resets_running_to_pending_before_processing(self, tmp_project, db_path):
        """An item stuck 'running' (crash leftover) is reset and then processed."""
        import poker.main as main_mod

        await persistence_mod.init_db()
        await persistence_mod.enqueue_event(
            "PRI", "PRI-1", "planner", "recovery prompt", status="running"
        )

        with patch.object(main_mod, "run_agent", AsyncMock()) as mock_run:
            await queue_mod.drain_queue("PRI")

        mock_run.assert_called_once()
        assert _queue_statuses(db_path) == {"PRI-1": "completed"}


# ---------------------------------------------------------------------------
# Queue worker exit-race tests (PKR-60)
# ---------------------------------------------------------------------------

class TestWorkerExitRace:
    """An event enqueued while a drain worker is tearing down must not be
    stranded.

    ``drain_queue`` decides to exit when the queue looks empty, but it only
    removes itself from ``_queue_workers`` later in its ``finally`` block —
    after yielding on the project-lock release and the spawn lock.  A webhook
    in that window calls ``start_queue_worker``, sees the dying worker still
    registered, and no-ops; the worker then pops and exits, leaving the event
    ``pending`` forever (until the next comment or a restart).  The fix pops
    the registry entry first, then re-checks the pending count and respawns a
    replacement worker.
    """

    @pytest.mark.asyncio
    async def test_event_enqueued_during_exit_window_is_not_stranded(
        self, tmp_project, db_path
    ):
        """The exiting worker respawns a replacement that drains the event."""
        import poker.main as main_mod

        await persistence_mod.init_db()

        deciding_to_exit = asyncio.Event()  # worker parked at its final dequeue
        release_exit = asyncio.Event()      # let that dequeue return None
        dequeue_calls = 0
        real_dequeue = queue_mod.dequeue_next_event

        async def racing_dequeue(project_id):
            nonlocal dequeue_calls
            dequeue_calls += 1
            if dequeue_calls == 1:
                # The queue looked empty: the worker breaks out of its loop
                # and heads for teardown.  Park it here so the webhook can
                # enqueue *and* kick the worker while it is still registered
                # — the exact stranding condition — before the dequeue
                # finally returns None.
                deciding_to_exit.set()
                await release_exit.wait()
                return None
            return await real_dequeue(project_id)

        with (
            patch.object(main_mod, "run_agent", AsyncMock()) as mock_run,
            patch.object(queue_mod, "dequeue_next_event", racing_dequeue),
        ):
            await queue_mod.start_queue_worker("PRI")
            worker = queue_mod._queue_workers["PRI"]
            await deciding_to_exit.wait()

            # The webhook fires inside the exit window: enqueue the event,
            # then kick the worker — the kick no-ops because the dying
            # worker is still in the registry.
            await persistence_mod.enqueue_event("PRI", "PRI-60", "planner", "racing prompt")
            await queue_mod.start_queue_worker("PRI")

            release_exit.set()
            await worker  # the dying worker finishes its teardown

            try:
                # The fix: it popped itself, found the pending event in the
                # re-check, and registered a replacement worker.
                assert "PRI" in queue_mod._queue_workers, (
                    "exiting worker left no replacement — the event is stranded"
                )
                replacement = queue_mod._queue_workers["PRI"]
                await replacement

                assert mock_run.call_count == 1
                assert _queue_statuses(db_path) == {"PRI-60": "completed"}
                assert queue_mod._queue_workers == {}
            finally:
                # Never leak a live worker into the next test.
                for task in list(queue_mod._queue_workers.values()):
                    if isinstance(task, asyncio.Task) and not task.done():
                        task.cancel()
                queue_mod._queue_workers.clear()

    @pytest.mark.asyncio
    async def test_cancelled_worker_does_not_respawn(self, tmp_project, db_path):
        """A cancelled worker must not respawn.

        Shutdown (main.py lifespan) cancels drain tasks and then closes the
        database and ACP clients; a replacement spawned by the cancelled
        worker's teardown would run against closed resources.  Leftover
        pending items are recovered at the next startup instead.
        """
        import poker.main as main_mod

        await persistence_mod.init_db()
        await persistence_mod.enqueue_event("PRI", "PRI-61", "planner", "first prompt")
        await persistence_mod.enqueue_event("PRI", "PRI-62", "planner", "second prompt")

        in_run_agent = asyncio.Event()

        async def blocking_run_agent(*args, **kwargs):
            in_run_agent.set()
            await asyncio.Event().wait()  # stand in for a long agent turn

        with patch.object(main_mod, "run_agent", blocking_run_agent):
            await queue_mod.start_queue_worker("PRI")
            worker = queue_mod._queue_workers["PRI"]
            await in_run_agent.wait()  # worker holds the project lock, PRI-61 running

            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker

            # No replacement was spawned; PRI-62 stays pending for startup
            # recovery rather than being drained against closed resources.
            assert queue_mod._queue_workers == {}
            assert _queue_statuses(db_path) == {"PRI-61": "running", "PRI-62": "pending"}
