"""Tests for health and readiness check endpoints."""

from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from poker.health import _check_acp_health, _check_sqlite_health, register_health_routes


@pytest.fixture(autouse=True)
def _no_real_youtrack():
    """Health checks must never probe a real YouTrack instance.

    ``_check_youtrack_health`` imports ``get_config`` at call time; an empty
    config makes it short-circuit to 'unconfigured' instead of doing HTTP.
    """
    with patch("poker.config.get_config", return_value={"youtrack": {}}):
        yield


def _make_app() -> FastAPI:
    app = FastAPI()
    register_health_routes(app)
    return app


class TestHealthEndpoint:
    def test_health_returns_200(self):
        client = TestClient(_make_app())
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert "uptime_seconds" in data
        assert "started_at" in data
        assert "subsystems" in data

    def test_health_includes_subsystem_statuses(self):
        client = TestClient(_make_app())
        resp = client.get("/health")
        subsystems = resp.json()["subsystems"]
        assert "database" in subsystems
        assert "acp" in subsystems
        assert "youtrack" in subsystems


class TestReadyEndpoint:
    def test_ready_returns_503_when_acp_not_initialised(self):
        """Without ACP initialised, readiness should be 503."""
        client = TestClient(_make_app())
        resp = client.get("/ready")
        assert resp.status_code == 503
        data = resp.json()
        assert data["status"] == "not_ready"
        assert "checks" in data
        assert data["checks"]["acp"]["status"] == "uninitialised"

    def test_ready_returns_200_when_all_ok(self):
        """When all checks pass, readiness should be 200."""
        with (
            patch("poker.health._check_acp_health", return_value={"status": "ok"}),
            patch("poker.health._check_sqlite_health", return_value={"status": "ok"}),
        ):
            client = TestClient(_make_app())
            resp = client.get("/ready")
            assert resp.status_code == 200
            assert resp.json()["status"] == "ready"


class TestCheckFunctions:
    def test_check_sqlite_health_succeeds(self):
        """The check connects to the configured DB path (isolated to tmp)."""
        result = _check_sqlite_health()
        assert result["status"] == "ok"

    def test_check_acp_health_without_init(self):
        """With no session manager, the check reports 'uninitialised'.

        Note: _check_acp_health reads the package-level re-export
        ``poker.acp.acp_session_manager``, not the submodule attribute —
        see the health-check bug ticket.
        """
        with patch("poker.acp.acp_session_manager", None):
            result = _check_acp_health()
        assert result["status"] == "uninitialised"

    def test_check_acp_health_reports_dead_subprocess(self):
        """A role client whose subprocess has exited reports an error."""
        session_manager = MagicMock()
        dead_client = MagicMock()
        dead_client._process.returncode = 1
        session_manager.agent_clients = {"planner": dead_client}
        with patch("poker.acp.acp_session_manager", session_manager):
            result = _check_acp_health()
        assert result["status"] == "error"
        assert "planner" in result["detail"]