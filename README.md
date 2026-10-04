# Agent Poker

A lightweight webhook middleware that bridges **JetBrains YouTrack** and CLI coding agents (e.g. Kimi, Claude Code, Aider). It receives event notifications from YouTrack, filters out bot noise and irrelevant updates, formats structured prompts, and triggers your agent CLI directly inside the target project repository.

---

## Architecture & Workflow

```text
┌───────────────────────────────┐
│  YouTrack (Docker Container)  │
└──────────────┬────────────────┘
               │ HTTP POST Webhook
               ▼
┌───────────────────────────────┐
│          Agent Poker          │
│         (port 9000)           │
└──────────────┬────────────────┘
               │ Spawns CLI process
               ▼
┌───────────────────────────────┐
│       Coding Agent CLI        │
└───────────────────────────────┘
```

### When Does Poker Trigger an Agent?
To avoid spawning unnecessary agent sessions, Poker applies strict filtering:
- **Mentions in comments:** Triggers when a new or updated comment contains `@<agent_mention>` (e.g. `@agent`).
- **Issue assigned:** Triggers when an issue's `Assignee` field changes to the agent's login name.
- **Loop prevention:** Any comment or issue update authored by the agent itself is automatically dropped.
- **Unrelated events:** Deletions and updates that don't involve the agent are ignored.

> [!IMPORTANT]
> **Create a dedicated YouTrack account for your agent.**
> Do **not** use your own personal account as `agent_login`. Poker intentionally ignores any event authored by `agent_login` to prevent recursive feedback loops (where an agent commenting on an issue re-triggers itself). If you use your personal account for the agent, your own actions will be filtered out.

---

## 1. Prerequisites & Installation

### Environment Setup
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install fastapi uvicorn
```

### Configuration (`config.json`)
Create `config.json` in the root of the repository:

```json
{
  "agent_login": "agent",
  "agent_mention": "@agent",
  "command": ["kimi", "-p", "{prompt}"],
  "projects": {
    "PRJ": "/home/user/projects/my-project"
  }
}
```

#### Fields:
- `agent_login`: The YouTrack login username of the agent account (e.g. `"agent"`). Used to detect assignments and suppress recursive loops.
- `agent_mention`: The mention string to look for in comments (case-insensitive, e.g. `"@agent"`).
- `command`: The command line template used to launch your agent CLI. The `{prompt}` placeholder will be replaced with the formatted event prompt. If `{prompt}` is omitted, the prompt is appended as the last argument.
  - Kimi: `["kimi", "-p", "{prompt}"]`
  - Claude Code: `["claude", "-p", "{prompt}"]`
  - Custom script: `["/path/to/script.sh", "{prompt}"]`
- `projects`: A map of YouTrack project keys (e.g. `"PRJ"`) to local absolute directory paths where the agent will execute.

---

## 2. YouTrack in Docker Setup

When YouTrack runs in a Docker container on the same host machine as Poker, the container cannot reach `localhost:9000` because `localhost` refers to the container itself. Furthermore, communicating via the host's LAN IP may be blocked by host firewall rules (such as UFW) on Docker bridge interfaces.

### Docker Run
Pass `--add-host host.docker.internal:host-gateway` so the container can resolve the host machine:

```bash
docker run -d --name youtrack \
  --add-host host.docker.internal:host-gateway \
  -v /home/user/youtrack/data:/opt/youtrack/data \
  -v /home/user/youtrack/conf:/opt/youtrack/conf \
  -v /home/user/youtrack/logs:/opt/youtrack/logs \
  -v /home/user/youtrack/backups:/opt/youtrack/backups \
  -p 8080:8080 \
  jetbrains/youtrack:<version>
```

*(Replace `<version>` with your desired YouTrack release tag, e.g. `2026.2.17548`. JetBrains does not use a `latest` tag.)*

### Docker Compose
If you manage YouTrack with `docker-compose.yml`:

```yaml
services:
  youtrack:
    image: jetbrains/youtrack:<version>
    container_name: youtrack
    extra_hosts:
      - "host.docker.internal:host-gateway"
    ports:
      - "8080:8080"
    volumes:
      - ./data:/opt/youtrack/data
      - ./conf:/opt/youtrack/conf
      - ./logs:/opt/youtrack/logs
      - ./backups:/opt/youtrack/backups
```

> [!NOTE]
> **Host Firewall:** Ensure incoming connections on port `9000` are permitted on your host. If using UFW:
> ```bash
> sudo ufw allow 9000
> ```

---

## 3. Configuring the Webhook in YouTrack

YouTrack uses the **Webhook Triggers** app to dispatch HTTP notifications.

### Step 1: Enable the Webhook Triggers App on Your Project
1. Log in to YouTrack as an administrator.
2. Navigate to **Administration** (gear icon) $\rightarrow$ **Apps** $\rightarrow$ **Webhook Triggers**.
3. In the app panel, select the **Projects** tab.
4. Click **Manage projects** and add your target project(s).

### Step 2: Configure the Webhook Endpoint
1. Go to your target **Project** $\rightarrow$ **Settings** $\rightarrow$ **Apps** $\rightarrow$ **Webhook Triggers**.
2. In the app panel, select the **Settings** tab.
3. In the **All events** field, enter:
   ```text
   http://host.docker.internal:9000/webhook/youtrack
   ```
   *(Alternatively, you can configure the specific events Poker handles: **Comment Added**, **Comment Updated**, and **Issue Updated**. Using **All events** is recommended as Poker safely filters out unhandled events.)*
4. Save the settings.

---

## 4. Running Poker

Start the server:

```bash
python3 poker.py
```

Or via Uvicorn:

```bash
uvicorn poker:app --host 0.0.0.0 --port 9000
```

When an event arrives, Poker logs the incoming payload, evaluates filters, and triggers the agent in the corresponding project directory.

## 5. License

This project is licensed under the MIT license. See the LICENSE file for the full text.