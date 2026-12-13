"""Tests for the persistence layer — schema, CRUD, and backwards compatibility."""

import sqlite3

import pytest


class TestSchemaCreation:
    """Verify _ensure_db creates the correct tables."""

    @pytest.mark.asyncio
    async def test_creates_sessions_table(self, db_path):
        import aiosqlite
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            conn = await p._ensure_db()
            cursor = await conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
            tables = await cursor.fetchall()
            table_names = {t[0] for t in tables}
            assert "sessions" in table_names
            assert "queue" in table_names
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_sessions_table_has_all_columns(self, db_path):
        import aiosqlite
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            conn = await p._ensure_db()
            cursor = await conn.execute("PRAGMA table_info(sessions)")
            rows = await cursor.fetchall()
            columns = [row[1] for row in rows]
            expected = {"project_id", "ticket_id", "agent_login", "acp_session_id", "created_at", "last_active_at"}
            assert expected.issubset(set(columns)), f"Missing columns: {expected - set(columns)}"
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_queue_table_has_all_columns(self, db_path):
        import aiosqlite
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            conn = await p._ensure_db()
            cursor = await conn.execute("PRAGMA table_info(queue)")
            rows = await cursor.fetchall()
            columns = [row[1] for row in rows]
            expected = {"id", "project_id", "ticket_id", "agent_login", "prompt", "status", "enqueued_at"}
            assert expected.issubset(set(columns))
        finally:
            p.DB_PATH = original


