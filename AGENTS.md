# Agent Poker — Project Guide

## Overview

Agent Poker is a lightweight webhook middleware that bridges **JetBrains YouTrack** and AI coding agents via the **Agent Control Protocol (ACP)**. It receives event notifications from YouTrack, routes them to the correct agent based on `@<agent_login>` mentions, and manages persistent ACP sessions so each agent maintains context across interactions.

## Architecture

```
YouTrack (Docker)
    │ HTTP POST Webhook (commentAdded / commentUpdated)
    ▼
Agent Poker (port 9000)
    Webhook → Filter → Route → Queue → ACP Session → Kimi
    │
    └── ACP (JSON-RPC over stdio)
            ▼
        Kimi (ACP mode)
```

**Data flow:**
1. YouTrack sends a webhook when a comment is added/updated
2. `poker/webhook.py` parses the comment, finds `@agent_login` mentions, formats a prompt, and enqueues it to SQLite
3. A per-project queue worker (`poker/queue.py`) drains pending items, acquires a project lock, and calls `run_agent()`
4. `run_agent()` in `poker/main.py` resolves the correct `ACPClient` via `SessionManager`, registers the session as active, and sends the prompt via JSON-RPC subprocess
5. `ACPClient` (`poker/acp/client.py`) manages a `kimi acp` subprocess communicating over stdio

## Directory Structure

```
poker/                    # Application source
├── main.py               # FastAPI app factory, lifespan, run_agent orchestration
├── config.py             # JSON config loading (config.json, .poker.json, .poker.user.json)
├── webhook.py            # YouTrack webhook endpoint (POST /webhook/youtrack)
├── queue.py              # Per-project queue worker management
├── health.py             # /health and /ready endpoints
├── locks.py              # Per-project asyncio lock manager
├── logging_config.py     # Logger setup
├── persistence.py        # SQLite persistence (sessions + queue tables)
├── prompts.py            # Prompt template formatter for YouTrack mentions
├── roles.py              # Agent validation and resolution
└── acp/                  # Agent Control Protocol client
    ├── client.py         # ACPClient — subprocess-based JSON-RPC 2.0 client
    └── session_manager.py  # SessionManager — session lifecycle + agent registry

tests/                    # Test suite
├── conftest.py           # Shared fixtures (tmp_project, db_path, sample_db)
├── fixtures/             # Test config files (working.poker.json, broken.poker.json)
├── test_health.py        # Health/readiness endpoints
├── test_roles.py         # Agent validation & resolution
├── test_persistence.py   # SQLite persistence layer
├── test_webhook.py       # Webhook handler (filtering, routing, auth)
├── test_integration.py   # End-to-end pipeline tests
├── test_error_paths.py   # ACP failures, startup recovery, queue error paths
└── test_shutdown.py      # Graceful shutdown & worker cancellation
```

## Key Modules

### `poker/main.py` — Entry point & orchestration
- `app = FastAPI()` — the application instance
- `lifespan()` — startup/shutdown: sets up logging, DB, ACP clients, recovers queue
- `run_agent()` — dispatches a prompt to the correct ACP client for an agent

### `poker/webhook.py` — YouTrack webhook handler
- Handles `POST /webhook/youtrack`
- Validates the webhook shared secret (constant-time compare; auth is mandatory — see README)
- Filters to `commentAdded` and `commentUpdated` events only
- Scans comments for `@agent_login` mentions (case-insensitive, word-boundary)
- Skips self-mentions (loop prevention)
- Formats prompt via `prompts.format_mention_prompt()`
- Enqueues event and starts queue worker

### `poker/queue.py` — Queue worker management
- `_queue_workers: dict[str, asyncio.Task]` — tracks active workers by project ID
- `drain_queue()` — main worker loop: resets running items, dequeues pending events, calls `run_agent()`
- `recover_pending_queue()` — startup hook: recovers crashed items
- Uses per-project locks to serialize execution

