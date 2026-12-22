<p align="center">
  <img src="assets/cover.jpg" alt="论文的监视者 — Overleaf Monitor" width="100%" />
</p>

# 论文的监视者 (Overleaf Monitor)

[English](README.md) | [简体中文](README_zh.md)

> *“他们以余火为誓，终日守望于 Overleaf 的深渊之前——只为确认导师究竟有没有点开那篇 `main.tex`。”*

---

## 为什么你需要「论文的监视者」？

每个在 Overleaf 上写论文的人，大概都经历过以下灵魂拷问：

- **薛定谔的导师审稿**：导师周一早上豪迈地说“今天一定帮你仔细改一遍”。你等了一万年，到了周五晚上，导师终于上线了——在 `abstract.tex` 第 14 行停留了 **2.3 秒**，然后优雅地关掉了标签页。没有证据？现在你的 SQLite 里精确到毫秒。
- **量子态的合作者**：群里大家纷纷表示“正在全力推进 Section 3”，结果打开实时光标一看，三个人的光标齐刷刷停在 `Introduction` 第 1 行已经 48 小时没动过。
- **深夜作息大揭秘**：到底是谁总在凌晨 3:14 偷偷把你的 `\ref{eq:1}` 删了？7×24 写作节律热力图让你一眼识破谁是阴间战神、谁是养生早起党。
- **投稿前的贡献度终极审判**：谁写了 1400 行、谁删了 300 行、谁在 `git blame` 里留存了 60% 的最终正文、谁只在致谢里改了一个逗号？用数据说话，公平公正，童叟无欺。

**Overleaf Monitor（论文的监视者）** 是一个轻量、被动的 Overleaf 协作遥测与贡献量化工具：通过 Playwright 静默观测你已登录的 Overleaf 项目页面，把成员上下线、实时光标位置、Git / 历史修订贡献统统记进 SQLite，并附带一个零依赖的暗色科研遥测看板。

> **正经的合规声明**：本工具仅**被动监听**你拥有合法访问权限的 Overleaf 项目页面事件，不导出 Cookie、不绕过身份验证，也不主动向 Overleaf 发送任何协作协议指令。请仅用于你自己的合作项目，切勿用于未经授权的监控。

---

## 看板效果预览（伪数据示例）

<p align="center">
  <img src="assets/dashboard-preview.svg" alt="论文的监视者看板效果图" width="100%" />
</p>

---

## 核心装备

- **实时深渊守望者（`overleaf_presence_monitor.py`）**
  - 原生解码 Overleaf 线上实际使用的 **Socket.IO v0.9**（`/socket.io/1/websocket/...`），同时兼容 Socket.IO v2–v4 与 HTTP 长轮询。
  - 精准捕获 `clientTracking.getConnectedUsers`、`clientTracking.clientUpdated`、`clientTracking.clientDisconnected`，自动追踪多标签页会话，并将内部 `doc_id` 翻译为真实 `.tex` / `.bib` 文件路径与行列号。
  - 内置健康检查、断线自动重连、登录等待保护（不会在你输密码输到一半时刷新页面）与滑动窗口去重。
  - 默认写入 **SQLite（WAL 并发读写模式）**，支持可选 JSONL 与 `--anonymize` 脱敏模式。
- **法兰不死队贡献清算官（`git_contributions.py`）**
  - **Git 模式**：自动 `git clone` / `git fetch` 拉取 Overleaf Git Bridge（`https://git.overleaf.com/<project_id>`）或任意 GitHub/GitLab/本地镜像仓库，解析全量 `git log --numstat`，并对当前文本文件跑 `git blame` 统计**最终留存行数（Surviving Lines）**。
  - **Overleaf Web History 自动回退**：没开会员、用不了 Git Bridge？完全不慌！自动复用本地登录态调用 `/project/<id>/updates` 和 `/project/<id>/diff`，照样算出每个人的增删行数与字符数。
  - 支持 `--all` 拉取全部可用历史，自带 SQLite 增量缓存，跑过一次之后再同步只需几秒钟。
