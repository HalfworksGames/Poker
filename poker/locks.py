import asyncio
import threading


# ---------------------------------------------------------------------------
# Project Lock Manager
# ---------------------------------------------------------------------------

_lock_manager = None  # ProjectLockManager — lazy init
_lock_manager_init_lock = threading.Lock()


class ProjectLockManager:
    """Manages per-project asyncio locks for sequential execution.

    Only one active agent turn may execute inside a project repository
    at any given time. Parallel agent runs in the same repository are
    explicitly forbidden.
    """

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock: asyncio.Lock | None = None  # created lazily in get_lock()

    async def get_lock(self, project_id: str) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if project_id not in self._locks:
                self._locks[project_id] = asyncio.Lock()
            return self._locks[project_id]


def _get_lock_manager() -> "ProjectLockManager":
    """Lazy-initialise the global lock manager (avoids event-loop issues at import time)."""
    global _lock_manager
    with _lock_manager_init_lock:
        if _lock_manager is None:
            _lock_manager = ProjectLockManager()
        return _lock_manager