### `persistence.py` — SQLite persistence
- DB path: `~/.cache/poker/poker.db`
- **sessions** table: `(project_id, ticket_id, agent_login)` → `acp_session_id`
- **queue** table: `(project_id, ticket_id, agent_login, prompt, status)` with CHECK constraint on status (`pending`/`running`/`completed`/`failed`)
- WAL journal mode for concurrency

### `poker/acp/client.py` — ACP subprocess client
- Manages a `kimi acp` subprocess with JSON-RPC 2.0 over stdio
- JSON-RPC methods: `initialize`, `session/new`, `session/load`, `session/prompt`
- Background `_read_loop()` resolves pending futures from stdout
- Graceful shutdown: terminate with 5s kill fallback

### `poker/acp/session_manager.py` — Session lifecycle
- Maps `(project_id, ticket_id, agent_login)` → `ACPClient`
- Persists session IDs to SQLite for cross-restart continuity
- Tracks active agent turns via `register_active()` / `unregister_active()`

### `poker/config.py` — Configuration
- `config.json` (global): ACP command, project key → path mapping
- `.poker.json` (per-project): agent logins and skills
- `.poker.user.json` (per-project, gitignored): secrets, agent tokens
- Deep-merge override: `.poker.user.json` takes precedence over `.poker.json`

## Configuration

### Global (`config.json`)
```json
{
  "acp": { "command": ["kimi", "acp"], "timeout": 7200 },
  "projects": { "PRJ": "/path/to/project" }
}
```

### Project (`.poker.json`)
```json
{
  "agents": [
    { "login": "planner", "skills": ["youtrack", "planner"] },
    { "login": "coder", "skills": ["youtrack"] }
  ]
}
```

### Secrets (`.poker.user.json`, gitignored)
```json
{
  "youtrack": {
    "base_url": "http://localhost:8080",
    "auth": { "header": "X-YouTrack-Token", "token": "secret" }
  },
  "agents": [
    { "login": "planner", "token": "agent-token-here" }
  ]
}
```

## Running & Testing

Always use a virtual environment to keep the system Python clean:

```bash
# Create and activate a virtual environment
python3 -m venv .venv
source .venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Run the server
python poker.py
# or
uvicorn poker.main:app --host 0.0.0.0 --port 9000

# Run tests
pytest
```

State is persisted in SQLite at `~/.cache/poker/poker.db`.

## Design Patterns & Conventions

- **Dependency injection** — `SessionManager` is stored in `app.state` and resolved via helpers
- **Per-project locking** — `locks.ProjectLockManager` prevents concurrent agent execution within a repository
- **FIFO queue with crash recovery** — `running` items are reset to `pending` on startup
- **Per-agent subprocess isolation** — each agent gets its own `kimi acp` process with its own `YOUTRACK_AGENT_TOKEN` env var
- **LRU-cached config** — config loaders use `@lru_cache` for efficiency
- **Lazy imports** — circular dependency avoidance via lazy imports in webhook and queue modules
- **Async-first** — all I/O is async (aiosqlite, FastAPI, asyncio tasks)

## Test Conventions

- All tests use `pytest.mark.asyncio`
- `conftest.py` provides `tmp_project` fixture: a clean temp directory with `.poker.json`, `config.json`, and `.poker.user.json`
- Config `lru_cache` is cleared before every test via an autouse fixture
- Integration tests mock ACP client, session manager, and queue worker
- Tests are organized by module: unit (`test_roles.py`, `test_health.py`), persistence (`test_persistence.py`), webhook (`test_webhook.py`), integration (`test_integration.py`), error paths (`test_error_paths.py`), shutdown (`test_shutdown.py`)

## Agent Workflow

When a comment on a YouTrack ticket mentions an agent login (e.g. `@planner`):

1. Webhook receives the event and validates authenticity
2. Comment text is scanned for `@agent_login` mentions
3. A structured prompt is formatted (project, issue, comment text, agent skills)
4. The event is enqueued to SQLite with `pending` status
5. A queue worker picks it up, acquires the project lock, and dispatches to the agent's ACP session
6. The agent responds via JSON-RPC; the session is persisted for future reuse

Each `(project, ticket, agent)` tuple maps to a persistent ACP session — the next comment on the same ticket resumes the same conversation.
