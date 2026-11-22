"""Application logging configuration.

All modules should use ``logging.getLogger(__name__)`` instead of ``print()``.
"""

import logging
import sys


def setup_logging(level: int = logging.INFO) -> None:
    """Configure the root logger for the application.

    Idempotent: repeated calls (e.g. lifespan re-runs under uvicorn --reload)
    update the level but attach at most one stdout handler — without the
    guard, every call appended another handler and log lines duplicated.
    """
    root = logging.getLogger()
    root.setLevel(level)
    has_stdout_handler = any(
        isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stdout
        for h in root.handlers
    )
    if has_stdout_handler:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(name)-25s] %(levelname)-8s %(message)s")
    )
    root.addHandler(handler)


def get_logger(name: str) -> logging.Logger:
    """Return a logger named *name* (convenience wrapper)."""
    return logging.getLogger(name)
