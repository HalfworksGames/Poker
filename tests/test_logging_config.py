"""Tests for logging configuration — in particular setup_logging idempotency."""

import logging
import sys


def _stdout_handlers() -> list:
    """Stream handlers on the root logger that write to the live sys.stdout."""
    root = logging.getLogger()
    return [
        h for h in root.handlers
        if isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is sys.stdout
    ]


def test_setup_logging_is_idempotent(capsys):
    """Repeated calls must attach at most one stdout handler and log lines
    must be emitted exactly once — the old code appended a handler on every
    call, so every lifespan re-run (uvicorn --reload) doubled log output."""
    from poker.logging_config import setup_logging

    root = logging.getLogger()
    original_level = root.level
    prior = len(_stdout_handlers())

    try:
        setup_logging(logging.INFO)
        after_first = len(_stdout_handlers())
        setup_logging(logging.INFO)
        setup_logging(logging.INFO)

        # At most one new stdout handler, regardless of how often we call.
        assert len(_stdout_handlers()) == after_first
        assert after_first <= prior + 1

        # A log line must appear exactly once.
        logging.getLogger("poker.test_idempotent").info("exactly-once-marker")
        out = capsys.readouterr().out
        assert out.count("exactly-once-marker") == 1, (
            f"marker emitted {out.count('exactly-once-marker')} times — duplicate handlers"
        )
    finally:
        # Restore root logger state (other tests, e.g. the real-lifespan ones,
        # may have left a handler behind; only remove the ones we added).
        for h in _stdout_handlers()[prior:]:
            root.removeHandler(h)
        root.setLevel(original_level)
