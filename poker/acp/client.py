import asyncio
import json
import subprocess

from ..config import get_config
from ..logging_config import get_logger

logger = get_logger("acp.client")

# asyncio's default 64 KB stream-reader limit makes ``readline`` raise
# ``ValueError: Separator is found, but chunk is longer than limit`` on
# long JSON-RPC lines (observed in production, PKR-59).  Allow lines up
# to 16 MB; anything beyond that kills the reader loop, which now fails
# pending requests fast instead of orphaning them.
_STREAM_LIMIT = 16 * 1024 * 1024


class ACPClient:
    """Lightweight async ACP client communicating with Kimi via subprocess stdio JSON-RPC.

    The client manages a single subprocess whose stdio carries a JSON-RPC 2.0
    protocol.  It provides methods to initialise the connection, create / load
    sessions, and send prompts (blocking until the agent finishes).
    """

    # JSON-RPC method names used by the ACP protocol.
    _INIT          = "initialize"
    _SESSION_NEW   = "session/new"
    _SESSION_LOAD  = "session/load"
    _PROMPT        = "session/prompt"

    def __init__(
        self,
        command: list[str],
        *,
        agent_login: str | None = None,
        token: str | None = None,
        timeout: float = 300.0,
    ) -> None:
        """Create the client.

        *command* is the subprocess command to launch Kimi in ACP mode.
        *agent_login* identifies which agent this client represents.
        *token* is the YouTrack auth token — when provided, it is injected
        as the ``YOUTRACK_AGENT_TOKEN`` environment variable so Kimi
        authenticates as this agent.
        *timeout* is the request timeout in seconds (default 300).
        """
        self._command = command
        self._agent_login = agent_login
        self._token = token
        self._timeout = timeout
        self._process: asyncio.subprocess.Process | None = None

        self._acp_session_id: str | None = None
        self._write_loop: asyncio.AbstractEventLoop | None = None
        self._request_id: int = 0
        self._pending_responses: dict[int, asyncio.Future] = {}
        self._lock = asyncio.Lock()
        self._reader_task: asyncio.Task[None] | None = None

    # -- lifecycle ----------------------------------------------------------

    async def initialize(self) -> None:
        """Start the subprocess and perform the JSON-RPC initialisation handshake.

        When a *token* was provided at construction time, the environment
        variable ``YOUTRACK_AGENT_TOKEN`` is injected so the Kimi subprocess
        authenticates as the correct agent.
        """
        import os

        env = {**os.environ}
        if self._token:
            env["YOUTRACK_AGENT_TOKEN"] = self._token
        else:
            # Never let a token-less agent inherit a token from the host env —
            # it would silently authenticate to YouTrack as someone else.
            env.pop("YOUTRACK_AGENT_TOKEN", None)

        self._process = await asyncio.create_subprocess_exec(
            *self._command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            limit=_STREAM_LIMIT,
        )
        assert self._process.stdin is not None
        assert self._process.stdout is not None
        self._write_loop = asyncio.get_running_loop()

        # Background task that reads incoming JSON-RPC messages.
        self._reader_task = asyncio.create_task(self._read_loop())

        # Handshake
        try:
            await self._request("initialize", {"protocolVersion": 1})
            await self._notification("notifications/initialized")
        except Exception:
            await self.close()
            raise

    async def close(self) -> None:
        """Terminate the subprocess and clean up resources."""
        await self._terminate_process()

    async def _terminate_process(self) -> None:
        """Cancel the reader task and terminate/kill the subprocess."""
        if self._reader_task:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
            self._reader_task = None

        # The reader's own exit sweeps pending futures when it runs; sweep
        # again here to catch requests registered while termination was in
        # progress (``_request`` callers run concurrently, unserialized —
        # ``_lock`` only guards the write phase).  Once the subprocess is
        # gone, later requests fail on the broken stdin instead.
        self._fail_pending_responses(
            "ACP connection lost — the client terminated the connection"
        )

        if self._process and self._process.returncode is None:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                self._process.kill()
                await self._process.wait()

    # -- internal helpers ---------------------------------------------------

    def _fail_pending_responses(self, message: str) -> None:
        """Fail every not-yet-resolved pending request with *message*.

        Called whenever the reader loop exits: once the reader is gone,
        nobody will resolve in-flight futures, and their ``_request``
        callers would hang until ``acp.timeout`` expires (up to hours in
        production) while the drain loop holds the project lock.  Failing
        them makes the crash visible immediately: ``send_prompt`` raises,
        the queue marks the item failed, and the lock is released.

        Futures that already completed — a normal response, or a
        cancellation by ``wait_for``'s timeout — are left untouched, so a
        crash can never overwrite a delivered result.
        """
        pending, self._pending_responses = self._pending_responses, {}
        for req_id, future in pending.items():
            if not future.done():
                future.set_exception(RuntimeError(message))
                logger.debug("Failed pending ACP request id=%s: %s", req_id, message)

    async def _read_loop(self) -> None:
        """Read JSON-RPC responses, notifications and server requests from stdout.

        Classification:
        * no id               → notification: no response expected
        * id + method         → server→client request (e.g.
          ``session/request_permission``, ``fs/read_text_file``): answered
          with a JSON-RPC "Method not implemented" error so the agent does
          not sit waiting for a reply and hang the in-flight prompt for the
          full request timeout.  Per JSON-RPC 2.0, id + method is *always*
          a request — the method check must come before id resolution,
          because a server may reuse a pending client id for its own
          request (two independent counters both starting at 1), and
          resolving the future on it would mark the prompt completed with
          an empty result before the real response arrives
        * id in pending       → resolves the pending future
        * id, no method, not pending → stale/foreign response: logged and
          dropped

        Whatever ends the loop — EOF, an unexpected exception (e.g. the
        ``ValueError`` asyncio raises for lines over the stream limit,
        PKR-59), or cancellation — fails all pending requests so no caller
        is left waiting on a dead connection.
        """
        assert self._process is not None and self._process.stdout is not None
        try:
            while True:
                line = await self._process.stdout.readline()
                if not line:
                    logger.warning("ACP subprocess stdout closed (EOF) — reader exiting")
                    break
                try:
                    message = json.loads(line.decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if "id" not in message:
                    # Notification — nothing to answer.
                    continue
                if "method" in message:
                    logger.warning(
                        "Unhandled ACP server request '%s' (id=%s) — replying with Method not implemented",
                        message["method"], message["id"],
                    )
                    await self._send_error_response(message["id"], -32601, f"Method not implemented: {message['method']}")
                elif message["id"] in self._pending_responses:
                    future = self._pending_responses[message["id"]]
                    if not future.done():
                        if "error" in message:
                            future.set_exception(Exception(message["error"]))
                        else:
                            future.set_result(message.get("result", {}))
                else:
                    logger.warning(
                        "Dropping ACP message with unknown id=%s (no pending request)", message["id"],
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            # The connection is unusable; report the crash and let the
            # finally-block fail the pending requests.  Not re-raised: the
            # failure is already delivered to the waiters, and re-raising
            # would make a later ``close()`` re-raise it out of
            # ``_terminate_process`` during teardown.
            logger.exception("ACP reader loop crashed — failing pending requests")
        finally:
            self._fail_pending_responses(
                "ACP connection lost — subprocess output stream ended before the request completed"
            )

    async def _send_error_response(self, req_id: int, code: int, message: str) -> None:
        """Send a JSON-RPC error response to a server→client request.

        Written without taking ``self._lock``: a single ``write()`` call
        appends one complete line to the stream buffer atomically, so line
        framing stays intact even when ``_request`` writes concurrently.
        """
        assert self._process is not None and self._process.stdin is not None
        payload = {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}
        try:
            self._process.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            await self._process.stdin.drain()
        except (ConnectionResetError, BrokenPipeError, AttributeError):
            # Subprocess already gone — nothing to answer.
            pass

    async def _notification(self, method: str, params: dict | None = None) -> None:
        """Send a JSON-RPC notification (no response expected)."""
        payload = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params or {},
        }
        request_line = json.dumps(payload) + "\n"
        assert self._process is not None and self._process.stdin is not None
        self._process.stdin.write(request_line.encode("utf-8"))  # type: ignore[arg-type]
        await self._process.stdin.drain()

    async def _request(self, method: str, params: dict | None = None) -> dict:
        """Send a JSON-RPC request and wait for the corresponding response."""
        async with self._lock:
            self._request_id += 1
            req_id = self._request_id
            future: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
            self._pending_responses[req_id] = future
            try:
                payload = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": method,
                    "params": params or {},
                }
                request_line = json.dumps(payload) + "\n"
                loop = self._write_loop or asyncio.get_running_loop()
                assert self._process is not None and self._process.stdin is not None
                self._process.stdin.write(request_line.encode("utf-8"))  # type: ignore[arg-type]
                await self._process.stdin.drain()
            except BaseException:
                # Cancellation or a broken stdin between registering the
                # future and waiting on it: drop the registration so a
                # later reader exit cannot fail an abandoned future.
                self._pending_responses.pop(req_id, None)
                raise

        # Release lock so _read_loop can process responses
        try:
            response = await asyncio.wait_for(future, timeout=self._timeout)
        except asyncio.TimeoutError:
            # Drop this request's entry before terminating, so the fail-fast
            # sweep in _terminate_process cannot touch it.  Other in-flight
            # requests are failed there — they must not hang behind us.
            self._pending_responses.pop(req_id, None)
            logger.error("Request '%s' (id=%s) timed out — terminating subprocess", method, req_id)
            await self._terminate_process()
            raise RuntimeError(f"ACP request '{method}' (id={req_id}) timed out")
        finally:
            self._pending_responses.pop(req_id, None)

        if "error" in response:
            raise RuntimeError(f"ACP error {req_id}: {response['error']}")
        return response

    # -- public API ---------------------------------------------------------

    @property
    def agent_login(self) -> str | None:
        return self._agent_login

    @property
    def acp_session_id(self) -> str | None:
        return self._acp_session_id

    async def create_session(
        self, session_id: str | None = None, project_id: str | None = None,
    ) -> str:
        """Create a new ACP session (or load an existing one) and return its ID."""
        # Build cwd/mcpServers from project config (needed for both new and load).
        load_params: dict[str, object] = {}
        if project_id:
            projects = get_config().get("projects", {})
            cwd = projects.get(project_id)
            if cwd:
                load_params["cwd"] = cwd
                load_params["mcpServers"] = []

        if session_id:
            result = await self._request(self._SESSION_LOAD, {"sessionId": session_id, **load_params})
        else:
            result = await self._request(self._SESSION_NEW, load_params)
        self._acp_session_id = result.get("sessionId") or session_id or str(self._request_id)

        # Set auto mode so kimi doesn't ask for permission on tool calls.
        # Non-fatal — session still works without it.
        try:
            await self._request(
                "session/set_mode",
                {"sessionId": self._acp_session_id, "modeId": "auto"},
            )
        except Exception:
            logger.warning("session/set_mode failed — permission prompts may occur")

        return self._acp_session_id  # type: ignore[return-value]

    async def set_mode(self, mode_id: str) -> None:
        """Set the permission mode for the current session.

        Non-fatal — silently passes if the session is not yet initialised.
        """
        if not self._acp_session_id:
            return
        try:
            await self._request("session/set_mode", {"sessionId": self._acp_session_id, "modeId": mode_id})
        except Exception:
            logger.warning("session/set_mode failed — permission prompts may occur")

    async def send_prompt(self, prompt: str, session_id: str) -> None:
        """Send a prompt to *session_id* and wait for the agent to finish.

        The session ID is threaded in explicitly instead of read from the
        client's mutable current-session field: one agent client is shared
        across projects, so an interleaved run for another ticket can
        overwrite that field between acquire and send — which would route
        this prompt into the wrong ticket's conversation.
        """
        if not session_id:
            raise RuntimeError("No ACP session — call create_session() first")
        await self._request(
            self._PROMPT,
            {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt}]},
        )
