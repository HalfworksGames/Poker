"""Tests for the persistence layer — schema, CRUD, and backwards compatibility."""

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class TestSchemaCreation:
    """Verify _ensure_db creates the correct tables."""

    def test_creates_sessions_table(self, db_path):
        from poker.persistence import _ensure_db, DB_PATH

        # Patch DB_PATH to point to our temp location
        original = DB_PATH
        import poker.persistence as p
        p.DB_PATH = db_path

        try:
            conn = _ensure_db()
            tables = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
            table_names = {t[0] for t in tables}
            assert "sessions" in table_names
            assert "queue" in table_names
            conn.close()
        finally:
            p.DB_PATH = original

    def test_sessions_table_has_all_columns(self, db_path):
        from poker.persistence import _ensure_db
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            conn = _ensure_db()
            columns = [row[1] for row in conn.execute("PRAGMA table_info(sessions)").fetchall()]
            expected = {"project_id", "ticket_id", "ticket_role", "acp_session_id", "created_at", "last_active_at"}
            assert expected.issubset(set(columns)), f"Missing columns: {expected - set(columns)}"
            conn.close()
        finally:
            p.DB_PATH = original

    def test_queue_table_has_all_columns(self, db_path):
        from poker.persistence import _ensure_db
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            conn = _ensure_db()
            columns = [row[1] for row in conn.execute("PRAGMA table_info(queue)").fetchall()]
            expected = {"id", "project_id", "ticket_id", "ticket_role", "prompt", "status", "enqueued_at"}
            assert expected.issubset(set(columns))
            conn.close()
        finally:
            p.DB_PATH = original


class TestSessionCRUD:
    """Test session insert, lookup, and update operations."""

    def test_get_existing_session_returns_none_when_missing(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            result = p.get_existing_session("PRI", "PRI-999", "planner")
            assert result is None
        finally:
            p.DB_PATH = original

    def test_get_or_create_session_creates_and_returns_id(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            sid = p.get_or_create_session("PRI", "PRI-100", "planner", "sess_new")
            assert sid == "sess_new"

            # Verify it was persisted
            stored = p.get_existing_session("PRI", "PRI-100", "planner")
            assert stored == "sess_new"
        finally:
            p.DB_PATH = original

    def test_get_or_create_session_returns_existing(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            first = p.get_or_create_session("PRI", "PRI-200", "reviewer", "sess_existing")
            assert first == "sess_existing"

            # Call again — INSERT OR REPLACE overwrites the acp_session_id
            second = p.get_or_create_session("PRI", "PRI-200", "reviewer", "sess_overwrite")
            assert second == "sess_overwrite"
        finally:
            p.DB_PATH = original

    def test_update_session_active_updates_timestamp(self, sample_db, db_path):
        import poker.persistence as p
        from datetime import datetime, timezone

        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            # Create a session first
            p.get_or_create_session("PRI", "PRI-300", "executor", "sess_active")

            # Update last_active_at
            p.update_session_active("PRI", "PRI-300", "executor", "sess_active")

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

    def test_unique_constraint_on_project_ticket_role(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            # Insert same tuple twice — should be a no-op due to INSERT OR REPLACE
            p.get_or_create_session("PRI", "PRI-400", "planner", "sess_1")
            p.get_or_create_session("PRI", "PRI-400", "planner", "sess_2")

            # Should still have exactly one row for this tuple
            conn = sqlite3.connect(str(db_path))
            count = conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE project_id='PRI' AND ticket_id='PRI-400' AND ticket_role='planner'"
            ).fetchone()[0]
            conn.close()
            assert count == 1
        finally:
            p.DB_PATH = original


class TestQueueCRUD:
    """Test queue enqueue, dequeue, and status update operations."""

    def test_enqueue_returns_incremental_id(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            id1 = p.enqueue_event("PRI", "PRI-500", "prompt 1", ticket_role="planner")
            id2 = p.enqueue_event("PRI", "PRI-501", "prompt 2", ticket_role="planner")
            assert id2 > id1
        finally:
            p.DB_PATH = original

    def test_enqueue_sets_pending_status(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            qid = p.enqueue_event("PRI", "PRI-500", "prompt", ticket_role="planner")
            conn = sqlite3.connect(str(db_path))
            row = conn.execute("SELECT status FROM queue WHERE id = ?", (qid,)).fetchone()
            conn.close()
            assert row[0] == "pending"
        finally:
            p.DB_PATH = original

    def test_enqueue_stores_ticket_role(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            qid = p.enqueue_event("PRI", "PRI-500", "prompt", ticket_role="reviewer")
            conn = sqlite3.connect(str(db_path))
            row = conn.execute("SELECT ticket_role FROM queue WHERE id = ?", (qid,)).fetchone()
            conn.close()
            assert row[0] == "reviewer"
        finally:
            p.DB_PATH = original

    def test_dequeue_next_returns_oldest_pending(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            p.enqueue_event("PRI", "PRI-600", "first", ticket_role="planner")
            p.enqueue_event("PRI", "PRI-601", "second", ticket_role="executor")

            row = p.dequeue_next_event("PRI")
            assert row is not None
            assert row[1] == "PRI"
            assert row[2] == "PRI-600"
            # row[4] = prompt (5 columns: id, project_id, ticket_id, ticket_role, prompt)
            assert row[4] == "first"
        finally:
            p.DB_PATH = original

    def test_dequeue_marks_item_running(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            qid = p.enqueue_event("PRI", "PRI-600", "prompt", ticket_role="planner")
            p.dequeue_next_event("PRI")

            conn = sqlite3.connect(str(db_path))
            row = conn.execute("SELECT status FROM queue WHERE id = ?", (qid,)).fetchone()
            conn.close()
            assert row[0] == "running"
        finally:
            p.DB_PATH = original

    def test_dequeue_empty_returns_none(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            result = p.dequeue_next_event("PRI")
            assert result is None
        finally:
            p.DB_PATH = original

    def test_dequeue_skips_non_pending(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            p.enqueue_event("PRI", "PRI-600", "pending item", ticket_role="planner")
            p.enqueue_event("PRI", "PRI-601", "running item", ticket_role="executor")
            # Manually mark second as running
            conn = sqlite3.connect(str(db_path))
            conn.execute("UPDATE queue SET status='running' WHERE ticket_id='PRI-601'")
            conn.commit()
            conn.close()

            row = p.dequeue_next_event("PRI")
            assert row is not None
            assert row[2] == "PRI-600"
        finally:
            p.DB_PATH = original

    def test_update_queue_status(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            qid = p.enqueue_event("PRI", "PRI-700", "prompt", ticket_role="planner")
            p.update_queue_status(qid, "completed")

            conn = sqlite3.connect(str(db_path))
            row = conn.execute("SELECT status FROM queue WHERE id = ?", (qid,)).fetchone()
            conn.close()
            assert row[0] == "completed"
        finally:
            p.DB_PATH = original

    def test_get_pending_count(self, sample_db, db_path):
        import poker.persistence as p
        original = p.DB_PATH
        p.DB_PATH = db_path

        try:
            p.enqueue_event("PRI", "PRI-800", "p1", ticket_role="planner")
            p.enqueue_event("PRI", "PRI-801", "p2", ticket_role="executor")
            p.enqueue_event("PRI", "PRI-802", "f1", ticket_role="reviewer")
            p.update_queue_status(3, "failed")

            count = p.get_pending_count("PRI")
            assert count == 2
        finally:
            p.DB_PATH = original