- **零依赖暗色遥测看板（`dashboard.py` + `dashboard.html`）**
  - 纯 Python 标准库后端 + 无任何外部 CDN 的前端页面，断网也能丝滑打开。
  - 顶部 KPI、可点击联动的成员卡片、本地时区活跃时间线、7×24 写作节律热力图、贡献排行榜、按文件归属占比、可搜索的实时事件流一应俱全。
  - 支持 `--export report.html` 一键导出**单文件静态 HTML 战报**，直接双击打开或发给合作者（请酌情考虑群内气氛）。

---

## Docker 一键启动

安装 Docker 和 Compose v2，进入项目目录或解压后的 Linux AMD64 离线包目录，执行：

```sh
./start.sh
```

脚本优先导入同目录的离线镜像，没有镜像时从源码构建。用普通用户启动，确保该用户可访问 Docker。打开 [首次配置](http://127.0.0.1:8766/setup)，输入本人有权访问的 Overleaf 项目编辑器地址。首个项目沿用原数据库和登录配置。

- **网页登录（推荐）**：选择「在网页中登录 Overleaf」，点击「打开 Overleaf 登录窗口」。核对临时 Chromium 的地址栏，在 Overleaf 官方页面完成登录，回到项目列表后点击「完成登录并开始监控」。无需在宿主机安装 Python，也无需复制 Cookie。登录服务和看板使用同一个镜像，Compose 启动两个容器，请同时更新镜像与 compose.yaml。
- **登录窗口**：登录容器不挂载项目数据库。noVNC 通过本机看板显示浏览器，私有 Unix 套接字连接两个服务。一次只打开一个临时浏览器，10 分钟后自动关闭。确认后仅将 Overleaf 会话交给采集器验证和保存。请仅在可信本机使用，不要将看板转发到公网。若第三方登录要求使用特定浏览器或本机安全密钥，可改用下方备选方式。
- **手动导入（可选）**：粘贴 Overleaf 请求的 Cookie 值（如 `name=value; other=value`），或上传该站点的 Cookie JSON 数组或 Playwright storage state。点击「测试连接」只验证项目历史访问权限。「验证并启动」会保存会话，开始实时采集并立即同步近期历史。此路径仅需 Docker。
- **宿主机浏览器（可选）**：有桌面环境时可按下方步骤安装本机 Playwright，然后在项目目录执行 `.venv/bin/python login.py`。在独立窗口中登录并打开项目，再在终端确认交给本机容器。自定义端口时加 `--port 端口号`。
- [看板](http://127.0.0.1:8766/) 每 5 秒刷新。后台每 30 分钟同步最近至多 120 条修订，每轮最多获取 60 个文件差异。登录失效时在「管理登录」更新会话。可选择「停止并清除登录」，数据库仍保留。本地清除不会撤销服务端会话。
- **多项目**：在看板点击「＋ 添加项目」，填写编辑器地址。名称留空时连接后自动获取，手动填写的名称优先。可以复用已配置项目的登录，或为新项目重新登录。验证通过后会并行采集，切换网页不会暂停其他项目。项目总览列出在线人数和当前时段活动次数，点击项目卡片可切换详情并保留时间范围。成员筛选和搜索随切换重置。
- 每个新增项目位于 `data/projects/<项目ID>/`，各自有数据库、项目名称和独立的登录配置。复用登录会复制一份会话，清除某个项目的登录不会清除其他副本。每个运行中的项目会启动独立浏览器，资源用量随项目数增加。可用 `.venv/bin/python login.py --project new` 在本机浏览器中添加项目。
- 首个项目数据库位于 `data/overleaf_presence.db`，登录信息明文存放于 `data/.session/config.json`（权限 0600）。只导入本人 Overleaf 站点的 Cookie，勿分享登录文件、整个目录或提交到 Git。看板无独立密码，仅限可信本机使用，不要公开端口。已有独立采集进程时，避免对同一项目重复采集。
- 切换数据目录或端口可运行 `OVERLEAF_DATA_DIR=./other DASHBOARD_PORT=8767 ./start.sh`。保留 SQLite 的 WAL 和 SHM 辅助文件。停止用 `docker compose down`，重启自动恢复。开发时从源码重建用 `docker compose up -d --build`。

## 不使用 Docker 时的快速上手

### 1. 安装依赖

需要 Python 3.10+ 和 Playwright Chromium：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

### 2. 开启实时守望

首次运行会打开一个可见的 Chromium 窗口让你登录 Overleaf（登录态保存在本地 `~/.cache/overleaf-monitor`，以后就不用重复登录了）：

```bash
python3 overleaf_presence_monitor.py \
  --project-url 'https://www.overleaf.com/project/<你的项目ID>' \
  --db overleaf_presence.db \
  --no-jsonl
```

常用参数：
- `--headless`：登录态就绪后切到后台无头模式默默守望。
- `--anonymize`：脱敏模式，不记录姓名与邮箱，只保留加盐哈希 ID。
- `--include-self`：在实时状态中保留监控浏览器自身会话（默认通过 `joinProjectResponse.publicId` 自动剔除）。
- `--salt <STRING>`：自定义成员 ID 哈希盐值（也可用环境变量 `OVERLEAF_MONITOR_SALT`）。
- `--debug-frames`：顺手记录脱敏后的未匹配非心跳帧，排查协议变动用。

### 3. 拉取并量化成员贡献

**自动模式**（优先走 Git，没有 Git 权限时自动平滑回退到 Overleaf 网页历史接口）：

```bash
# 快速拉取近期修订与 diff
python3 git_contributions.py \
  --project-url 'https://www.overleaf.com/project/<你的项目ID>' \
  --db overleaf_presence.db

# 拉取全部可用历史（自动增量跳过数据库里已缓存的 diff）
python3 git_contributions.py \
  --project-url 'https://www.overleaf.com/project/<你的项目ID>' \
  --db overleaf_presence.db \
  --source history \
  --all
```

**纯 Git 模式**（如果你有 Overleaf Git Bridge 权限、GitHub 同步仓库或本地仓库，附带 `git blame` 留存行数）：

```bash
python3 git_contributions.py \
  --git-url 'https://git.overleaf.com/<你的项目ID>' \
  --db overleaf_presence.db \
  --source git
```

### 4. 打开看板或导出单文件战报

```bash
# 启动实时自动刷新看板：浏览器访问 http://127.0.0.1:8765
python3 dashboard.py --db overleaf_presence.db --port 8765

# 或者导出免服务器的单文件 HTML 快照
python3 dashboard.py --db overleaf_presence.db --export report.html
```

---

## SQLite 数据表一览

所有监控记录与贡献统计统一存放在 `overleaf_presence.db`（WAL 模式）：

| 表名 | 用途 |
|---|---|
| `members` | 成员当前聚合状态（姓名、邮箱、是否在线、活跃标签页数、最后编辑的文件与行列号）。 |
| `clients` | 按浏览器会话（`client_id` → `member_id`）精确追踪多开标签页的上下线。 |
| `events` | 追加式时间序列事件流（`presence` / `cursor` / `lifecycle` / `debug_frame`）。 |
| `contrib_commits` | 每次提交/修订的作者、增删行数、增删字符数及改动文件清单。 |
| `contrib_blame` | Git 模式下各作者在当前手稿中的现存留存行数（按文件统计）。 |
| `contrib_runs` | 历史同步记录元数据（数据来源、同步时间、同步条数）。 |

---

## 项目结构

```text
overleaf-monitor/
├── assets/
│   ├── cover.jpg                  # 法兰不死队风仓库封面图
│   └── dashboard-preview.svg      # 看板效果图（伪数据）
├── overleaf_presence_monitor.py   # 被动 Playwright 监控脚本 + SQLite/JSONL 写入
├── git_contributions.py           # Git 与 Overleaf 历史贡献量化分析
├── dashboard.py                   # 标准库 HTTP 服务、JSON API 与静态报告导出
├── dashboard.html                 # 零外部依赖的交互式看板前端
├── requirements.txt               # Python 依赖（playwright）
├── README.md                      # 英文主说明文档
├── README_zh.md                   # 中文说明文档（本文件）
└── LICENSE                        # MIT 开源协议
```

---

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。祝各位科研人早日过审，导师秒回，合作者永不咕咕。
