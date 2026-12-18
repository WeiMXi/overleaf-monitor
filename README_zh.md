<p align="center">
  <img src="assets/cover.jpg" alt="论文的监视者 — Overleaf Monitor" width="100%" />
</p>

# 论文的监视者 (Overleaf Monitor)

[English](README.md) | [简体中文](README_zh.md)

一个轻量、被动的 **Overleaf 协作成员状态监控与贡献量化分析** 工具。通过 Playwright 被动监听已登录的 Overleaf 项目页面，将协作成员的实时上下线与光标位置记录到 SQLite（WAL 模式），支持从 Git 仓库或 Overleaf 历史记录量化分析每位作者的贡献，并提供零依赖的交互式 HTML 可视化看板。

> **合规与被动观测声明**：本工具仅被动观测你拥有合法访问权限的 Overleaf 项目页面事件，不导出 Cookie、不绕过身份验证，也不主动发送协作协议指令。

---

## 核心特性

- **实时在线状态与光标监控（`overleaf_presence_monitor.py`）**
  - 被动解析 Overleaf 实际使用的 Socket.IO v0.9（`/socket.io/1/websocket/...`）、Socket.IO v2–v4 以及 HTTP 长轮询帧。
  - 精准追踪成员上下线（`clientTracking.getConnectedUsers`、`clientTracking.clientUpdated`、`clientTracking.clientDisconnected`）、多标签页会话计数，以及自动映射为真实 `.tex`/`.bib` 文件路径的光标位置。
  - 内置健康检查、自动重连、登录态等待保护（`manual_intervention`）与滑动窗口帧去重。
  - 原生写入 SQLite（WAL 并发读写模式），可选 JSONL 输出与 `--anonymize` 脱敏模式。
- **Git / 历史修订贡献量化分析（`git_contributions.py`）**
  - **Git 模式**：自动 `git clone` / `git fetch` 拉取 Overleaf Git Bridge（`https://git.overleaf.com/<project_id>`）或任意 GitHub/GitLab/本地镜像仓库，解析全量 `git log --numstat`，并对当前 HEAD 文本文件运行 `git blame` 统计**现存留存行数与占比**。
  - **Overleaf Web History 自动回退**：在未开通 Git Bridge（如免费账号）或未配置 Git 凭据时，自动复用本地登录态调用 `/project/<id>/updates` 与 `/project/<id>/diff` 拉取修订历史与逐段增删统计。
  - 支持 `--all` 拉取全部可用历史，并内置 SQLite 增量缓存，已计算过 diff 的修订不会重复请求。
  - 量化维度包括：综合贡献占比、提交/修订次数、新增/删除/净增行数、新增字符数、现存行数（Blame）、活跃天数、主攻文件以及按文件归属占比。
- **零依赖可视化 HTML 看板（`dashboard.py` + `dashboard.html`）**
  - 后端仅用 Python 标准库，前端无任何外部 CDN 依赖，完全离线可用。
  - 包含顶部 KPI 卡片、可点击联动的协作成员卡片、本地时区活跃时间线、7×24 写作节律热力图、Git/历史贡献排行榜、按文件归属占比与可检索的实时事件流。
  - 支持 `--export report.html` 一键导出**单文件静态 HTML 快照**，无需启动服务器即可直接打开或分享。

---

## 快速开始

### 1. 安装依赖

需要 Python 3.10+ 及 Playwright Chromium：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

### 2. 启动实时成员监控

首次运行会弹出可见的 Chromium 窗口以便登录 Overleaf（登录态保存在本地 `~/.cache/overleaf-monitor`）：

```bash
python3 overleaf_presence_monitor.py \
  --project-url 'https://www.overleaf.com/project/<YOUR_PROJECT_ID>' \
  --db overleaf_presence.db \
  --no-jsonl
```

常用参数：
- `--headless`：登录态就绪后无头后台运行。
- `--anonymize`：不记录成员姓名和邮箱（仅保留加盐哈希 ID）。
- `--salt <STRING>`：自定义成员 ID 哈希盐值（也可通过环境变量 `OVERLEAF_MONITOR_SALT` 设置）。
- `--debug-frames`：记录脱敏后的未匹配非心跳帧，便于协议调试。

### 3. 同步并量化成员贡献

**自动模式**（优先尝试 Git，无权限时自动回退至 Overleaf Web History API）：

```bash
# 快速拉取近期修订与 diff
python3 git_contributions.py \
  --project-url 'https://www.overleaf.com/project/<YOUR_PROJECT_ID>' \
  --db overleaf_presence.db

# 拉取全部可用历史（自动增量跳过 SQLite 中已缓存的修订）
python3 git_contributions.py \
  --project-url 'https://www.overleaf.com/project/<YOUR_PROJECT_ID>' \
  --db overleaf_presence.db \
  --source history \
  --all
```

**Git 模式**（适用于 Overleaf Git Bridge、GitHub 同步仓库或本地仓库，附带 `git blame` 现存行数统计）：

```bash
python3 git_contributions.py \
  --git-url 'https://git.overleaf.com/<YOUR_PROJECT_ID>' \
  --db overleaf_presence.db \
  --source git
```

### 4. 打开实时看板或导出静态报告

```bash
# 启动本地实时看板：浏览器访问 http://127.0.0.1:8765
python3 dashboard.py --db overleaf_presence.db --port 8765

# 或导出免服务器的单文件 HTML 报告
python3 dashboard.py --db overleaf_presence.db --export report.html
```

---

## SQLite 数据表结构

所有实时遥测与贡献数据统一存储在单个 SQLite 数据库（`overleaf_presence.db`，WAL 模式）中：

| 表名 | 说明 |
|---|---|
| `members` | 成员聚合状态（姓名、邮箱、在线状态、活跃标签页数、最近文件与光标位置）。 |
| `clients` | 按浏览器会话（`client_id` → `member_id`）追踪多标签页上下线状态。 |
| `events` | 追加式时间序列事件流（`presence` / `cursor` / `lifecycle` / `debug_frame`）。 |
| `contrib_commits` | 每次提交/修订的作者、增删行数、增删字符数及文件明细。 |
| `contrib_blame` | Git 模式下通过 `git blame` 统计的各作者按文件现存行数。 |
| `contrib_runs` | 历史同步记录元数据（来源、时间、同步条数）。 |

---

## 项目结构

```text
overleaf-monitor/
├── assets/
│   └── cover.jpg                  # 仓库封面图
├── overleaf_presence_monitor.py   # 被动 Playwright 监控脚本 + SQLite/JSONL 写入
├── git_contributions.py           # Git 与 Overleaf 历史贡献分析模块
├── dashboard.py                   # 标准库 HTTP 服务、JSON API 与静态报告导出
├── dashboard.html                 # 零外部依赖的交互式看板前端
├── requirements.txt               # Python 依赖（playwright）
├── README.md                      # 英文主说明文档
├── README_zh.md                   # 中文说明文档
└── LICENSE                        # MIT 开源协议
```

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
