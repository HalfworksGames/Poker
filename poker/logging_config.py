"""Application logging configuration.

All modules should use ``logging.getLogger(__name__)`` instead of ``print()``.
"""

import logging
import sys


def setup_logging(level: int = logging.INFO) -> None:
    """Configure the root logger for the application.

    Calls *once* at application startup.  Subsequent calls are no-ops.
    """
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(name)-25s] %(levelname)-8s %(message)s")
    )
    root = logging.getLogger()
    root.setLevel(level)
    root.addHandler(handler)


def get_logger(name: str) -> logging.Logger:
    """Return a logger named *name* (convenience wrapper)."""
    return logging.getLogger(name)
