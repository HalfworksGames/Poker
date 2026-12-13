"""Health and readiness check endpoints for deployment monitoring."""

import asyncio
import sqlite3
import time
from datetime import datetime, timezone

from fastapi import APIRouter, FastAPI, Response
from fastapi.responses import JSONResponse

_router = APIRouter()

_start_time = time.monotonic()


def _uptime_seconds() -> float:
    """Return seconds since the server started."""
    return time.monotonic() - _start_time


def _check_sqlite_health() -> dict:
    """Verify the SQLite database is accessible."""
    try:
        from .persistence import DB_PATH

        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(DB_PATH))
        conn.execute("SELECT 1")
        conn.close()
        return {"status": "ok"}
    except Exception as exc:
        return {"status": "error", "detail": str(exc)}


def _check_acp_health() -> dict:
    """Verify the ACP session manager and its role clients are healthy."""
    # Import from the submodule, not the package: init_acp() rebinds the
    # submodule global, and a function-level import re-fetches its current
    # value on every call.  A package-level re-export would be a copy frozen
    # at import time (always None here) — see PKR-82.
    from .acp.session_manager import acp_session_manager

    if acp_session_manager is None:
        return {"status": "uninitialised"}

    for agent_login, client in acp_session_manager.agent_clients.items():
        process = client._process
        if process is None:
            return {"status": "error", "detail": f"no subprocess for agent '{agent_login}'"}
        if process.returncode is not None:
            return {
                "status": "error",
                "detail": f"subprocess for agent '{agent_login}' exited with code {process.returncode}",
            }

    return {"status": "ok"}


# Severity ranking for YouTrack instance probes, used to pick the worst
# per-instance status for the top-level "status" key (higher = worse).
_YOUTRACK_SEVERITY = {"healthy": 0, "error": 1, "unreachable": 2}


async def _probe_youtrack_instance(base_url: str) -> dict:
    """Probe one YouTrack instance via its admin telemetry endpoint.

    HTTP 401 means the instance demands auth — it is alive, so healthy.
    Any other HTTP status is an error; timeouts and connection failures
    are unreachable.
    """
    import httpx

    url = f"{base_url.rstrip('/')}/api/admin/telemetry"
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(url)
            if resp.status_code == 401:
                return {"status": "healthy"}
            return {"status": "error", "detail": f"HTTP {resp.status_code}"}
    except httpx.TimeoutException:
        return {"status": "unreachable", "detail": "Connection timed out"}
    except Exception as exc:
        return {"status": "unreachable", "detail": str(exc)}


async def _check_youtrack_health() -> dict:
    """Check every configured YouTrack instance and aggregate the results.

    The effective ``youtrack.base_url`` is resolved per project exactly the
    way ``poker.main``'s lifespan does it: the project's ``.poker.user.json``
    overrides the app-level ``config.json`` default.  Each distinct instance
    is probed exactly once (see ``_probe_youtrack_instance``).

    Returns either::

        {"status": "unconfigured", "detail": "YouTrack base_url missing"}

    when no project exists or no base_url is resolvable anywhere, or::

        {"status": <worst>, "instances": {base_url: {"status": ..., "detail": ...}}}

    where ``status`` is ``"healthy"`` when every instance probe is healthy,
    otherwise the most severe status seen, ranked
    ``unreachable`` > ``error`` > ``healthy``.
    """
    from .config import get_config

    config = get_config()
    projects = config.get("projects", {})
    app_base_url = (config.get("youtrack") or {}).get("base_url")

    if not projects:
        return {"status": "unconfigured", "detail": "YouTrack base_url missing"}

    # Lazy import: poker.main imports this module at startup, so a
    # module-level import here would be circular.  _load_user_config keeps
    # the resolution semantics identical to the lifespan without coupling to
    # load_project_poker_config's agent validation.
    from .main import _load_user_config

    candidates: list[str] = []
    for project_path in projects.values():
        user_config = _load_user_config(project_path) or {}
        base_url = (user_config.get("youtrack") or {}).get("base_url") or app_base_url
        if base_url:
            candidates.append(base_url)

    # Probe each distinct instance once; dict.fromkeys preserves config order.
    base_urls = list(dict.fromkeys(candidates))
    if not base_urls:
        return {"status": "unconfigured", "detail": "YouTrack base_url missing"}

    # return_exceptions=True: one instance's failure can't cancel the others.
    results = await asyncio.gather(
        *(_probe_youtrack_instance(url) for url in base_urls),
        return_exceptions=True,
    )

    instances: dict[str, dict] = {}
    for url, result in zip(base_urls, results):
        if isinstance(result, dict):
            instances[url] = result
        else:  # defensive: gather captured a BaseException from a probe
            instances[url] = {"status": "unreachable", "detail": str(result)}

    worst = "healthy"
    for info in instances.values():
        if _YOUTRACK_SEVERITY[info["status"]] > _YOUTRACK_SEVERITY[worst]:
            worst = info["status"]

    return {"status": worst, "instances": instances}


@_router.get("/health")
async def health() -> dict:
    """Health check — returns 200 when the server is running.

    Includes basic status for each key subsystem.
    """
    sqlite_status = await asyncio.to_thread(_check_sqlite_health)
    acp_status = _check_acp_health()
    youtrack_status = await _check_youtrack_health()

    return {
        "status": "ok",
        "uptime_seconds": round(_uptime_seconds(), 2),
        "started_at": datetime.fromtimestamp(
            time.time() - _uptime_seconds(), tz=timezone.utc
        ).isoformat(),
        "subsystems": {
            "database": sqlite_status,
            "acp": acp_status,
            "youtrack": youtrack_status,
        },
    }


@_router.get("/ready")
async def ready() -> Response:
    """Readiness check — returns 200 when all dependencies are healthy.

    Returns 503 if any critical dependency is unavailable.
    """
    database_status = await asyncio.to_thread(_check_sqlite_health)
    acp_status = _check_acp_health()
    checks = {
        "database": database_status,
        "acp": acp_status,
    }

    healthy = all(check.get("status") == "ok" for check in checks.values())

    body = {
        "status": "ready" if healthy else "not_ready",
        "checks": checks,
    }

    if not healthy:
        return JSONResponse(status_code=503, content=body)

    return JSONResponse(status_code=200, content=body)


def register_health_routes(app: FastAPI) -> None:
    """Register health check endpoints on the given FastAPI app."""
    app.include_router(_router)