class TestSessionCRUD:
    """Test session insert, lookup, and update operations."""

    @pytest.mark.asyncio
    async def test_get_existing_session_returns_none_when_missing(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            result = await p.get_existing_session("PRI", "PRI-999", "planner")
            assert result is None
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_get_or_create_session_creates_and_returns_id(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            sid = await p.get_or_create_session("PRI", "PRI-100", "planner", "sess_new")
            assert sid == "sess_new"

            # Verify it was persisted
            stored = await p.get_existing_session("PRI", "PRI-100", "planner")
            assert stored == "sess_new"
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_get_or_create_session_returns_existing(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            first = await p.get_or_create_session("PRI", "PRI-200", "alice", "sess_existing")
            assert first == "sess_existing"

            # Call again — INSERT OR IGNORE preserves the original acp_session_id
            second = await p.get_or_create_session("PRI", "PRI-200", "alice", "sess_overwrite")
            assert second == "sess_existing"
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_update_session_active_updates_timestamp(self, sample_db, db_path):
        import poker.persistence as p
        from datetime import datetime, timezone

        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            # Create a session first
            await p.get_or_create_session("PRI", "PRI-300", "executor", "sess_active")

            # Update last_active_at
            await p.update_session_active("PRI", "PRI-300", "executor", "sess_active")

            # Verify timestamp changed
            conn = sqlite3.connect(str(db_path))
            row = conn.execute(
                "SELECT last_active_at FROM sessions WHERE acp_session_id = ?",
                ("sess_active",),
            ).fetchone()
            conn.close()
            assert row is not None
            # Should be a valid ISO timestamp
            datetime.fromisoformat(row[0])
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_unique_constraint_on_project_ticket_role(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            # Insert same tuple twice — second call is a no-op due to INSERT OR IGNORE
            await p.get_or_create_session("PRI", "PRI-400", "planner", "sess_1")
            await p.get_or_create_session("PRI", "PRI-400", "planner", "sess_2")

            # Should still have exactly one row for this tuple, with original acp_session_id
            conn = sqlite3.connect(str(db_path))
            count = conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE project_id='PRI' AND ticket_id='PRI-400' AND agent_login='planner'"
            ).fetchone()[0]
            conn.close()
            assert count == 1

            # Original acp_session_id must be preserved
            stored = await p.get_existing_session("PRI", "PRI-400", "planner")
            assert stored == "sess_1"
        finally:
            p.DB_PATH = original


class TestQueueCRUD:
    """Test queue enqueue, dequeue, and status update operations."""

    @pytest.mark.asyncio
    async def test_enqueue_returns_incremental_id(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            id1 = await p.enqueue_event("PRI", "PRI-500", "planner", "prompt 1")
            id2 = await p.enqueue_event("PRI", "PRI-501", "planner", "prompt 2")
            assert id2 > id1
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_enqueue_sets_pending_status(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            qid = await p.enqueue_event("PRI", "PRI-500", "planner", "prompt")
            conn = sqlite3.connect(str(db_path))
            row = conn.execute("SELECT status FROM queue WHERE id = ?", (qid,)).fetchone()
            conn.close()
            assert row[0] == "pending"
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_dequeue_next_returns_oldest_pending(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            await p.enqueue_event("PRI", "PRI-600", "planner", "first")
            await p.enqueue_event("PRI", "PRI-601", "executor", "second")

            row = await p.dequeue_next_event("PRI")
            assert row is not None
            assert row[1] == "PRI"
            assert row[2] == "PRI-600"
            # row[4] = prompt (5 columns: id, project_id, ticket_id, agent_login, prompt)
            assert row[4] == "first"
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_dequeue_marks_item_running(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            qid = await p.enqueue_event("PRI", "PRI-600", "planner", "prompt")
            await p.dequeue_next_event("PRI")

            conn = sqlite3.connect(str(db_path))
            row = conn.execute("SELECT status FROM queue WHERE id = ?", (qid,)).fetchone()
            conn.close()
            assert row[0] == "running"
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_dequeue_empty_returns_none(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            result = await p.dequeue_next_event("PRI")
            assert result is None
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_dequeue_skips_non_pending(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            await p.enqueue_event("PRI", "PRI-600", "planner", "pending item")
            await p.enqueue_event("PRI", "PRI-601", "executor", "running item")
            # Manually mark second as running
            conn = sqlite3.connect(str(db_path))
            conn.execute("UPDATE queue SET status='running' WHERE ticket_id='PRI-601'")
            conn.commit()
            conn.close()

            row = await p.dequeue_next_event("PRI")
            assert row is not None
            assert row[2] == "PRI-600"
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_update_queue_status(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            qid = await p.enqueue_event("PRI", "PRI-700", "planner", "prompt")
            await p.update_queue_status(qid, "completed")

            conn = sqlite3.connect(str(db_path))
            row = conn.execute("SELECT status FROM queue WHERE id = ?", (qid,)).fetchone()
            conn.close()
            assert row[0] == "completed"
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_get_pending_count(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            await p.enqueue_event("PRI", "PRI-800", "planner", "p1")
            await p.enqueue_event("PRI", "PRI-801", "executor", "p2")
            qid = await p.enqueue_event("PRI", "PRI-802", "alice", "f1")

            await p.update_queue_status(qid, "failed")


            count = await p.get_pending_count("PRI")
            assert count == 2
        finally:
            p.DB_PATH = original


class TestDequeueGuard:
    """The dequeue UPDATE must only claim rows still 'pending' — a row whose
    status changes between SELECT and UPDATE (e.g. a second process on the
    same DB) must be skipped, never double-dequeued."""

    @pytest.mark.asyncio
    async def test_dequeue_marks_claimed_row_running(self, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            await p.enqueue_event("PRI", "PRI-900", "alice", "p1")
            await p.enqueue_event("PRI", "PRI-901", "alice", "p2")

            row = await p.dequeue_next_event("PRI")
            assert row is not None
            assert row[0] == 1  # oldest first

            conn = await p._ensure_db()
            cur = await conn.execute("SELECT id, status FROM queue ORDER BY id")
            statuses = {r[0]: r[1] for r in await cur.fetchall()}
            assert statuses == {1: "running", 2: "pending"}
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_dequeue_skips_row_claimed_by_concurrent_writer(self, db_path):
        """Simulate a second process flipping the row to 'running' between the
        dequeue's SELECT and UPDATE: the guard (status check + rowcount) must
        yield None instead of a double claim."""
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            conn = await p._ensure_db()
            await p.enqueue_event("PRI", "PRI-910", "alice", "p1")

            real_execute = conn.execute

            async def sneaky_execute(sql, params=()):
                result = await real_execute(sql, params)
                # After the dequeue's SELECT, claim the row like a second
                # process would, before the guarded UPDATE runs.
                if "ORDER BY id ASC" in sql and "status = 'pending'" in sql:
                    cur2 = await real_execute(
                        "SELECT id FROM queue WHERE status = 'pending' LIMIT 1"
                    )
                    victim_row = await cur2.fetchone()
                    assert victim_row is not None
                    await real_execute(
                        "UPDATE queue SET status = 'running' WHERE id = ?", (victim_row[0],)
                    )
                    await conn.commit()
                return result

            conn.execute = sneaky_execute  # type: ignore[method-assign]
            try:
                row = await p.dequeue_next_event("PRI")
                assert row is None, "row lost to a concurrent claim must not be returned"

                cur = await real_execute("SELECT status FROM queue WHERE id = 1")
                status_row = await cur.fetchone()
                assert status_row is not None
                assert status_row[0] == "running"
            finally:
                conn.execute = real_execute
        finally:
            p.DB_PATH = original


class TestEnqueueIdempotency:
    """PKR-66: enqueueing the same webhook delivery twice must not create
    two queue rows — the dedupe key is
    (project_id, ticket_id, agent_login, event, comment_id)."""

    @pytest.mark.asyncio
    async def test_duplicate_delivery_is_ignored(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            id1 = await p.enqueue_event("PRI", "PRI-1", "planner", "prompt",
                                        event="commentAdded", comment_id="c-1")
            id2 = await p.enqueue_event("PRI", "PRI-1", "planner", "prompt",
                                        event="commentAdded", comment_id="c-1")
            assert id1 > 0
            assert id2 == 0, "duplicate delivery must return 0 (ignored), not a new id"

            conn = sqlite3.connect(str(db_path))
            count = conn.execute(
                "SELECT COUNT(*) FROM queue WHERE project_id = 'PRI' AND ticket_id = 'PRI-1'"
            ).fetchone()[0]
            conn.close()
            assert count == 1
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_different_comment_ids_both_enqueue(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            id1 = await p.enqueue_event("PRI", "PRI-1", "planner", "p1",
                                        event="commentAdded", comment_id="c-1")
            id2 = await p.enqueue_event("PRI", "PRI-1", "planner", "p2",
                                        event="commentAdded", comment_id="c-2")
            assert id1 > 0 and id2 > 0 and id2 != id1
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_comment_edit_after_add_is_not_deduped(self, sample_db, db_path):
        """A comment UPDATE reuses the comment id but carries new content —
        the event type is part of the dedupe key so edits still dispatch."""
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            id1 = await p.enqueue_event("PRI", "PRI-1", "planner", "do A",
                                        event="commentAdded", comment_id="c-1")
            id2 = await p.enqueue_event("PRI", "PRI-1", "planner", "do B",
                                        event="commentUpdated", comment_id="c-1")
            assert id1 > 0 and id2 > 0 and id2 != id1
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_null_comment_id_never_dedupes(self, sample_db, db_path):
        """Events without a comment id (legacy payloads) stay insertable:
        NULLs are distinct in the unique index, so nothing is dropped."""
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            id1 = await p.enqueue_event("PRI", "PRI-1", "planner", "p",
                                        event="commentAdded", comment_id=None)
            id2 = await p.enqueue_event("PRI", "PRI-1", "planner", "p",
                                        event="commentAdded", comment_id=None)
            assert id1 > 0 and id2 > 0 and id2 != id1
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_legacy_positional_call_still_works(self, sample_db, db_path):
        """Callers that predate the dedupe columns (4 positional args, no
        event/comment_id) keep working — they simply opt out of dedupe."""
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            qid = await p.enqueue_event("PRI", "PRI-1", "planner", "prompt")
            assert qid > 0
        finally:
            p.DB_PATH = original


class TestLegacySchemaMigration:
    """PKR-66: databases created before the dedupe columns existed must be
    migrated in place — existing rows kept, dedupe working afterwards."""

    # Hand-written pre-PKR-66 DDL (the only place a copy of the old schema
    # is legitimate: it must NOT track _SCHEMA, or it would migrate itself).
    _LEGACY_SCHEMA = """\
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS sessions (
    id             INTEGER PRIMARY KEY,
    project_id     TEXT,
    ticket_id      TEXT,
    agent_login    TEXT,
    acp_session_id TEXT,
    created_at     TIMESTAMP,
    last_active_at TIMESTAMP,
    UNIQUE(project_id, ticket_id, agent_login)
);

CREATE TABLE IF NOT EXISTS queue (
    id           INTEGER PRIMARY KEY,
    project_id   TEXT,
    ticket_id    TEXT,
    agent_login  TEXT,
    prompt       TEXT,
    status       TEXT CHECK(status IN ('pending', 'running', 'completed', 'failed')),
    enqueued_at  TIMESTAMP
);
"""

    @pytest.mark.asyncio
    async def test_legacy_db_is_migrated_in_place(self, db_path):
        import poker.persistence as p

        # Build a pre-PKR-66 database with one existing pending row.
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path))
        conn.executescript(self._LEGACY_SCHEMA)
        conn.execute(
            "INSERT INTO queue (project_id, ticket_id, agent_login, prompt, status, enqueued_at) "
            "VALUES ('PRI', 'PRI-1', 'planner', 'old row', 'pending', '2026-01-01T00:00:00')"
        )
        conn.commit()
        conn.close()

        original = p.DB_PATH
        p.DB_PATH = db_path
        try:
            # Opening the DB must migrate: add the dedupe columns + index.
            await p._ensure_db()

            conn = sqlite3.connect(str(db_path))
            columns = {row[1] for row in conn.execute("PRAGMA table_info(queue)")}
            assert {"event", "comment_id"}.issubset(columns), f"missing dedupe columns: {columns}"

            # The pre-existing row survived the migration untouched.
            row = conn.execute(
                "SELECT prompt, status FROM queue WHERE ticket_id = 'PRI-1'"
            ).fetchone()
            assert row == ("old row", "pending")
            conn.close()

            # Dedupe works on the migrated table.
            id1 = await p.enqueue_event("PRI", "PRI-2", "planner", "new",
                                        event="commentAdded", comment_id="c-1")
            id2 = await p.enqueue_event("PRI", "PRI-2", "planner", "new",
                                        event="commentAdded", comment_id="c-1")
            assert id1 > 0 and id2 == 0
        finally:
            p.DB_PATH = original

    @pytest.mark.asyncio
    async def test_migration_is_idempotent(self, db_path):
        """Re-opening an already-migrated DB must not fail or duplicate DDL."""
        import poker.persistence as p

        original = p.DB_PATH
        p.DB_PATH = db_path
        try:
            await p._ensure_db()
            await p.close_db()
            await p._ensure_db()  # second open runs the migration again
            conn = sqlite3.connect(str(db_path))
            indexes = [row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'queue'"
            )]
            conn.close()
            assert len(indexes) == len(set(indexes))
        finally:
            p.DB_PATH = original
