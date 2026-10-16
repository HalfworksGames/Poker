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
    """Verify the ACP client and its subprocess are healthy."""
    from .acp import acp_client

    if acp_client is None:
        return {"status": "uninitialised"}

    process = acp_client._process
    if process is None:
        return {"status": "error", "detail": "no subprocess"}

    if process.returncode is not None:
        return {"status": "error", "detail": f"subprocess exited with code {process.returncode}"}

    return {"status": "ok"}


async def _check_youtrack_health() -> dict:
    """Verify YouTrack connectivity (lightweight — does not fetch issues)."""
    from .config import get_config

    config = get_config()
    yt_config = config.get("youtrack", {})
    base_url = yt_config.get("base_url")
    token = yt_config.get("token")

    if not base_url or not token:
        return {"status": "unconfigured", "detail": "YouTrack base_url or token missing"}

    import httpx

    url = f"{base_url.rstrip('/')}/api/user/me"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                return {"status": "ok"}
            return {"status": "error", "detail": f"HTTP {resp.status_code}"}
    except Exception as exc:
        return {"status": "error", "detail": str(exc)}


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
