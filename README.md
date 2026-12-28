<p align="center">
  <img src="assets/cover.jpg" alt="Overleaf Monitor — 论文的监视者" width="100%" />
</p>

# Overleaf Monitor

[English](README.md) | [简体中文](README_zh.md)

[Linux AMD64 offline bundle](https://github.com/WeiMXi/overleaf-monitor/releases/latest/download/overleaf-monitor-offline-amd64.tar) · [Image and SHA256SUMS](https://github.com/WeiMXi/overleaf-monitor/releases/latest) · [Run workflow](https://github.com/WeiMXi/overleaf-monitor/actions/workflows/docker-release.yml)

Pushes and manual runs build and test the image. The default branch updates `latest`. Each other ref updates its own prerelease. Extract the bundle and run `./start.sh` in `overleaf-monitor`.

A lightweight, passive **Overleaf collaboration telemetry & contribution analytics** toolkit. It observes authenticated Overleaf project pages via Playwright, logs real-time collaborator presence and cursor activity into SQLite (WAL mode), quantifies author contributions from Git or Overleaf's revision history, and serves a zero-dependency interactive HTML dashboard — runnable either via **one-click Docker Compose** (with built-in web sign-in and multi-project monitoring) or directly with local Python.

> **Authorized & Passive Use Only:** This tool passively observes browser events on projects you are authorized to access. It never bypasses authentication or sends synthetic collaboration-protocol commands. Keep the dashboard bound to trusted `localhost` and never expose or share your session data directory.

---

## Dashboard Preview

<p align="center">
  <img src="assets/dashboard-preview.svg" alt="Overleaf Monitor Interactive Dashboard Preview" width="100%" />
</p>

---

## Features

- **Real-Time Presence & Cursor Monitor (`overleaf_presence_monitor.py`)**
  - Passively decodes Overleaf's Socket.IO v0.9 (`/socket.io/1/websocket/...`), Socket.IO v2–v4, and HTTP polling traffic.
  - Tracks collaborator online/offline status (`clientTracking.getConnectedUsers`, `clientTracking.clientUpdated`, `clientTracking.clientDisconnected`), multi-tab session counts, and real-time cursor coordinates resolved to actual `.tex`/`.bib` file paths.
  - Automatically excludes the monitor's own browser session (via `joinProjectResponse.publicId`), reconciles stale clients on reconnect, and filters orphan disconnect events.
  - Resilient auto-reconnect with health checks, manual-login pause (`manual_intervention`), sliding-window frame deduplication, concurrent-read SQLite (`WAL` mode), optional JSONL output, and `--anonymize` mode.
- **Git & Revision Contribution Analytics (`git_contributions.py`)**
  - **Git mode**: Clones/updates an Overleaf Git Bridge repo (`https://git.overleaf.com/<project_id>`) or any GitHub/GitLab/local Git mirror, parses full `git log --numstat`, and runs `git blame` on current text files to compute **surviving lines** per author.
  - **Overleaf Web History fallback**: Automatically falls back to Overleaf's `/project/<id>/updates` and `/project/<id>/diff` APIs when Git Bridge is unavailable (e.g., on free Overleaf accounts).
  - Supports `--all` for full available history with incremental SQLite diff caching.
  - Quantifies per-author commits/revisions, lines added/deleted/net, characters added/deleted, active days, per-file ownership, and composite contribution share.
- **Docker Compose & Multi-Project Collector (`start.sh`, `compose.yaml`, `collector.py`)**
  - One-command startup with automatic loading of an adjacent offline Linux AMD64 image archive (`overleaf-monitor-linux-amd64.tar.gz`) or local source build.
  - Built-in web sign-in flow powered by an isolated temporary Chromium + noVNC container (no host Python or manual cookie copying required; connects over a private Unix socket with no DB mount and auto-expires after 10 minutes).
  - **Self-hosted Overleaf support**: Works with official `https://www.overleaf.com` as well as custom self-hosted instances (custom domain, port, HTTP LAN URL, or subpath like `https://tex.example.com/overleaf/project/<id>`).
  - **Concurrent multi-project monitoring**: Add and switch between multiple Overleaf projects from the dashboard; each project runs its own isolated collector, database, and session under `data/projects/<project-id>/`.
  - The first managed sync reads all revisions and file diffs available to the signed-in account. Older installations also run one full backfill. Completed batches survive interruptions. Later runs stop at the last successful revision and check for changes every 30 minutes.
- **Scheduled Telegram & SMTP Reporting (`notifier.py` + `notifications.html`)**
  - Zero-dependency background scheduler built into `dashboard.py` (supports daily `HH:MM` or every-`N`-hours intervals, custom timezones, optional skip-if-idle, and multi-project aggregation).
  - Delivers formatted HTML digests to **Telegram Bots** (with optional custom API base/reverse proxy) and **SMTP email** (`SSL`/`STARTTLS`, plain-text + dark HTML email).
  - Configure, test, preview, or trigger an immediate report from `/notifications` in the dashboard, or run `notifier.py --send-now` from cron.
- **Optional Keycloak OIDC & Multi-User Management (`auth.py` + `users.html`)**
  - Disabled by default; enable via `KEYCLOAK_ENABLED=1` with standard OIDC Authorization Code Flow + PKCE (S256) and HMAC-signed `HttpOnly` session cookies (zero extra dependencies).
  - Strict per-user workspace isolation under `data/users/<user-hash>/` (each user has their own Overleaf projects, SQLite databases, Overleaf sessions, and Telegram/SMTP schedules).
  - First signed-in user (or members with `KEYCLOAK_ADMIN_ROLE` / `KEYCLOAK_ADMIN_USERS`) becomes `admin`, unlocking the `/admin/users` console to manage roles, per-user project quotas, and account enable/disable status.
- **Interactive Telemetry Dashboard (`dashboard.py` + `dashboard.html`)**
  - Zero third-party Python or frontend CDN dependencies — works completely offline.
  - Multi-project overview cards, real-time KPI cards, clickable collaborator filter cards, local-timezone activity timeline, 7×24 writing-rhythm heatmap, contribution share charts & leaderboard, file editing hotspots, and searchable live event stream.
  - Supports exporting a **standalone single-file HTML snapshot** (`--export report.html`) that can be opened directly in any browser without running a server.

---

## Quick Start (Docker — Recommended)

Requires Docker and Docker Compose v2. No host Python installation is needed.

### 1. Start the Stack

```bash
./start.sh
```

`start.sh` automatically loads `overleaf-monitor-linux-amd64.tar.gz` if present in the directory; otherwise it builds the image from source and starts both the `dashboard` and isolated `login` containers.

### 2. Sign In & Connect Your First Project

Open the local setup wizard at [http://127.0.0.1:8766/setup](http://127.0.0.1:8766/setup) and enter an Overleaf project editor URL you are authorized to access. Three sign-in methods are supported:

- **In-browser sign-in (Recommended)**: Select the web sign-in option and open the temporary Overleaf login window. Verify the Chromium address bar, sign in on Overleaf's official page, wait until the project loads, and click confirm to start monitoring.
- **Cookie / storage-state import (Optional)**: Paste the Overleaf request `Cookie` header or upload a Cookie JSON / Playwright storage-state file, then test and start.
- **Host browser helper (Optional)**: Useful if your SSO/IdP requires a local browser or hardware security key — install local Playwright (see below) and run `.venv/bin/python login.py` (use `--port <PORT>` if customized).

Once verified, the dashboard at [http://127.0.0.1:8766/](http://127.0.0.1:8766/) refreshes every 5 seconds and automatically syncs revision history every 30 minutes. Opening or reloading a project requests another sync if the previous run finished at least 60 seconds ago. Manual refresh uses a 10-second cooldown. Concurrent requests share the same project sync. The five-second dashboard poll only reads local data.

The contributions panel shows the last successful sync, the next scheduled attempt and the latest 30 log entries per project. Use **立即同步历史** to request an update. Failed runs keep the previous data and retry after five minutes. If access expires, reconnect the project. Overleaf permissions and retention determine which revisions are available.

### 3. Monitor Multiple Projects

Click **Add Project** (`＋ 添加项目`) in the dashboard to monitor additional Overleaf projects concurrently:

- Leave the project name blank to auto-detect it from the editor, or specify a custom display name.
- Reuse an existing project's login (copied independently) or sign in with a separate session.
- Switching project cards preserves your selected time range without pausing background collection on other projects.
- Additional projects store their own database and session under `data/projects/<project-id>/` (the first project uses `data/overleaf_presence.db` and `data/.session/config.json`).

### 4. Configuration, Operations & Security Notes

```bash
# Custom data directory, port, or default self-hosted Overleaf base URL
OVERLEAF_BASE_URL=https://overleaf.example.com OVERLEAF_DATA_DIR=./other DASHBOARD_PORT=8767 ./start.sh

# Stop services (sessions & databases persist; collector resumes on next start)
docker compose down

# Rebuild after modifying source code
docker compose up -d --build
```

- **Localhost only**: The dashboard has no built-in login password — keep it bound to `127.0.0.1` on a trusted machine and never expose it to the public internet.
- **Protect `data/`**: Session credentials are stored in `data/.session/config.json` (mode `0600`). Never share the `data/` directory or commit it to Git. When a session expires, renew or forget it from the dashboard's login settings (forgetting clears only the local copy and preserves your database).

---

## Quick Start (Local Python / Without Docker)

### 1. Install Dependencies

Requires Python 3.10+ and Chromium via Playwright:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

### 2. Start Real-Time Presence Monitoring

On the first run, a visible Chromium window opens so you can sign in to Overleaf (your session is stored locally in `~/.cache/overleaf-monitor`):

```bash
python3 overleaf_presence_monitor.py \
  --project-url 'https://www.overleaf.com/project/<YOUR_PROJECT_ID>' \
  --db overleaf_presence.db \
  --no-jsonl
```

Useful flags:
- `--headless`: Run headless once your profile is already authenticated.
- `--anonymize`: Omit member display names and emails (keep only salted hashes).
- `--include-self`: Include the monitor's own browser session in presence/cursor records (excluded by default via `joinProjectResponse.publicId`).
- `--salt <STRING>`: Custom salt for one-way member ID hashing (or set `OVERLEAF_MONITOR_SALT`).
- `--debug-frames`: Log scrubbed unmatched non-heartbeat frames for protocol debugging.

### 3. Sync & Quantify Collaborator Contributions

**Auto mode** (tries Git first, automatically falls back to Overleaf Web History API):

```bash
# Fetch recent updates + diffs (fast)
python3 git_contributions.py \
  --project-url 'https://www.overleaf.com/project/<YOUR_PROJECT_ID>' \
  --db overleaf_presence.db

# Fetch ALL available history (incrementally skips revisions already cached in SQLite)
python3 git_contributions.py \
  --project-url 'https://www.overleaf.com/project/<YOUR_PROJECT_ID>' \
  --db overleaf_presence.db \
  --source history \
  --all
```

**Git mode** (for Overleaf Git Bridge, GitHub mirror, or local repository — includes `git blame` surviving lines):

```bash
python3 git_contributions.py \
  --git-url 'https://git.overleaf.com/<YOUR_PROJECT_ID>' \
  --db overleaf_presence.db \
  --source git
```

### 4. Launch the Dashboard (or Export Static HTML)

```bash
# Live auto-refreshing web dashboard at http://127.0.0.1:8765
python3 dashboard.py --db overleaf_presence.db --port 8765

# Or export a standalone single-file HTML report
python3 dashboard.py --db overleaf_presence.db --export report.html
```

### 5. Scheduled Telegram & SMTP Reports

Open [http://127.0.0.1:8766/notifications](http://127.0.0.1:8766/notifications) (or click **定时汇报** in the dashboard top bar) to configure daily or interval digests via **Telegram Bot** and/or **SMTP email**. Settings are stored locally in `.session/notifications.json` (`0600`) and secrets are never echoed back to the browser.

You can also run one-shot reports or cron jobs from the CLI:

```bash
# Preview the generated report without sending
python3 notifier.py --db overleaf_presence.db --range 24h --dry-run

# Send immediately using saved config or env vars (TG_BOT_TOKEN, TG_CHAT_ID, SMTP_HOST, ...)
python3 notifier.py --db overleaf_presence.db --send-now
```

### 6. Optional Keycloak SSO & Multi-User Mode

For lab/team deployments, enable Keycloak OIDC authentication via environment variables (disabled by default):

```bash
KEYCLOAK_ENABLED=1 \
KEYCLOAK_ISSUER=https://auth.example.com/realms/my-realm \
KEYCLOAK_CLIENT_ID=overleaf-monitor \
KEYCLOAK_CLIENT_SECRET=<optional-secret> \
PUBLIC_BASE_URL=https://monitor.example.com \
./start.sh
```

- Configure the Valid Redirect URI in Keycloak as `<PUBLIC_BASE_URL>/auth/callback` (e.g., `http://127.0.0.1:8766/auth/callback` for local testing).
- The first user to sign in (or users matching `KEYCLOAK_ADMIN_ROLE` / `KEYCLOAK_ADMIN_USERS`) automatically gets `admin` privileges and can manage users, roles, and project quotas at `/admin/users`.
- Set `ALLOW_SELF_REGISTRATION=0` to restrict access to admin-approved accounts only.

---

## SQLite Schema

All telemetry and contribution metrics are stored in a single SQLite database (`overleaf_presence.db`, WAL mode):

| Table | Description |
|---|---|
| `members` | Aggregated collaborator status (display name, email, online flag, active tab count, last file & cursor). |
| `clients` | Individual browser tab/session states (`client_id` → `member_id`) for accurate multi-tab disconnect tracking. |
| `events` | Append-only event stream (`presence`, `cursor`, `lifecycle`, `debug_frame`). |
| `contrib_commits` | Per-commit / per-revision line & character diffs and touched files. |
| `contrib_blame` | Surviving line counts per author & file from `git blame` (Git mode). |
| `contrib_runs` | Sync history metadata (source, timestamp, commit count). |

---

## Project Structure

```text
overleaf-monitor/
├── assets/
│   ├── cover.jpg                  # Repository cover banner
│   └── dashboard-preview.svg      # Dashboard preview (synthetic telemetry)
├── start.sh                       # One-click Docker Compose launcher (supports offline image archive)
├── compose.yaml                   # Multi-container stack (dashboard + isolated noVNC login service)
├── Dockerfile                     # Container build definition
├── collector.py                   # Multi-project background collector & scheduled history sync
├── browser_login.py               # Isolated temporary Chromium + noVNC sign-in service
├── login_bridge.py                # Private Unix-socket bridge between dashboard and login container
├── login.py                       # Optional host-browser Playwright sign-in helper
├── setup.html                     # Web setup & login management UI
├── notifier.py                    # Zero-dependency Telegram & SMTP scheduled reporter
├── notifications.html             # Web UI for configuring & testing scheduled reports
├── auth.py                        # Optional Keycloak OIDC (PKCE) & multi-user workspace manager
├── users.html                     # Admin user management console (/admin/users)
├── overleaf_presence_monitor.py   # Passive Playwright monitor + SQLite/JSONL writer
├── git_contributions.py           # Git & Overleaf Web History contribution analyzer
├── dashboard.py                   # Stdlib HTTP server, JSON API & static HTML exporter
├── dashboard.html                 # Self-contained interactive telemetry dashboard UI
├── tests/                         # Smoke tests for browser sign-in & managed multi-project mode
├── requirements.txt               # Python dependencies (playwright)
├── README.md                      # English documentation
├── README_zh.md                   # Chinese documentation
└── LICENSE                        # MIT + NO CLAUDE License (MITNC-1.0)
```

---

## License

This project is licensed under the **MIT + NO CLAUDE License (MITNC-1.0)** (`SPDX-License-Identifier: LicenseRef-MITNC-1.0`) — permissive MIT-style terms for everyone except Anthropic, PBC and its affiliates/models. See [LICENSE](LICENSE) for full details.

### Pasting credentials into the temporary login window

Check the remote address, focus a username, email or masked password field, then
press Ctrl+V or Cmd+V. Only explicit paste events send text (one line, up to 512
characters). The server handles this text in memory. Use a trusted host and HTTPS,
disable request-body logging and forward WebSocket upgrades. No clipboard sync
is enabled. For a configured HTTPS OVERLEAF_BASE_URL using external SSO, set
LOGIN_SSO_ORIGINS to a comma-separated list of exact trusted HTTPS origins
(e.g. https://sso.example.org). Leave it empty for same-origin login.

### Optional client-role gate

Set KEYCLOAK_REQUIRED_CLIENT_ROLE=monitor-user and KEYCLOAK_ADMIN_ROLE=monitor-admin
to admit only users with either client role. Map roles to
`resource_access.<client-id>.roles` in the access token using a dedicated
Keycloak mapper. With this gate enabled, realm roles, global roles, username
overrides and automatic first-user promotion are ignored. Existing sessions
remain valid until expiry. Roles are synchronized at login. Local account
disablement and registration restrictions still apply. Leave the required
role unset to preserve the default behavior.

### Activity during reconnections

SQLite retains all recorded events. Dashboard and report queries use connected-user
snapshots as a baseline. Repeated online updates and unchanged cursor positions
for the same project and client are excluded from activity. A disconnect resets
that client's baseline. Filters apply after classification, so a time window
starting mid-session does not create a new login. Live online counts are separate.
