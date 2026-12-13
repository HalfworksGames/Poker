"""Tests for the webhook handler — routing, filtering, and prompt generation."""

import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from poker.webhook import handle_youtrack_webhook, register_webhook_routes, WEBHOOK_SECRET_HEADER

WEBHOOK_SECRET = "test-webhook-secret"


def _make_app() -> FastAPI:
    app = FastAPI()
    register_webhook_routes(app)
    return app


def _sample_payload(event="commentAdded", comment_text="", author_login="bob",
                    issue_id="PRI-42", summary="Test issue", project_key="PRI",
                    project_path="/nonexistent", comment_id=None):
    comment = {
        "text": comment_text,
        "author": {"login": author_login, "fullName": "Alice Admin"},
    }
    if comment_id is not None:
        # YouTrack comment entities carry their stable id as "$id"
        comment["$id"] = comment_id
    return {
        "event": event,
        "id": issue_id,
        "summary": summary,
        "project": {"key": project_key},
        "timestamp": "2026-10-11T12:00:00.000Z",
        "comments": [comment],
    }


def _queue_rows(db_path, project_id="PRI"):
    """Return all queue rows for *project_id* as (ticket_id, agent_login, status).

    An uninitialized database (no queue table yet) counts as zero rows —
    nothing was stranded in it.
    """
    conn = sqlite3.connect(str(db_path))
    try:
        try:
            return conn.execute(
                "SELECT ticket_id, agent_login, status FROM queue WHERE project_id = ? ORDER BY id",
                (project_id,),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()


@pytest.fixture()
def client(tmp_project):
    """FastAPI TestClient with config pointing to tmp_project."""
    app = _make_app()
    mock_sm = MagicMock()
    # Patch config to use tmp_project path
    with patch("poker.config.load_config") as mock_config, \
         patch("poker.webhook.load_project_poker_config") as mock_poker_config, \
         patch("poker.webhook.enqueue_event") as mock_enqueue, \
         patch("poker.webhook.start_queue_worker") as mock_worker, \
         patch("poker.main.get_acp_from_app_state", return_value=mock_sm):

        mock_config.return_value = {
            "acp": {"command": ["kimi", "acp"]},
            "youtrack": {
                "base_url": "http://localhost:8080",
                "auth": {"header": "X-YouTrack-Token", "token": "test-webhook-secret"},
            },
            "projects": {"PRI": str(tmp_project)},
        }
        # Default project config with auth enabled
        mock_poker_config.return_value = {
            "agents": [
                {"login": "planner", "skills": ["youtrack", "planner"]},
                {"login": "alice", "skills": ["youtrack", "reviewer"]},
            ],
            "youtrack": {
                "auth": {"header": "X-YouTrack-Token", "token": "test-webhook-secret"},
            },
        }
        mock_enqueue.return_value = 1
        mock_worker.return_value = None

        client = TestClient(app)
        yield client, {
            "config": mock_config,
            "poker_config": mock_poker_config,
            "enqueue": mock_enqueue,
            "worker": mock_worker,
        }


@pytest.fixture()
def live_client(tmp_project, db_path):
    """TestClient exercising the REAL ``enqueue_event`` against the isolated
    test database (the autouse ``_isolate_db`` fixture points persistence at
    *db_path*) — used by the PKR-66 idempotency tests, which must observe
    actual queue rows rather than a mocked enqueue.

    ``raise_server_exceptions=False`` so a handler error surfaces as an
    inspectable 500 response instead of re-raising inside the test.
    """
    app = _make_app()
    mock_sm = MagicMock()
    with patch("poker.config.load_config") as mock_config, \
         patch("poker.webhook.load_project_poker_config") as mock_poker_config, \
         patch("poker.webhook.start_queue_worker") as mock_worker, \
         patch("poker.main.get_acp_from_app_state", return_value=mock_sm):

        mock_config.return_value = {
            "acp": {"command": ["kimi", "acp"]},
            "youtrack": {
                "base_url": "http://localhost:8080",
                "auth": {"header": "X-YouTrack-Token", "token": "test-webhook-secret"},
            },
            "projects": {"PRI": str(tmp_project)},
        }
        mock_poker_config.return_value = {
            "agents": [
                {"login": "planner", "skills": ["youtrack", "planner"]},
                {"login": "alice", "skills": ["youtrack", "reviewer"]},
            ],
            "youtrack": {
                "auth": {"header": "X-YouTrack-Token", "token": "test-webhook-secret"},
            },
        }

        client = TestClient(app, raise_server_exceptions=False)
        yield client, {
            "config": mock_config,
            "poker_config": mock_poker_config,
            "worker": mock_worker,
            "db_path": db_path,
        }


# -- Filtering tests ---------------------------------------------------------

class TestWebhookFiltering:
    def test_drops_non_comment_events(self, client):
        c, mocks = client
        payload = _sample_payload(event="issueUpdated")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ignored"
        assert data["event"] == "issueUpdated"

    def test_drops_comments_without_agent_mention(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="just a regular comment")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ignored"
        assert data["reason"] == "no agent mentioned"

    def test_drops_agent_self_comments(self, client):
        """Agent mentioning itself should be dropped to prevent loops."""
        c, mocks = client
        payload = _sample_payload(comment_text="I'm working on this @planner", author_login="planner")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ignored"
        assert data["reason"] == "all mentioned agents are the comment author"

    def test_missing_required_fields_returns_400(self, client):
        c, mocks = client
        resp = c.post("/webhook/youtrack", json={}, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
        assert resp.status_code == 400

    def test_missing_project_returns_404(self, client):
        c, mocks = client
        payload = _sample_payload(project_key="NONEXIST", project_path="/nope")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
        assert resp.status_code == 404


# -- Agent mention routing ---------------------------------------------------

class TestAgentMentionRouting:
    def test_agent_mention_routes_to_role(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="hey @planner please fix this")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        assert len(data["roles"]) == 1
        assert data["roles"][0]["role"] == "planner"

    def test_alice_mention_routes_to_reviewer(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@alice please review this", author_login="bob")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        assert len(data["roles"]) == 1
        assert data["roles"][0]["role"] == "alice"

    def test_mention_excludes_comment_author(self, client):
        """Alice should not be dispatched for her own @alice mentions."""
        c, mocks = client
        payload = _sample_payload(
            comment_text="@alice @planner take a look",
            author_login="alice",
        )
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        # Only planner should be queued (alice is the author)
        assert len(data["roles"]) == 1
        assert data["roles"][0]["role"] == "planner"

    def test_all_mentions_are_author_returns_ignored(self, client):
        """If all mentioned agents are the comment author, return ignored."""
        c, mocks = client
        payload = _sample_payload(
            comment_text="@alice @alice do this",
            author_login="alice",
        )
        import poker.webhook as webhook_mod
        with patch.object(webhook_mod, "load_project_poker_config") as mock_poker:
            mock_poker.return_value = {
                "agents": [
                    {"login": "alice", "skills": ["youtrack"]},
                ],
                "youtrack": {
                    "auth": {"header": "X-YouTrack-Token", "token": "test-webhook-secret"},
                },
            }
            resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "ignored"
            assert data["reason"] == "all mentioned agents are the comment author"

    def test_case_insensitive_mention(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@PLANNER help me")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"

    def test_multi_agent_dispatch_follows_mention_order(self, client):
        """Dispatch order must follow each mention's first occurrence in the
        comment text (first occurrence wins), not the arbitrary order in which
        a set of logins is iterated — that order changed per process restart."""
        c, mocks = client
        # agents[] lists planner before alice; the comment mentions alice first.
        payload = _sample_payload(
            comment_text="@alice please review, then @planner please plan",
            author_login="bob",
        )
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        assert [r["role"] for r in data["roles"]] == ["alice", "planner"]
        # enqueue must happen in the same order — FIFO queue ids decide execution
        assert [call.args[2] for call in mocks["enqueue"].call_args_list] == ["alice", "planner"]

    def test_mention_boundaries_no_false_positives(self, client):
        """Strict mention boundaries: an email address must not dispatch
        @alice; a hyphenated login @planner-x must not also dispatch the
        shorter @planner; a suffixed token @alice_x must not match @alice."""
        c, mocks = client
        mocks["poker_config"].return_value = {
            "agents": [
                {"login": "planner", "skills": []},
                {"login": "planner-x", "skills": []},
                {"login": "alice", "skills": []},
            ],
            "youtrack": {"auth": {"header": "X-YouTrack-Token", "token": "test-webhook-secret"}},
        }

        # 1. email address must not dispatch anyone
        resp = c.post(
            "/webhook/youtrack",
            json=_sample_payload(comment_text="mail@alice.com please", author_login="bob"),
            headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "ignored"

        # 2. @planner-x dispatches only planner-x, not the shorter @planner
        resp = c.post(
            "/webhook/youtrack",
            json=_sample_payload(comment_text="cc @planner-x please", author_login="bob"),
            headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        assert [r["role"] for r in data["roles"]] == ["planner-x"]

        # 3. suffixed token must not match @alice
        resp = c.post(
            "/webhook/youtrack",
            json=_sample_payload(comment_text="see @alice_x for details", author_login="bob"),
            headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "ignored"

        # 4. period-terminated mention (end of sentence) MUST dispatch —
        # the lookahead must not treat '.' as a login-boundary character
        resp = c.post(
            "/webhook/youtrack",
            json=_sample_payload(comment_text="thanks @alice.", author_login="bob"),
            headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        assert [r["role"] for r in data["roles"]] == ["alice"]

    def test_partial_enqueue_failure_reports_errors_but_keeps_queued(self, client):
        """Partial DB failure: successful enqueues still dispatch; the failed
        ones are reported in the response instead of vanishing."""
        c, mocks = client

        async def flaky(project_id, ticket_id, agent_login, prompt, status="pending",
                        comment_id=None, event=None):
            return -1 if agent_login == "planner" else 1

        mocks["enqueue"].side_effect = flaky
        payload = _sample_payload(comment_text="@alice and @planner go", author_login="bob")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        assert [r["role"] for r in data["roles"]] == ["alice"]
        assert data["errors"] == ["planner"]
        assert mocks["worker"].call_count == 1

    def test_scans_all_comments_not_just_first(self, client):
        """Multi-comment payloads: every comment is scanned, and the prompt
        for a mention carries the text of the comment it came from."""
        c, mocks = client
        payload = _sample_payload(comment_text="no agent here")
        payload["comments"].append(
            {
                "text": "@planner fix the thing in this second comment",
                "author": {"login": "bob", "fullName": "Alice Admin"},
            }
        )
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        assert [r["role"] for r in data["roles"]] == ["planner"]
        prompt = mocks["enqueue"].call_args[0][3]
        assert "> @planner fix the thing in this second comment" in prompt
        assert "no agent here" not in prompt

    def test_enqueue_failure_returns_500_and_skips_worker(self, client):
        """enqueue_event returns -1 on DB failure: the webhook must not start
        the worker nor report the event as queued (a 200 would drop it
        silently and stop YouTrack from retrying)."""
        c, mocks = client
        mocks["enqueue"].return_value = -1
        payload = _sample_payload(comment_text="@alice go", author_login="bob")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
        assert resp.status_code == 500
        data = resp.json()
        assert data["status"] == "error"
        assert data["errors"] == ["alice"]
        assert mocks["worker"].call_count == 0


# -- Enqueue and prompt tests ------------------------------------------------

class TestEnqueueAndPrompt:
    def test_enqueues_with_correct_data(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@alice review this", author_login="bob")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})

        assert resp.status_code == 200
        data = resp.json()
        assert data["issue"] == "PRI-42"
        assert len(data["roles"]) == 1
        assert data["roles"][0]["role"] == "alice"

        # Verify enqueue was called
        mocks["enqueue"].assert_called_once()
        call_args = mocks["enqueue"].call_args
        assert call_args[0][0] == "PRI"
        assert call_args[0][1] == "PRI-42"
        # 3rd positional = agent_login
        assert call_args[0][2] == "alice"
        # 4th positional = prompt text
        assert isinstance(call_args[0][3], str)
        assert call_args[0][4] == "pending"

    def test_prompt_contains_agent(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@alice fix it", author_login="bob")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})

        prompt = mocks["enqueue"].call_args[0][3]
        assert "alice" in prompt

    def test_prompt_contains_mention_context(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@planner hello")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})

        prompt = mocks["enqueue"].call_args[0][3]
        assert "You were mentioned in a YouTrack comment." in prompt
        assert "User @bob wrote:" in prompt

    def test_prompt_contains_comment(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@planner Please fix the login form.")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})

        prompt = mocks["enqueue"].call_args[0][3]
        assert "> @planner Please fix the login form." in prompt

    def test_prompt_no_event_field(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@planner check")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})

        prompt = mocks["enqueue"].call_args[0][3]
        assert "Event:" not in prompt

    def test_kicks_off_queue_worker(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@alice go", author_login="bob")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})

        assert resp.status_code == 200
        assert mocks["worker"].call_count == 1
        assert mocks["worker"].call_args[0][0] == "PRI"


# -- Idempotency tests (PKR-66) -----------------------------------------------

class TestWebhookIdempotency:
    """Regression tests for duplicate webhook deliveries.

    Two gaps are pinned here:

    1. ACP dependency resolution used to run *after* enqueueing, so a
       failure (e.g. session manager not initialised during startup)
       returned 500 with the event already stranded in the queue — and
       YouTrack's retry then enqueued it a second time.
    2. Nothing deduped replays of the same delivery (network blips,
       YouTrack retries), so the agent ran twice.
    """

    def _post(self, c, payload):
        return c.post("/webhook/youtrack", json=payload,
                      headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})

    def test_dependency_failure_does_not_strand_queue_events(self, live_client):
        """If ACP dependencies cannot be resolved, NO event may be enqueued:
        the 500 must leave the queue untouched so YouTrack's retry starts
        from a clean slate instead of duplicating work."""
        c, mocks = live_client
        payload = _sample_payload(comment_text="@planner go", comment_id="c-strand-1")
        with patch("poker.webhook.get_acp_dependencies",
                   side_effect=RuntimeError("ACP session manager not initialised")):
            resp = self._post(c, payload)
        assert resp.status_code == 500
        assert _queue_rows(mocks["db_path"]) == [], (
            "event stranded in the queue despite dependency failure — "
            "YouTrack's retry would duplicate it"
        )

    def test_replayed_webhook_does_not_duplicate_queue_row(self, live_client):
        """Replaying the identical delivery (same event, same comment id)
        must not create a second queue row — the agent would run twice."""
        c, mocks = live_client
        payload = _sample_payload(comment_text="@planner go", comment_id="c-replay-1")

        resp1 = self._post(c, payload)
        assert resp1.status_code == 200
        assert resp1.json()["status"] == "queued"

        resp2 = self._post(c, payload)
        assert resp2.status_code == 200, "a duplicate delivery must not error out"

        rows = _queue_rows(mocks["db_path"])
        assert len(rows) == 1, f"replayed webhook duplicated the queue row: {rows}"

    def test_duplicate_delivery_is_reported_as_deduplicated(self, live_client):
        """The replay response marks the agent as deduplicated (queue_id 0)
        and still kicks the worker, so the existing queue row gets processed
        even if the first worker already exited."""
        c, mocks = live_client
        payload = _sample_payload(comment_text="@planner go", comment_id="c-dedup-1")
        self._post(c, payload)
        resp2 = self._post(c, payload)
        assert resp2.status_code == 200
        data = resp2.json()
        assert data["status"] == "queued"
        assert data["roles"][0]["role"] == "planner"
        assert data["roles"][0]["deduplicated"] is True
        assert mocks["worker"].call_count == 2

    def test_replay_after_dependency_failure_enqueues_exactly_once(self, live_client):
        """The full PKR-66 scenario: first delivery 500s on missing ACP
        dependencies without enqueuing; YouTrack retries once dependencies
        are up; exactly one queue row results."""
        c, mocks = live_client
        payload = _sample_payload(comment_text="@planner go", comment_id="c-retry-1")

        with patch("poker.webhook.get_acp_dependencies",
                   side_effect=RuntimeError("ACP session manager not initialised")):
            resp1 = self._post(c, payload)
        assert resp1.status_code == 500
        assert _queue_rows(mocks["db_path"]) == []

        resp2 = self._post(c, payload)
        assert resp2.status_code == 200
        assert resp2.json()["status"] == "queued"

        rows = _queue_rows(mocks["db_path"])
        assert len(rows) == 1
        assert rows[0] == ("PRI-42", "planner", "pending")

    def test_comment_updated_after_comment_added_is_not_deduped(self, live_client):
        """A comment EDIT reuses the same comment id but carries new content:
        the dedupe key includes the event type, so commentUpdated must still
        be enqueued after commentAdded for the same comment."""
        c, mocks = live_client
        added = _sample_payload(event="commentAdded", comment_text="@planner do A",
                                comment_id="c-edit-1")
        updated = _sample_payload(event="commentUpdated", comment_text="@planner do B",
                                  comment_id="c-edit-1")
        assert self._post(c, added).status_code == 200
        assert self._post(c, updated).status_code == 200
        rows = _queue_rows(mocks["db_path"])
        assert len(rows) == 2, f"comment edit was wrongly deduped: {rows}"

    def test_comment_without_id_falls_back_to_no_dedupe(self, live_client):
        """Payloads whose comments carry no stable id cannot be deduped —
        documented fallback: every delivery is enqueued (never dropped)."""
        c, mocks = live_client
        payload = _sample_payload(comment_text="@planner go")  # no comment_id
        assert self._post(c, payload).status_code == 200
        assert self._post(c, payload).status_code == 200
        rows = _queue_rows(mocks["db_path"])
        assert len(rows) == 2, "id-less comments must stay insertable (no dedupe)"


# -- Malformed body tests (PKR-67) --------------------------------------------

class TestMalformedBody:
    """Regression tests for PKR-67: a malformed webhook body must be a 400
    client error, never a 500.

    Two failure modes used to escape the handler as unhandled exceptions:

    1. ``await request.json()`` raises on invalid JSON — and on invalid
       UTF-8, since json.loads decodes bytes.
    2. A syntactically valid but non-object body (array, string, number,
       null) parses fine, then crashes on ``payload.get(...)``.

    Uses ``live_client`` (raise_server_exceptions=False) so the pre-fix 500
    surfaces as an inspectable response, and the real enqueue path so the
    "no side effects" guarantee is checked against the actual queue table.
    """

    def _post_raw(self, c, body: bytes, secret=WEBHOOK_SECRET):
        """POST *body* verbatim with a JSON content type and the given secret."""
        return c.post(
            "/webhook/youtrack",
            content=body,
            headers={WEBHOOK_SECRET_HEADER: secret, "Content-Type": "application/json"},
        )

    def _post_json(self, c, payload):
        return c.post("/webhook/youtrack", json=payload,
                      headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})

    def test_malformed_json_returns_400_not_500(self, live_client):
        """Truncated JSON must be rejected as a client error — and the 400
        must leave no side effects: nothing enqueued, no worker kicked."""
        c, mocks = live_client
        resp = self._post_raw(c, b'{"event": "commentAdded", ')
        assert resp.status_code == 400, f"malformed body returned {resp.status_code}, expected 400"
        assert _queue_rows(mocks["db_path"]) == [], "rejected body must not enqueue anything"
        assert mocks["worker"].call_count == 0

    def test_invalid_utf8_body_returns_400_not_500(self, live_client):
        """Invalid UTF-8 raises UnicodeDecodeError inside json.loads — also
        a client error, not a 500."""
        c, mocks = live_client
        resp = self._post_raw(c, b'{"event": "\xff\xfe"}')
        assert resp.status_code == 400, f"invalid UTF-8 body returned {resp.status_code}, expected 400"
        assert _queue_rows(mocks["db_path"]) == []
        assert mocks["worker"].call_count == 0

    def test_json_array_body_returns_400(self, live_client):
        """Valid JSON but a non-object payload must not reach payload.get()."""
        c, mocks = live_client
        resp = self._post_raw(c, b'[{"event": "commentAdded"}]')
        assert resp.status_code == 400, f"array body returned {resp.status_code}, expected 400"
        assert _queue_rows(mocks["db_path"]) == []
        assert mocks["worker"].call_count == 0

    def test_json_string_body_returns_400(self, live_client):
        c, mocks = live_client
        resp = self._post_raw(c, b'"just a string"')
        assert resp.status_code == 400, f"string body returned {resp.status_code}, expected 400"
        assert _queue_rows(mocks["db_path"]) == []

    def test_json_number_body_returns_400(self, live_client):
        c, mocks = live_client
        resp = self._post_raw(c, b"42")
        assert resp.status_code == 400, f"number body returned {resp.status_code}, expected 400"
        assert _queue_rows(mocks["db_path"]) == []

    def test_json_null_body_returns_400(self, live_client):
        c, mocks = live_client
        resp = self._post_raw(c, b"null")
        assert resp.status_code == 400, f"null body returned {resp.status_code}, expected 400"
        assert _queue_rows(mocks["db_path"]) == []

    def test_error_body_is_json_shaped_like_other_handler_errors(self, live_client):
        """The 400 must carry a JSON error body in the same shape as the
        handler's other client errors (HTTPException → {"detail": ...})."""
        c, mocks = live_client
        resp = self._post_raw(c, b"{not json")
        assert resp.status_code == 400
        assert resp.headers["content-type"].startswith("application/json")
        data = resp.json()
        assert isinstance(data, dict)
        assert isinstance(data.get("detail"), str) and data["detail"]

    def test_malformed_body_with_bad_secret_still_400(self, live_client):
        """Body parsing runs before the project-local auth check (the auth
        config itself comes from the project key inside the payload, so
        auth cannot run first). A malformed delivery therefore never reaches
        auth: it gets 400 regardless of the secret, disclosing nothing the
        sender does not already know."""
        c, mocks = live_client
        resp = self._post_raw(c, b"{not json", secret="wrong-secret")
        assert resp.status_code == 400, f"malformed body + bad secret returned {resp.status_code}, expected 400"
        assert _queue_rows(mocks["db_path"]) == []

    def test_valid_payload_still_queued(self, live_client):
        """Control: the guard must not disturb the happy path — a well-formed
        payload with a valid secret still routes and enqueues."""
        c, mocks = live_client
        payload = _sample_payload(comment_text="@planner go", author_login="bob")
        resp = self._post_json(c, payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        assert [r["role"] for r in data["roles"]] == ["planner"]
        assert _queue_rows(mocks["db_path"]) == [("PRI-42", "planner", "pending")]


# -- Edge cases --------------------------------------------------------------

class TestEdgeCases:
    def test_no_comments_returns_ignored(self, client):
        c, mocks = client
        payload = _sample_payload()
        payload["comments"] = []
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ignored"
        assert data["reason"] == "no comments"

    def test_no_poker_config_returns_400(self, client):
        """When project config is missing (no .poker.json), return 400."""
        c, mocks = client
        import poker.webhook as webhook_mod
        with patch.object(webhook_mod, "load_project_poker_config") as mock_poker:
            mock_poker.return_value = None
            payload = _sample_payload(comment_text="@planner hello")
            resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
            assert resp.status_code == 400

# -- Authentication tests ----------------------------------------------------

class TestWebhookAuthentication:
    def test_missing_secret_returns_401(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="hello")
        resp = c.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 401

    def test_wrong_secret_returns_401(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="hello")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: "wrong-secret"})
        assert resp.status_code == 401
        data = resp.json()
        assert "secret" in data["detail"].lower()

    def test_valid_secret_proceeds(self, client):
        c, mocks = client
        payload = _sample_payload(comment_text="@planner go")
        resp = c.post("/webhook/youtrack", json=payload, headers={"X-YouTrack-Token": "test-webhook-secret"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"

    def test_no_auth_config_returns_401(self, client):
        """Auth is mandatory: no youtrack.auth in project config → 401 with an
        actionable detail (the server binds 0.0.0.0, so a silently-open
        webhook is not acceptable)."""
        c, mocks = client
        mocks["poker_config"].return_value = {
            "agents": [
                {"login": "planner", "skills": ["youtrack", "planner"]},
            ],
        }
        payload = _sample_payload(comment_text="@planner go")
        resp = c.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 401
        assert "youtrack.auth" in resp.json()["detail"]

    def test_auth_config_missing_token_key_returns_401(self, client):
        """youtrack.auth present but without a token key → still 401.
        A partial auth config is a misconfiguration, not an opt-out."""
        c, mocks = client
        mocks["poker_config"].return_value = {
            "agents": [
                {"login": "planner", "skills": ["youtrack", "planner"]},
            ],
            "youtrack": {"auth": {"header": "X-YouTrack-Token"}},
        }
        payload = _sample_payload(comment_text="@planner go")
        resp = c.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 401
        assert "youtrack.auth" in resp.json()["detail"]

    def test_empty_token_disables_auth_opt_out(self, client):
        """token explicitly "" is the documented opt-out: the request is
        accepted (the server logs a loud one-time warning about it)."""
        c, mocks = client
        mocks["poker_config"].return_value = {
            "agents": [
                {"login": "planner", "skills": ["youtrack", "planner"]},
            ],
            "youtrack": {
                "auth": {"header": "X-YouTrack-Token", "token": ""},
            },
        }
        payload = _sample_payload(comment_text="@planner go")
        resp = c.post("/webhook/youtrack", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"

    def test_non_ascii_header_value_rejects_not_500(self):
        """A non-ASCII value in the auth header must yield a 401 rejection,
        not a 500: compare_digest(str, str) raises TypeError on non-ASCII
        input, and unauthenticated input (or a user-configured non-ASCII
        secret) must never take the exception path."""
        import poker.webhook as webhook_mod

        class _FakeRequest:
            # _verify_webhook_secret only reads request.headers
            def __init__(self, headers):
                self.headers = headers

        for value in ("s\u00e9crit", "\u00e9" * 32):
            ok, detail = webhook_mod._verify_webhook_secret(
                {"youtrack": {"auth": {
                    "header": WEBHOOK_SECRET_HEADER,
                    "token": "test-webhook-secret",
                }}},
                _FakeRequest({WEBHOOK_SECRET_HEADER: value}),  # type: ignore[reportArgumentType]
            )
            assert not ok, f"non-ASCII header value {value!r} must be rejected"
            assert detail == "Invalid or missing webhook secret"


# -- Config validation tests -------------------------------------------------

class TestConfigValidation:
    """Tests that exercise the runtime config loading path."""

    def test_duplicate_agent_logins_returns_400(self, client, tmp_project):
        """A .poker.json with duplicate agent logins should be rejected by
        validate_agents, causing load_project_poker_config to return None
        and the webhook to return 400."""
        c, mocks = client

        # Write a config with duplicate logins — also remove .poker.user.json
        # so the merge doesn't restore valid agents (lists are replaced, not merged).
        broken_config = {
            "agents": [
                {"login": "dup", "skills": ["youtrack"]},
                {"login": "Dup", "skills": ["youtrack"]},
                {"login": "alice", "skills": ["youtrack"]},
            ]
        }
        (tmp_project / ".poker.json").write_text(json.dumps(broken_config))
        (tmp_project / ".poker.user.json").unlink(missing_ok=True)

        # Clear the lru_cache and override the fixture mock so the real
        # function reads the broken file from disk.
        import poker.config as config_mod
        import poker.webhook as webhook_mod
        config_mod.load_project_poker_config.cache_clear()
        with patch.object(webhook_mod, "load_project_poker_config") as mock_poker:
            mock_poker.side_effect = lambda path: config_mod.load_project_poker_config(path)
            payload = _sample_payload(comment_text="@dup help")
            resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
            assert resp.status_code == 400

    def test_valid_config_from_fixture_file(self, client, tmp_project):
        """Load working.poker.json from disk and verify the runtime path
        correctly loads and validates a config with distinct agent logins."""
        c, mocks = client

        # Load the fixture file and write it as the project's .poker.json
        fixture_path = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "working.poker.json"
        (tmp_project / ".poker.json").write_text(fixture_path.read_text())

        # Clear the lru_cache so the next call re-reads the file
        import poker.config as config_mod
        config_mod.load_project_poker_config.cache_clear()

        payload = _sample_payload(comment_text="@planner help")
        resp = c.post("/webhook/youtrack", json=payload, headers={WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET})
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "queued"
        assert len(data["roles"]) == 1
        assert data["roles"][0]["role"] == "planner"

    def test_merge_preserves_skills_from_base_config(self, tmp_project):
        """Skills defined in .poker.json must survive merging with .poker.user.json
        which contains agent tokens but no skills."""
        import poker.config as config_mod

        config_mod.load_project_poker_config.cache_clear()
        merged = config_mod.load_project_poker_config(str(tmp_project))

        assert merged is not None
        planner = next(a for a in merged["agents"] if a["login"] == "planner")
        assert "youtrack" in planner["skills"]
        assert "planner" in planner["skills"]

        executor = next(a for a in merged["agents"] if a["login"] == "executor")
        assert "youtrack" in executor["skills"]
        assert "coder" in executor["skills"]
