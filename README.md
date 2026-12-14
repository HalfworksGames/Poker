# Agent Poker

A lightweight webhook middleware that bridges **JetBrains YouTrack** and AI coding agents via the **Agent Client Protocol (ACP)**. It receives event notifications from YouTrack, routes them to the correct agent based on `@<agent_login>` mentions, and manages persistent ACP sessions so each agent maintains context across interactions.

---

## How Routing Works

Poker dispatches events when a comment mentions an agent's YouTrack login:

1. **Agent mention** — If a comment contains `@<agent_login>` (e.g. `@qwen`), an event is dispatched to that agent.
2. **Multiple mentions** — Each `@<agent_login>` mention dispatches independently. `@qwen @alice` creates two separate events.
3. **Loop prevention** — The comment author is never dispatched for their own mentions.
4. **Session persistence:** Each `(project, ticket, agent)` tuple maps to a persistent ACP session. Comments on the same ticket and agent resume the same conversation.
5. **Agent-based sessions:** Each agent on each ticket gets its own session. Mentioning `@qwen` on ticket PRJ-123 dispatches to `qwen`'s session.

---

# Getting Started

## Configuration

### Global Config (`config.json`)

Poker looks for `config.json` in up to three locations and **deep-merges** them, with later layers overriding earlier ones:

| # | Location | Role |
|---|----------|------|
| 1 | `/etc/poker/config.json` | System-wide operator defaults |
| 2 | `$XDG_CONFIG_HOME/poker/config.json` (falls back to `~/.config/poker/config.json` when `XDG_CONFIG_HOME` is unset) | Per-user defaults |
| 3 | `./config.json` in the current working directory | Local overrides — highest precedence |

Missing files are skipped silently. Deep merge combines nested objects key by key, so `/etc/poker/config.json` can provide system-wide defaults that a local `config.json` overrides selectively — you only need to specify what differs. A malformed file in any location is logged and skipped so it cannot prevent the server from starting — but the settings in a skipped file simply won't be applied.

For the common local-only setup, just put `config.json` in the directory where you start Poker:

```json
{
  "acp": {
    "command": ["kimi", "acp"]
  },
  "projects": {
    "PRJ": "/home/user/project/MyProject"
  }
}
```

| Field | Description |
|-------|-------------|
| `acp.command` | Command to launch the ACP-compatible agent. Default: `["kimi", "acp"]`. |
| `acp.timeout` | Timeout in seconds for ACP agent requests. Default: `300.0`. |
| `projects` | Map of YouTrack project keys to local absolute directory paths. |

> [!NOTE]
> `acp.command` also determines **which ACP server owns your agent sessions**. Session IDs are persisted per `(project, ticket, agent)` and resumed via `session/load` — switching to a different ACP server invalidates all existing sessions, because the new server does not recognize the stored IDs.

### Project Config (`.poker.json`)

Create `.poker.json` inside each project directory to define agents and their skills:

```json
{
  "agents": [
    {
      "login": "planner",
      "skills": ["youtrack", "planner"]
    },
    {
      "login": "coder",
      "skills": ["youtrack", "coder"]
    },
    {
      "login": "reviewer",
      "skills": ["youtrack", "reviewer"]
    }
  ]
}
```

| Field | Description |
|-------|-------------|
| `agents` | List of agent configurations. |
| `agents[].login` | YouTrack `@login` of the agent. Each login maps to exactly one agent. |
| `agents[].skills` | List of skill names suggested to the agent. |

### Per-project Secrets (`.poker.user.json`)

Create `.poker.user.json` inside each project directory to store secrets (gitignored). This file is deep-merged over `.poker.json` with user values taking precedence:

```json
{
  "youtrack": {
    "base_url": "http://localhost:8080",
    "auth": {
      "header": "X-YouTrack-Token",
      "token": "your-webhook-secret"
    }
  },
  "agents": [
    {
      "login": "planner",
      "token": "perm-your-agent-token-here"
    },
    {
      "login": "coder",
      "token": "perm-your-agent-token-here"
    }
  ]
}
```

| Field | Description |
|-------|-------------|
| `youtrack.base_url` | YouTrack instance URL (also used for health checks). |
| `youtrack.auth.header` | HTTP header name carrying the webhook secret. Default: `X-YouTrack-Token`. |
| `youtrack.auth.token` | The shared secret that must match YouTrack's **Webhook Token** field (set in YouTrack → Project Settings → Apps → Webhook Triggers). |
| `agents[].login` | YouTrack login of the agent. Must match `agents[].login` in `.poker.json`. |
| `agents[].token` | YouTrack auth token for this agent. Injected as `YOUTRACK_AGENT_TOKEN` into the agent's subprocess environment. |

