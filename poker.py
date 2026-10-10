"""Poker server entry point.

Re-exported for backwards compatibility — the real implementation lives in
poker.main, poker.queue, and poker.webhook.
"""

from poker.main import app, run_agent  # noqa: F401
from poker.webhook import register_webhook_routes  # noqa: F401

register_webhook_routes(app)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=9000)
