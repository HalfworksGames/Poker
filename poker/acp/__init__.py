from .client import ACPClient
from .session_manager import SessionManager, init_acp

# NB: ``acp_session_manager`` is deliberately NOT re-exported here.  A
# ``from ... import`` copies the value at import time, so the package-level
# name would stay None after init_acp() rebinds the submodule global — the
# stale-read bug in PKR-82.  Read it as ``session_manager.acp_session_manager``.
