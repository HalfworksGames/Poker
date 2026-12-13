"""Tests for health and readiness check endpoints."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from poker.health import (
    _check_acp_health,
    _check_sqlite_health,
    _check_youtrack_health,
    register_health_routes,
)


def _network_bomb(*args, **kwargs):
    """Stand-in for ``httpx.AsyncClient`` that refuses to open connections."""
    raise AssertionError("health tests must not open real HTTP connections")


@pytest.fixture(autouse=True)
def _no_real_youtrack():
    """Health checks must never probe a real YouTrack instance.

    ``_check_youtrack_health`` imports ``get_config`` at call time; an empty
    config (no projects, no app-level base_url) makes it short-circuit to
    'unconfigured' before any project-config loading or HTTP happens.  As a
    second belt, ``httpx.AsyncClient`` is replaced with a bomb so a test that
    reaches the probe path without installing its own mock fails loudly
    instead of touching the network.  Tests that exercise the probe path
    patch ``httpx.AsyncClient`` themselves (the inner patch wins).
    """
    with (
        patch("poker.config.get_config", return_value={"youtrack": {}}),
        patch("httpx.AsyncClient", _network_bomb),
    ):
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


_TELEMETRY_SUFFIX = "/api/admin/telemetry"


def _fake_async_client(responses: dict[str, object]):
    """Build a stand-in for ``httpx.AsyncClient`` (no real network).

    Returns ``(factory, probed)``.  Patching ``httpx.AsyncClient`` with
    ``factory`` makes every instantiation yield an async context manager
    whose ``get()`` appends the URL to ``probed`` and then returns a fake
    response carrying the status code ``responses`` maps for that
    instance's base_url — or raises the mapped exception.  A probe of an
    unknown base_url fails loudly.
    """
    probed: list[str] = []

    class _FakeClient:
        async def get(self, url: str, **kwargs):
            probed.append(url)
            base_url = url.removesuffix(_TELEMETRY_SUFFIX)
            if base_url not in responses:
                raise AssertionError(f"unexpected YouTrack probe: {url}")
            outcome = responses[base_url]
            if isinstance(outcome, Exception):
                raise outcome
            resp = MagicMock()
            resp.status_code = outcome
            return resp

    def factory(*args, **kwargs):
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=_FakeClient())
        ctx.__aexit__ = AsyncMock(return_value=False)
        return ctx

    return factory, probed


class TestCheckYoutrackHealth:
    """Per-project YouTrack probing in ``_check_youtrack_health`` (PKR-76)."""

    @pytest.mark.asyncio
    async def test_project_base_url_probed_without_global_config(self, tmp_path):
        """Regression (PKR-76): ``youtrack.base_url`` from a project's
        ``.poker.user.json`` must be probed even when the global config.json
        defines no YouTrack section at all.

        The old check resolved base_url only from the global config, so the
        standard per-project layout reported 'unconfigured' forever without
        ever attempting a probe.
        """
        project = tmp_path / "proj"
        project.mkdir()
        (project / ".poker.user.json").write_text(
            json.dumps({"youtrack": {"base_url": "http://yt-one:8080"}})
        )

        factory, probed = _fake_async_client({"http://yt-one:8080": 401})
        with (
            patch(
                "poker.config.get_config",
                return_value={"projects": {"PRJ": str(project)}},
            ),
            patch("httpx.AsyncClient", factory),
        ):
            result = await _check_youtrack_health()

        assert probed == ["http://yt-one:8080/api/admin/telemetry"]
        assert result["status"] == "healthy"
        assert result["instances"] == {"http://yt-one:8080": {"status": "healthy"}}

    @pytest.mark.asyncio
    async def test_multiple_projects_each_probed_once(self, tmp_path):
        """Every project's effective base_url is probed, with per-instance
        results; the top-level status is the worst one seen (here: a 500 on
        one instance outranks a healthy 401 on the other)."""
        root = tmp_path / "projects"
        projects = {}
        for pid, base_url in (("PRA", "http://yt-a:8080"), ("PRB", "http://yt-b:8080")):
            pdir = root / pid
            pdir.mkdir(parents=True)
            (pdir / ".poker.user.json").write_text(
                json.dumps({"youtrack": {"base_url": base_url}})
            )
            projects[pid] = str(pdir)

        factory, probed = _fake_async_client({"http://yt-a:8080": 401, "http://yt-b:8080": 500})
        with (
            patch("poker.config.get_config", return_value={"projects": projects}),
            patch("httpx.AsyncClient", factory),
        ):
            result = await _check_youtrack_health()

        assert sorted(probed) == [
            "http://yt-a:8080/api/admin/telemetry",
            "http://yt-b:8080/api/admin/telemetry",
        ]
        assert result["status"] == "error"
        assert result["instances"] == {
            "http://yt-a:8080": {"status": "healthy"},
            "http://yt-b:8080": {"status": "error", "detail": "HTTP 500"},
        }

    @pytest.mark.asyncio
    async def test_project_without_base_url_falls_back_to_app_default(self, tmp_path):
        """A project whose .poker.user.json omits youtrack.base_url is probed
        against the app-level config.json default — same resolution as the
        lifespan in poker.main."""
        project = tmp_path / "proj"
        project.mkdir()
        (project / ".poker.user.json").write_text(
            json.dumps({"youtrack": {"auth": {"header": "X-YouTrack-Token", "token": "s"}}})
        )

        factory, probed = _fake_async_client({"http://yt-default:8080": 401})
        with (
            patch(
                "poker.config.get_config",
                return_value={
                    "youtrack": {"base_url": "http://yt-default:8080"},
                    "projects": {"PRJ": str(project)},
                },
            ),
            patch("httpx.AsyncClient", factory),
        ):
            result = await _check_youtrack_health()

        assert probed == ["http://yt-default:8080/api/admin/telemetry"]
        assert result["status"] == "healthy"
        assert result["instances"] == {"http://yt-default:8080": {"status": "healthy"}}

    @pytest.mark.asyncio
    async def test_identical_base_urls_probed_once(self, tmp_path):
        """Two projects pointing at the same YouTrack instance are probed a
        single time; a project with no .poker.user.json and no app-level
        default contributes nothing."""
        shared = tmp_path / "shared"
        bare = tmp_path / "bare"
        shared.mkdir()
        bare.mkdir()
        (shared / ".poker.user.json").write_text(
            json.dumps({"youtrack": {"base_url": "http://yt-shared:8080"}})
        )
        other = tmp_path / "other"
        other.mkdir()
        (other / ".poker.user.json").write_text(
            json.dumps({"youtrack": {"base_url": "http://yt-shared:8080"}})
        )

        factory, probed = _fake_async_client({"http://yt-shared:8080": 401})
        with (
            patch(
                "poker.config.get_config",
                return_value={
                    "projects": {"A": str(shared), "B": str(other), "C": str(bare)}
                },
            ),
            patch("httpx.AsyncClient", factory),
        ):
            result = await _check_youtrack_health()

        assert probed == ["http://yt-shared:8080/api/admin/telemetry"]
        assert result["status"] == "healthy"
        assert result["instances"] == {"http://yt-shared:8080": {"status": "healthy"}}

    @pytest.mark.asyncio
    async def test_unreachable_instance_does_not_cancel_others(self, tmp_path):
        """A timeout on one instance is reported as unreachable for that
        instance only; the other probe still runs and unreachable outranks
        healthy in the top-level status."""
        projects = {}
        for pid, base_url in (("PSLOW", "http://yt-slow:8080"), ("POK", "http://yt-ok:8080")):
            pdir = tmp_path / pid
            pdir.mkdir()
            (pdir / ".poker.user.json").write_text(
                json.dumps({"youtrack": {"base_url": base_url}})
            )
            projects[pid] = str(pdir)

        factory, probed = _fake_async_client(
            {"http://yt-slow:8080": httpx.TimeoutException("timed out"), "http://yt-ok:8080": 401}
        )
        with (
            patch("poker.config.get_config", return_value={"projects": projects}),
            patch("httpx.AsyncClient", factory),
        ):
            result = await _check_youtrack_health()

        assert len(probed) == 2
        assert result["status"] == "unreachable"
        assert result["instances"]["http://yt-slow:8080"] == {
            "status": "unreachable",
            "detail": "Connection timed out",
        }
        assert result["instances"]["http://yt-ok:8080"] == {"status": "healthy"}

    @pytest.mark.asyncio
    async def test_unconfigured_when_no_base_url_anywhere(self, tmp_path):
        """Projects exist but no base_url resolves (no app default, no
        project override) → unconfigured, and no probe is attempted."""
        project = tmp_path / "proj"
        project.mkdir()
        (project / ".poker.user.json").write_text(
            json.dumps({"youtrack": {"auth": {"header": "X-YouTrack-Token", "token": "s"}}})
        )

        factory, probed = _fake_async_client({})
        with (
            patch("poker.config.get_config", return_value={"projects": {"PRJ": str(project)}}),
            patch("httpx.AsyncClient", factory),
        ):
            result = await _check_youtrack_health()

        assert result == {"status": "unconfigured", "detail": "YouTrack base_url missing"}
        assert probed == []

    @pytest.mark.asyncio
    async def test_unconfigured_when_no_projects(self):
        """No projects in the config → unconfigured, even with an app-level
        base_url present, and no probe is attempted."""
        factory, probed = _fake_async_client({"http://yt-default:8080": 401})
        with (
            patch(
                "poker.config.get_config",
                return_value={"youtrack": {"base_url": "http://yt-default:8080"}},
            ),
            patch("httpx.AsyncClient", factory),
        ):
            result = await _check_youtrack_health()

        assert result == {"status": "unconfigured", "detail": "YouTrack base_url missing"}
        assert probed == []