> [!IMPORTANT]
> - Add `.poker.user.json` to `.gitignore` — it contains sensitive credentials.
> - The ACP server must support reading auth secrets from environment variables and be configured to read from `YOUTRACK_AGENT_TOKEN` so each agent can authenticate using a separate account.
>   Otherwise, if the secret is hardcoded, all agents will share the same YouTrack user account which may cause the agents to have an identity crisis.
>   Kimi Code supports it via the `bearerTokenEnvVar` key.

---

## YouTrack Webhook Setup

YouTrack sends webhook notifications for events via the **Webhook Triggers** app.

### Step 1: Enable Webhook Triggers

1. Log in to YouTrack as an administrator.
2. Navigate to **Administration** → **Apps** → **Webhook Triggers**.
3. Select the **Projects** tab, click **Manage projects**, and add your target project(s).

### Step 2: Set the Webhook Token (Authentication)

Both YouTrack and Poker support a shared secret to authenticate webhook requests. This is configured **per-project** in `.poker.user.json` under `youtrack.auth`.

1. **In YouTrack:** Go to your project → **Settings** → **Apps** → **Webhook Triggers**. In the **Webhook Token** field, enter a secret string of your choice.
2. **In Poker:** Add the matching auth config to your `.poker.user.json`:

   ```json
   {
     "youtrack": {
       "base_url": "http://localhost:8080",
       "auth": {
         "header": "X-YouTrack-Token",
         "token": "your-shared-secret-here"
       }
     }
   }
   ```

   | Field | Description |
   |-------|-------------|
   | `auth.header` | HTTP header name carrying the secret. Default: `X-YouTrack-Token` (YouTrack's built-in default). |
   | `auth.token` | The shared secret that must match YouTrack's Webhook Token. |

The token must match on both sides. **Webhook auth is mandatory**: if `youtrack.auth` is not configured (or its `token` key is missing) in Poker, every webhook request is rejected with **401** — the server binds `0.0.0.0`, so silently accepting unauthenticated requests would let anyone who can reach the port trigger agent runs. The only way to disable authentication is the explicit opt-out: set `youtrack.auth.token` to an empty string (`""`). That is an intentional "I'm ok with no auth" choice, and Poker logs a loud one-time warning on the first unauthenticated request.

### Step 3: Configure the Endpoint

1. Go to your project → **Settings** → **Apps** → **Webhook Triggers**.
2. In the **Settings** tab, enter the Poker endpoint in the **All events** field:

   ```
   http://host.docker.internal:9000/webhook/youtrack
   ```

3. Save the settings.

### Docker Connectivity

If YouTrack runs in Docker, pass `--add-host host.docker.internal:host-gateway` so the container can reach the host:

```bash
docker run -d --name youtrack --add-host host.docker.internal:host-gateway [additional-options] jetbrains/youtrack:<version>
```

> [!NOTE]
> Ensure incoming connections on port 9000 are permitted on your host.
>
> If using UFW:
> ```bash
> sudo ufw allow 9000
> ```
> If using firewalld:
> ```bash
> sudo firewall-cmd --permanent --zone=public --add-port=9000/tcp
> sudo firewall-cmd --reload
> ```

### Step 4: Configure Agent Authentication (MCP)

Each agent authenticates to YouTrack using its own token. Poker injects the token into the agent's subprocess environment at spawn time.

1. **In Kimi Code MCP configuration** (`~/.kimi-code/mcp.json` or equivalent), configure the YouTrack MCP server to read the token from an environment variable instead of a hardcoded value:

   ```json
   {
     "mcpServers": {
       "youtrack": {
         "transport": "http",
         "url": "http://localhost:8080/mcp",
         "bearerTokenEnvVar": "YOUTRACK_AGENT_TOKEN"
       }
     }
   }
   ```

   The `bearerTokenEnvVar` setting tells Kimi to look for the YouTrack auth token in the `YOUTRACK_AGENT_TOKEN` environment variable at process startup.

2. **In `.poker.user.json`**, provide the auth token for each agent (see the **Per-project Secrets** section above). Poker injects `YOUTRACK_AGENT_TOKEN=<token>` into the subprocess environment when spawning each agent.

This setup ensures each agent authenticates as itself when communicating with YouTrack, rather than sharing a single identity.


---

## Running Poker

### Install Dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Start the Server

```bash
python3 poker.py
```

Or via Uvicorn directly:

```bash
uvicorn poker.main:app --host 0.0.0.0 --port 9000
```

Poker persists state (sessions and event queue) in SQLite at `~/.cache/poker/poker.db`. Events are queued and processed by per-project workers, so the webhook returns immediately. Sessions survive server restarts — the next comment on an existing ticket resumes the same conversation.

---

## License

This project is licensed under the MIT license. See the LICENSE file for the full text.

