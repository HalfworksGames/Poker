"""Tests for health and readiness check endpoints."""

import asyncio
from pathlib import Path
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


class _FakeACPClient:
    """Stand-in for ACPClient that looks initialised and stays alive."""

    def __init__(self) -> None:
        self._process = MagicMock()
        self._process.returncode = None

    async def initialize(self) -> None:
        pass

    async def close(self) -> None:
        pass


def _initialise_acp(monkeypatch, db_path: Path) -> None:
    """Run the real ``init_acp()`` with a stub client, spawning no subprocess.

    This binds ``poker.acp.session_manager.acp_session_manager`` exactly the
    way production startup does.  Nothing on the health-check path is patched,
    so the check has to discover the manager the way it does in production.
    """
    from poker.acp import session_manager as sm_mod

    monkeypatch.setattr(sm_mod, "ACPClient", lambda *args, **kwargs: _FakeACPClient())
    # session_manager captured DB_PATH by value at import time, so the
    # manager it builds would otherwise point at the real cache database.
    monkeypatch.setattr(sm_mod, "DB_PATH", db_path)
    asyncio.run(sm_mod.init_acp(agents={"planner": ("planner", "token")}))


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

    def test_ready_returns_200_after_init_acp(self, db_path, monkeypatch):
        """Readiness must flip to 200 once init_acp() has bound a manager.

        Regression test for PKR-82: the ACP check has to observe the rebinding
        that ``init_acp()`` performs, so this drives the real health-check path
        instead of patching ``_check_acp_health`` away.
        """
        _initialise_acp(monkeypatch, db_path)

        resp = TestClient(_make_app()).get("/ready")
        assert resp.status_code == 200, resp.json()
        body = resp.json()
        assert body["status"] == "ready"
        assert body["checks"]["acp"]["status"] == "ok"

    def test_health_reports_acp_ok_after_init_acp(self, db_path, monkeypatch):
        """``/health`` must report the ACP subsystem as ok, not uninitialised."""
        _initialise_acp(monkeypatch, db_path)

        data = TestClient(_make_app()).get("/health").json()
        assert data["subsystems"]["acp"] == {"status": "ok"}


class TestCheckFunctions:
    def test_check_sqlite_health_succeeds(self):
        """The check connects to the configured DB path (isolated to tmp)."""
        result = _check_sqlite_health()
        assert result["status"] == "ok"

    def test_check_acp_health_without_init(self):
        """With no session manager, the check reports 'uninitialised'."""
        with patch("poker.acp.session_manager.acp_session_manager", None):
            result = _check_acp_health()
        assert result["status"] == "uninitialised"

    def test_check_acp_health_sees_manager_bound_by_init_acp(self, db_path, monkeypatch):
        """The check must see the manager that ``init_acp()`` binds.

        Regression test for PKR-82: ``init_acp()`` rebinds
        ``poker.acp.session_manager.acp_session_manager``.  Reading a copy of
        that name frozen into the ``poker.acp`` package namespace at import
        time always yields ``None``, so the check reported 'uninitialised'
        forever and ``/ready`` never recovered.
        """
        _initialise_acp(monkeypatch, db_path)

        assert _check_acp_health()["status"] == "ok"

    def test_check_acp_health_reports_dead_subprocess(self):
        """A role client whose subprocess has exited reports an error."""
        session_manager = MagicMock()
        dead_client = MagicMock()
        dead_client._process.returncode = 1
        session_manager.agent_clients = {"planner": dead_client}
        with patch("poker.acp.session_manager.acp_session_manager", session_manager):
            result = _check_acp_health()
        assert result["status"] == "error"
        assert "planner" in result["detail"]