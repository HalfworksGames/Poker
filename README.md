# Agent Poker

A lightweight webhook middleware that bridges **JetBrains YouTrack** and AI coding agents via the **Agent Control Protocol (ACP)**. It receives event notifications from YouTrack, routes them to the correct agent based on role mentions or ticket state, and manages persistent ACP sessions so each agent maintains context across interactions.

---

## Architecture

```
┌───────────────────────────────┐
│  YouTrack (Docker Container)  │
└──────────────┬────────────────┘
               │ HTTP POST Webhook
               ▼
┌───────────────────────────────┐
│       Agent Poker             │
│       (port 9000)             │
│                               │
│  Webhook → Filter → Route →   │
│  Queue → ACP Session → Kimi   │
└──────────────┬────────────────┘
               │ ACP (JSON-RPC over stdio)
               ▼
┌───────────────────────────────┐
│       Kimi (ACP mode)         │
└───────────────────────────────┘
```

### How Routing Works

Poker uses a two-tier routing system to direct comments to the right agent session:

1. **Role mention** — If a comment contains `@<rolename>` (e.g. `@reviewer`, `@executor`), the comment is routed to the ACP session for that role, regardless of the ticket's current state.
2. **Account mention** — If a comment contains the agent account mention (e.g. `@qwen`), the comment is routed to the ACP session for the role responsible for the ticket's current state.

State changes alone do not trigger agents. An agent is only invoked when it is mentioned — either explicitly by role (`@reviewer`) or by the shared agent account (`@qwen`), in which case the ticket's state determines which role's session receives it.

### Key Behaviours

- **Session persistence:** Each `(project, ticket, state)` tuple maps to a persistent ACP session. Comments on the same ticket in the same state resume the same conversation.
- **Role-based sessions:** Mentioning `@reviewer` on a ticket in any state routes to the reviewer session. Switching states creates or resumes a different session.
- **Loop prevention:** Events authored by the agent's own YouTrack account are silently dropped.

---

## Configuration

### Global Config (`config.json`)

Create `config.json` in the project root:

```json
{
  "agent": {
    "login": "qwen",
    "mention": "@qwen"
  },
  "acp": {
    "command": ["kimi", "acp"]
  },
  "youtrack": {
    "base_url": "http://localhost:8080",
    "token": "perm-your-token-here"
  },
  "projects": {
    "PRJ": "/home/user/projects/my-project"
  }
}
```

| Field | Description |
|-------|-------------|
| `agent.login` | YouTrack username of the shared agent account. Used to suppress recursive loops. |
| `agent.mention` | Mention string to detect in comments (case-insensitive). Defaults to `@<login>`. |
| `acp.command` | Command to launch the ACP-compatible agent. Default: `["kimi", "acp"]`. |
| `youtrack.base_url` | Base URL of your YouTrack instance. |
| `youtrack.token` | YouTrack API personal access token **for the agent account**. |
| `projects` | Map of YouTrack project keys to local absolute directory paths. |

### Project Config (`.poker.json`)

Create `.poker.json` inside each project directory to define roles, states, and skills:

```json
{
  "roles": {
    "planner": {
      "states": ["Plan"],
      "skills": ["youtrack", "planner"]
    },
    "coder": {
      "states": ["Ready"],
      "skills": ["youtrack", "coder"]
    },
    "reviewer": {
      "states": ["Review"],
      "skills": ["youtrack", "reviewer"]
    }
  }
}
```

| Field | Description |
|-------|-------------|
| `roles` | Map of role names to their configurations. |
| `roles.<name>.states` | YouTrack state(s) this role is responsible for. Each role maps to one primary state. |
| `roles.<name>.skills` | Space-separated skill names suggested to the agent. |

---

## YouTrack Webhook Setup

YouTrack sends webhook notifications for events via the **Webhook Triggers** app.

### Step 1: Enable Webhook Triggers

1. Log in to YouTrack as an administrator.
2. Navigate to **Administration** → **Apps** → **Webhook Triggers**.
3. Select the **Projects** tab, click **Manage projects**, and add your target project(s).

### Step 2: Configure the Endpoint

1. Go to your project → **Settings** → **Apps** → **Webhook Triggers**.
2. In the **Settings** tab, enter the Poker endpoint in the **All events** field:

   ```
   http://host.docker.internal:9000/webhook/youtrack
   ```

   *(Use your host's IP or hostname if Poker runs outside Docker.)*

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


---

## Running Poker

### Install Dependencies

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install fastapi uvicorn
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
