"""Tests for health and readiness check endpoints."""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from poker.health import _check_sqlite_health, _check_acp_health, register_health_routes


def _make_app() -> FastAPI:
    app = FastAPI()
    register_health_routes(app)
    return app


def _make_client(app: FastAPI) -> TestClient:
    return TestClient(app)


class TestHealthEndpoint:
    def test_health_returns_200(self):
        app = _make_app()
        client = _make_client(app)
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert "uptime_seconds" in data
        assert "started_at" in data
        assert "subsystems" in data

    def test_health_includes_subsystem_statuses(self):
        app = _make_app()
        client = _make_client(app)
        resp = client.get("/health")
        data = resp.json()
        subsystems = data["subsystems"]
        assert "database" in subsystems
        assert "acp" in subsystems
        assert "youtrack" in subsystems

    def test_health_uptime_is_positive(self):
        app = _make_app()
        client = _make_client(app)
        resp = client.get("/health")
        data = resp.json()
        assert data["uptime_seconds"] >= 0


class TestReadyEndpoint:
    def test_ready_returns_503_when_acp_not_initialised(self):
        """Without ACP initialised, readiness should be 503."""
        app = _make_app()
        client = _make_client(app)
        resp = client.get("/ready")
        assert resp.status_code == 503
        data = resp.json()
        assert data["status"] == "not_ready"
        assert "checks" in data
        assert data["checks"]["acp"]["status"] == "uninitialised"

    def test_ready_returns_200_when_all_ok(self):
        """When all checks pass, readiness should be 200."""
        with patch("poker.health._check_acp_health", return_value={"status": "ok"}), \
             patch("poker.health._check_sqlite_health", return_value={"status": "ok"}):
            app = _make_app()
            client = _make_client(app)
            resp = client.get("/ready")
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "ready"


class TestCheckFunctions:
    def test_check_sqlite_health_succeeds(self):
        result = _check_sqlite_health()
        assert result["status"] == "ok"

    def test_check_acp_health_without_init(self):
        """Without init_acp(), acp_session_manager is None."""
        from poker.acp.session_manager import acp_session_manager

        if acp_session_manager is None:
            result = _check_acp_health()
            assert result["status"] == "uninitialised"
