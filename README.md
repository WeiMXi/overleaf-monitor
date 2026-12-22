<p align="center">
  <img src="assets/cover.jpg" alt="Overleaf Monitor — 论文的监视者" width="100%" />
</p>

# Overleaf Monitor

[English](README.md) | [简体中文](README_zh.md)

A lightweight, passive **Overleaf collaboration telemetry & contribution analytics** toolkit. It observes an authenticated Overleaf project page via Playwright, logs real-time collaborator presence and cursor activity into SQLite (WAL mode), quantifies author contributions from Git or Overleaf's revision history, and serves a zero-dependency interactive HTML dashboard.

> **Authorized & Passive Use Only:** This tool passively observes browser events on projects you are authorized to access. It never exports cookies, bypasses authentication, or sends synthetic collaboration-protocol commands.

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
  - Resilient auto-reconnect with health checks, manual-login pause (`manual_intervention`), and sliding-window frame deduplication.
  - Concurrent-read SQLite storage (`WAL` mode) plus optional JSONL output and `--anonymize` mode.
- **Git & Revision Contribution Analytics (`git_contributions.py`)**
  - **Git mode**: Clones/updates an Overleaf Git Bridge repo (`https://git.overleaf.com/<project_id>`) or any GitHub/GitLab/local Git mirror, parses full `git log --numstat`, and runs `git blame` on current text files to compute **surviving lines** per author.
  - **Overleaf Web History fallback**: Automatically falls back to Overleaf's `/project/<id>/updates` and `/project/<id>/diff` APIs when Git Bridge is unavailable (e.g., on free Overleaf accounts).
  - Supports `--all` for full available history with incremental SQLite diff caching.
  - Quantifies per-author commits/revisions, lines added/deleted/net, characters added/deleted, active days, per-file ownership, and composite contribution share.
- **Interactive Telemetry Dashboard (`dashboard.py` + `dashboard.html`)**
  - Zero third-party Python or frontend CDN dependencies — works completely offline.
  - Real-time KPI cards, clickable collaborator filter cards, local-timezone activity timeline, 7×24 writing-rhythm heatmap, file editing hotspots, contribution leaderboard, and searchable live event stream.
  - Supports exporting a **standalone single-file HTML snapshot** (`--export report.html`) that can be opened directly in any browser without running a server.

---

## Docker dashboard and collector

Run `./start.sh` with Docker Compose installed. It loads the adjacent Linux AMD64 archive when available, otherwise it builds from source. Visit [local setup](http://127.0.0.1:8766/setup). Enter the editor URL, choose **在网页中登录 Overleaf**, then **打开 Overleaf 登录窗口**. Check the Chromium address bar, sign in on Overleaf, return to the project list and click **完成登录并开始监控**. No host Python or manual cookie transfer is needed. Compose starts a separate temporary-browser service using the same image without a database mount. Its noVNC display uses a private Unix socket and expires after ten minutes. Upgrade the Compose file with the image. For sign-in providers requiring a local browser, the optional cookie import and local Playwright helper remain available.

The collector resumes on restart and syncs recent history every 30 minutes (120 updates, 60 diffs per run). Renew expired sessions or stop and forget login in settings. The dashboard has no password. Keep it on trusted localhost. Login data is plaintext in `data/.session/config.json` (0600). Never share the data directory. Click **添加项目** to monitor additional projects concurrently. Leave the name blank to detect it from the editor. A manual name takes precedence. Each has its own database, browser and session under `data/projects/<project-id>/`. Reusing a login creates an independent copy. Forgetting a login only clears that project's copy. Click a project card to switch views, keeping the time range. The first project keeps its original database and login paths. Set `OVERLEAF_DATA_DIR` or `DASHBOARD_PORT` before startup to change defaults. Stop with `docker compose down`. Rebuild source changes with `docker compose up -d --build`.

## Quick Start without Docker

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
├── overleaf_presence_monitor.py   # Passive Playwright monitor + SQLite/JSONL writer
├── git_contributions.py           # Git & Overleaf Web History contribution analyzer
├── dashboard.py                   # Stdlib HTTP server, JSON API & static HTML exporter
├── dashboard.html                 # Self-contained interactive telemetry dashboard UI
├── requirements.txt               # Python dependencies (playwright)
├── README.md                      # English documentation
├── README_zh.md                   # Chinese documentation
└── LICENSE                        # MIT License
```

---

## License

MIT License — see [LICENSE](LICENSE) for details.
