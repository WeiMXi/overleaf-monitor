<p align="center">
  <img src="assets/cover.jpg" alt="论文的监视者 — Overleaf Monitor" width="100%" />
</p>

# 论文的监视者 (Overleaf Monitor)

[English](README.md) | [简体中文](README_zh.md)

[下载 Linux AMD64 离线包](https://github.com/WeiMXi/overleaf-monitor/releases/latest/download/overleaf-monitor-offline-amd64.tar) · [镜像和 SHA256SUMS](https://github.com/WeiMXi/overleaf-monitor/releases/latest) · [手动构建](https://github.com/WeiMXi/overleaf-monitor/actions/workflows/docker-release.yml)

每次推送或手动运行都会构建和测试镜像。默认分支更新 `latest`，其他分支和标签各自更新预发布版。解压离线包后，在 `overleaf-monitor` 目录执行 `./start.sh`。

> *“他们以余火为誓，终日守望于 Overleaf 的深渊之前——只为确认导师究竟有没有点开那篇 `main.tex`。”*

---

## 为什么你需要「论文的监视者」？

每个在 Overleaf 上写论文的人，大概都经历过以下灵魂拷问：

- **薛定谔的导师审稿**：导师周一早上豪迈地说“今天一定帮你仔细改一遍”。你等了一万年，到了周五晚上，导师终于上线了——在 `abstract.tex` 第 14 行停留了 **2.3 秒**，然后优雅地关掉了标签页。没有证据？现在你的 SQLite 里精确到毫秒。
- **量子态的合作者**：群里大家纷纷表示“正在全力推进 Section 3”，结果打开实时光标一看，三个人的光标齐刷刷停在 `Introduction` 第 1 行已经 48 小时没动过。
- **深夜作息大揭秘**：到底是谁总在凌晨 3:14 偷偷把你的 `\ref{eq:1}` 删了？7×24 写作节律热力图让你一眼识破谁是阴间战神、谁是养生早起党。
- **投稿前的贡献度终极审判**：谁写了 1400 行、谁删了 300 行、谁在 `git blame` 里留存了 60% 的最终正文、谁只在致谢里改了一个逗号？看板里的成员贡献占比图帮你用数据说话，公平公正，童叟无欺。

**Overleaf Monitor（论文的监视者）** 是一个轻量、被动的 Overleaf 协作遥测与贡献量化工具：通过 Playwright 静默观测你已登录的 Overleaf 项目页面，把成员上下线、实时光标位置、Git / 历史修订贡献统统记进 SQLite，并附带一个零依赖的暗色科研遥测看板——既支持 **Docker 一键拉起（自带网页内登录 + 多项目同时守望）**，也支持本地 Python 轻量运行。

> **正经的合规声明**：本工具仅**被动监听**你拥有合法访问权限的 Overleaf 项目页面事件，不绕过身份验证，也不主动向 Overleaf 发送任何协作协议指令。请仅在可信本机运行并用于你自己的合作项目，切勿将看板暴露到公网或泄露本地会话目录。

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
  - 自动剔除监控器自身会话（再也不会“自己监视自己，以为有人上线白高兴一场”），断线重连自动对齐陈旧会话，过滤孤儿断线事件。
  - 默认写入 **SQLite（WAL 并发读写模式）**，支持可选 JSONL 与 `--anonymize` 脱敏模式。
- **法兰不死队贡献清算官（`git_contributions.py`）**
  - **Git 模式**：自动 `git clone` / `git fetch` 拉取 Overleaf Git Bridge（`https://git.overleaf.com/<project_id>`）或任意 GitHub/GitLab/本地镜像仓库，解析全量 `git log --numstat`，并对当前文本文件跑 `git blame` 统计**最终留存行数（Surviving Lines）**。
  - **Overleaf Web History 自动回退**：没开会员、用不了 Git Bridge？完全不慌！自动复用本地登录态调用 `/project/<id>/updates` 和 `/project/<id>/diff`，照样算出每个人的增删行数与字符数。
  - 支持 `--all` 拉取全部可用历史，自带 SQLite 增量缓存，跑过一次之后再同步只需几秒钟。
- **Docker 一键营地 & 多项目并行守望（`start.sh`、`compose.yaml`、`collector.py`）**
  - 无需在宿主机配 Python 或手动抠 Cookie：一键启动双容器，内置**隔离的临时 Chromium + noVNC 网页登录窗口**（私有 Unix 套接字通信、不挂载数据库、10 分钟自动焚毁）。
  - **支持自托管 Overleaf**：除官方 `overleaf.com` 外，直接支持任意自定义域名、端口、局域网 HTTP 地址及子路径部署（如 `https://overleaf.lab.edu/project/<id>` 或 `https://tex.example.com/overleaf/project/<id>`）。
  - **多项目同时看守**：同时挂着 3 篇论文？在看板点一下「＋ 添加项目」，每个项目独立进程、独立 SQLite、独立登录态，切换查看互不打扰。
  - 首次接入或从旧版升级后，后台会补齐当前账号可读取的全部修订与文件差异。已完成的批次会保存到数据库，重启后可复用。此后每 30 分钟增量同步，读到上次成功同步的最新修订即停止。
- **Telegram & SMTP 定时传书（`notifier.py` + `notifications.html`）**
  - 内置零依赖后台定时调度器，支持**每日定时（如 22:00）**或**每 N 小时**自动汇总全部监控项目的在线人数、成员活跃分钟数、热点文件与累计贡献排行。
  - 同时支持 **Telegram Bot**（支持自定义反代 API 地址）与 **SMTP 邮件**（SSL / STARTTLS，自带暗色 HTML 精美战报与纯文本回退）。
  - 可在看板右上角点击 **「定时汇报」**（`/notifications`）可视化配置、一键测试、预览内容或立即发送，也可配合系统 `crontab` 独立命令行调用。
- **可选 Keycloak 统一登录 & 多用户隔离（`auth.py` + `users.html`）**
  - 默认关闭，零侵入；设置 `KEYCLOAK_ENABLED=1` 即可开启标准 **OIDC Authorization Code + PKCE (S256)** 登录与 `HttpOnly` 签名会话，适合课题组/实验室多人共用一台服务器。
  - **严格按用户隔离**：每位登录用户的 Overleaf 项目、SQLite 数据库、Cookie 会话和定时汇报配置全部独立存放在 `data/users/<用户哈希>/`，互不可见。
  - 首位登录者（或拥有 `KEYCLOAK_ADMIN_ROLE` / 在 `KEYCLOAK_ADMIN_USERS` 名单中的用户）自动成为管理员，可在 `/admin/users` 页面管理用户角色、项目数量配额或一键启用/禁用账号。
- **零依赖暗色遥测看板（`dashboard.py` + `dashboard.html`）**
  - 纯 Python 标准库后端 + 无任何外部 CDN 的前端页面，断网也能丝滑打开。
  - 项目总览卡片、顶部 KPI、可点击联动的成员卡片、本地时区活跃时间线、7×24 写作节律热力图、成员贡献占比图与排行榜、按文件归属占比、可搜索的实时事件流一应俱全。
  - 支持 `--export report.html` 一键导出**单文件静态 HTML 战报**，直接双击打开或发给合作者（请酌情考虑群内气氛）。

---

## Docker 一键启动（推荐）

装好 Docker 和 Docker Compose v2，进入项目目录（或解压后的 Linux AMD64 离线包目录），一行命令点火传火：

```bash
./start.sh
```

脚本会自动检测同目录下是否有离线镜像包 `overleaf-monitor-linux-amd64.tar.gz`；有就直接导入，没有就从本地源码自动构建，然后拉起 `dashboard` 与隔离的 `login` 双容器。

### 1. 首次配置与登录 Overleaf

打开 [http://127.0.0.1:8766/setup](http://127.0.0.1:8766/setup)，粘贴你有权访问的 Overleaf 项目编辑器网址，任选一种登录方式：

- **网页内直接登录（最省心）**：选择「在网页中登录 Overleaf」→ 点击「打开 Overleaf 登录窗口」。核对临时 Chromium 的地址栏，在 Overleaf 官方页面正常登录并回到项目列表，点击「完成登录并开始监控」即可。
- **手动导入 Cookie（备选）**：粘贴 Overleaf 请求的 `Cookie` 头（如 `name=value; ...`）或上传 Cookie JSON / Playwright storage state，点击「测试连接」验证后即可启动。
- **宿主机浏览器登录（适合特殊 SSO / 硬件密钥）**：按下方步骤装好本机 Playwright 后，运行 `.venv/bin/python login.py`（自定义端口加 `--port <端口>`），在本机窗口登录完成并交给容器即可。

启动后访问 [http://127.0.0.1:8766/](http://127.0.0.1:8766/)，看板每 5 秒自动刷新，后台每 30 分钟自动同步一次修订贡献。打开或重新加载项目看板时，如果上次同步已结束至少 60 秒，服务器会再次同步。点击「立即刷新」可提前触发（间隔至少 10 秒）。同一项目的并发请求合并处理，5 秒轮询只读取数据库。成员无需登录服务器或执行脚本。

贡献面板显示上次成功时间、下次计划时间和每个项目最近 30 条同步日志。点击「立即同步历史」可单独触发更新。失败后保留已有数据，通常 5 分钟后重试。登录或访问权限失效时需重新连接项目。可获取的历史范围取决于 Overleaf 的保留策略与当前账号权限。

### 2. 多项目同时守望

想一边盯着主论文、一边盯着回复信和组会稿？点击看板右上角 **「＋ 添加项目」**：

- 项目名称可留空（连上后自动从编辑器抓取），手动填写的名称优先显示。
- 可直接复用已有项目的登录态（独立复制，互不影响），也可为新项目单独登录。
- 点击顶部项目卡片即可丝滑切换视图并保留当前时间范围，后台其他项目继续并行采集不中断。
- 首个项目数据保存在 `data/overleaf_presence.db` 与 `data/.session/config.json`；新增项目各自隔离存放在 `data/projects/<项目ID>/`。

### 3. 常用运维与安全提醒

```bash
# 自定义数据目录、端口，或默认自托管 Overleaf 站点地址
OVERLEAF_BASE_URL=https://overleaf.example.com OVERLEAF_DATA_DIR=./other DASHBOARD_PORT=8767 ./start.sh

# 停止容器（数据与登录态会保留，下次启动自动恢复采集）
docker compose down

# 修改源码后重新构建
docker compose up -d --build
```

- **仅限可信本机使用**：看板没有独立密码，默认只绑定 `127.0.0.1`，请勿转发到公网。
- **妥善保管 `data/` 目录**：登录凭证以明文存放在 `data/.session/config.json`（权限 `0600`），切勿分享 `data/` 目录或误提交到 Git。会话失效或不想再监控时，可在看板「管理登录」中更新或清除本地登录（清除登录不会删掉历史数据库）。

---

## 本地 Python 运行（不使用 Docker）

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

### 5. 配置 Telegram & SMTP 定时汇报

点击看板右上角 **「定时汇报」**（或直接访问 `/notifications`），即可配置每日定时或固定间隔的自动战报推送（支持 Telegram Bot 与 QQ/163/Gmail 等 SMTP 邮箱，配置保存在 `.session/notifications.json`，权限 `0600`，Token 和密码不会回显到网页）。

也可以在命令行预览或配合 `crontab` 定时发送：

```bash
# 仅在终端预览汇报内容（不发送）
python3 notifier.py --db overleaf_presence.db --range 24h --dry-run

# 读取已保存配置（或环境变量 TG_BOT_TOKEN / SMTP_HOST 等）立即发送一次
python3 notifier.py --db overleaf_presence.db --send-now
```

### 6. 可选：对接 Keycloak 登录与多用户管理

如果打算给整个课题组一起部署，可以通过环境变量一键开启 Keycloak OIDC 登录（默认关闭）：

```bash
KEYCLOAK_ENABLED=1 \
KEYCLOAK_ISSUER=https://auth.example.com/realms/my-realm \
KEYCLOAK_CLIENT_ID=overleaf-monitor \
KEYCLOAK_CLIENT_SECRET=<可选客户端密钥> \
PUBLIC_BASE_URL=https://monitor.example.com \
./start.sh
```

- 在 Keycloak 客户端的 **Valid Redirect URIs** 中添加 `<PUBLIC_BASE_URL>/auth/callback`（本地测试为 `http://127.0.0.1:8766/auth/callback`）。
- 首位登录的用户（或命中 `KEYCLOAK_ADMIN_ROLE` / `KEYCLOAK_ADMIN_USERS`）自动获得 `admin` 权限，看板右上角会出现 **「用户管理」** 入口（`/admin/users`），可调整成员角色、项目配额或禁用账号。
- 如需关闭自动注册，可设置 `ALLOW_SELF_REGISTRATION=0`。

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
├── start.sh                       # Docker 一键启动脚本（优先加载本地离线镜像包）
├── compose.yaml                   # 双容器编排（看板主服务 + 隔离 noVNC 登录服务）
├── Dockerfile                     # 容器镜像构建文件
├── collector.py                   # 多项目后台采集与定时历史同步调度器
├── browser_login.py               # 隔离临时 Chromium + noVNC 网页登录服务
├── login_bridge.py                # 看板与登录容器间的私有 Unix 套接字桥接
├── login.py                       # 可选的宿主机浏览器登录辅助脚本
├── setup.html                     # 网页首次配置与登录管理界面
├── notifier.py                    # 零依赖 Telegram & SMTP 定时汇报与调度器
├── notifications.html             # 定时汇报可视化配置与测试界面
├── auth.py                        # 可选 Keycloak OIDC (PKCE) 登录与多用户工作区隔离
├── users.html                     # 管理员多用户管理界面 (/admin/users)
├── overleaf_presence_monitor.py   # 被动 Playwright 监控脚本 + SQLite/JSONL 写入
├── git_contributions.py           # Git 与 Overleaf 历史贡献量化分析
├── dashboard.py                   # 标准库 HTTP 服务、JSON API 与静态报告导出
├── dashboard.html                 # 零外部依赖的交互式看板前端
├── tests/                         # 浏览器登录与多项目托管模式冒烟测试
├── requirements.txt               # Python 依赖（playwright）
├── README.md                      # 英文主说明文档
├── README_zh.md                   # 中文说明文档（本文件）
└── LICENSE                        # MIT + NO CLAUDE License (MITNC-1.0)
```

---

## 许可协议

本项目采用 **MIT + NO CLAUDE License (MITNC-1.0)**（`SPDX-License-Identifier: LicenseRef-MITNC-1.0`）——对除 Anthropic 及其关联方/模型之外的所有个人与组织授予与 MIT 相同的宽松许可。详见 [LICENSE](LICENSE)。

祝各位科研人早日过审，导师秒回，合作者永不咕咕。

### 重连与活动统计

SQLite 保留原始事件。面板和定时报告将在线列表快照作为状态基准，过滤同一项目、同一连接的重复在线通知和重复光标位置。连接断开后重新建立基准。先去重再按时间筛选，避免将跨时段的持续在线误计为新上线。当前在线人数单独统计。
