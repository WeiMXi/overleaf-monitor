"""Independent project collectors for the loopback-only dashboard."""
import asyncio
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

from git_contributions import history_from_page, load_cached_commit_ids, save_contributions
from overleaf_presence_monitor import Monitor, SQLiteStore

BASE = os.environ.get("OVERLEAF_BASE_URL", "https://www.overleaf.com").strip().rstrip("/") or "https://www.overleaf.com"
_PROJECT_RE = re.compile(r"^(https?://[^/?#]+(?:/[^?#]*?)?)/project/([0-9a-f]{24})/?(?:[?#].*)?$", re.I)


def project_url(value):
    match = _PROJECT_RE.fullmatch(value.strip())
    if not match:
        raise ValueError("请填写 Overleaf 编辑器的项目地址（如 https://www.overleaf.com/project/<24位ID> 或自托管地址）")
    base = match[1].rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("项目地址必须以 http:// 或 https:// 开头")
    return f"{base}/project/{match[2].lower()}"


def base_url_for_project(url):
    match = _PROJECT_RE.fullmatch(url.strip())
    if match:
        return match[1].rstrip("/")
    parsed = urlsplit(url.strip())
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return BASE


def cookies_from(text, target_url=None):
    text = text.strip()
    if text.startswith(("[", "{")):
        items = json.loads(text)
        if isinstance(items, dict):
            items = items.get("cookies", [items])
    else:
        pairs = re.sub(r"(?i)^cookie:\s*", "", text).split(";")
        items = [dict(zip(("name", "value"), pair.strip().split("=", 1))) for pair in pairs if pair.strip()]
    base = base_url_for_project(target_url) if target_url else BASE
    parsed = urlsplit(base)
    target_host = (parsed.hostname or "").lower()
    is_https = parsed.scheme == "https"
    cookies = {}
    for item in items:
        domain = str(item.get("domain", "")).lstrip(".").lower()
        if domain and target_host:
            if target_host != domain and not target_host.endswith("." + domain):
                continue
        name, value = item["name"], item["value"]
        if not re.fullmatch(r"[A-Za-z0-9_.$-]+", name) or not re.fullmatch(r"[^;\s\x00-\x1f]+", value):
            raise ValueError("Cookie 格式无效")
        cookies[name] = dict(name=name, value=value, url=f"{parsed.scheme}://{parsed.netloc}/",
                             secure=is_https, httpOnly=True)
    if not cookies:
        raise ValueError("缺少匹配的 Overleaf Cookie")
    return list(cookies.values())


async def verify(config):
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        try:
            ctx = await browser.new_context()
            await ctx.add_cookies(config["cookies"])
            page = await ctx.new_page()
            response = await page.goto(config["url"] + "/updates?min_count=1",
                                       wait_until="domcontentloaded", timeout=20000)
            if not response or not response.ok or not page.url.startswith(config["url"] + "/updates?"):
                return False
            return isinstance((await response.json()).get("updates"), list)
        finally:
            await browser.close()


class Collector:
    def __init__(self, db, loop):
        self.db = db
        self.metadata = db.parent / "project.json"
        self.name = ""
        self.detected_name = ""
        SQLiteStore(db).close()
        self.file = db.parent / ".session" / "config.json"
        self.file.parent.mkdir(mode=0o700, exist_ok=True)
        self.loop = loop
        self.task = None
        self.config = None
        self.status = "等待配置"
        self.history = "未启动"
        with sqlite3.connect(db) as conn:
            row = conn.execute("SELECT project_url FROM events WHERE project_url IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
            self.project = row[0] if row else ""
        if self.metadata.exists():
            meta = json.loads(self.metadata.read_text())
            self.project = self.project or project_url(meta["url"])
            self.name = meta.get("name", "")
            self.detected_name = meta.get("detected_name", "")
        if self.file.exists():
            try:
                config = json.loads(self.file.read_text())
                config = self.parse(config["url"], json.dumps(config["cookies"]))
                asyncio.run_coroutine_threadsafe(self.replace(config), self.loop).result()
            except Exception:
                self.status = "配置读取失败，请重新登录"

    def parse(self, url, text):
        url = project_url(url)
        if self.project and project_url(self.project) != url:
            raise ValueError("数据库已有其他项目，请为新项目挂载空目录")
        return dict(url=url, cookies=cookies_from(text, url))

    def public(self):
        return dict(url=self.project, configured=self.config is not None,
                    status=self.status, history=self.history)

    def save(self, config, name):
        if config:
            self.write_json(self.file, config)
        else:
            self.file.unlink(missing_ok=True)
        asyncio.run_coroutine_threadsafe(self.replace(config, name), self.loop).result()

    @staticmethod
    def write_json(path, data):
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
            try:
                json.dump(data, f)
                f.flush()
                os.replace(f.name, path)
            finally:
                Path(f.name).unlink(missing_ok=True)

    def persist_metadata(self):
        self.write_json(self.metadata, dict(url=self.project, name=self.name, detected_name=self.detected_name))

    async def replace(self, config, name=None):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.config = config
        self.history = "等待同步" if config else "未启动"
        self.status = "正在连接" if config else "已停止"
        if config:
            self.project = config["url"]
            if name is not None:
                self.name = name
                self.persist_metadata()
            self.task = asyncio.create_task(self.run(config))

    async def run(self, config):
        while True:
            try:
                with tempfile.TemporaryDirectory() as profile:
                    monitor = Monitor(config["url"], None, Path(profile), "local-monitor",
                                      db_path=self.db, session_cookies=config["cookies"])
                    task = asyncio.create_task(monitor.run(True))
                    try:
                        await self.watch(monitor, task)
                    finally:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
            except Exception:
                self.status = "采集异常，30 秒后重试"
            await asyncio.sleep(30)

    async def watch(self, monitor, task):
        due = 0
        title_due = 0
        pid = self.project.rsplit("/", 1)[1]
        while not task.done():
            await asyncio.sleep(2)
            page = monitor.page
            if monitor.access_denied or monitor.state == "manual_intervention" or (
                    page and page.url not in ("about:blank", "") and not page.url.startswith(self.project)):
                self.history = "同步暂停"
                self.status = "请重新登录或检查项目权限"
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await asyncio.Event().wait()  # Wait for replacement credentials without retrying a rejected session.
            if monitor.state != "connected" or not page or not page.url.startswith(self.project):
                self.status = "连接中 · " + monitor.state
                continue
            self.status = "监控中"
            if not self.name and time.monotonic() >= title_due:
                try:
                    candidate = monitor.project_name
                    if not candidate:
                        title = await page.title()
                        match = re.fullmatch(r"(.+?)\s+[-–—|]\s+Overleaf(?:,.*)?", title.strip(), re.I)
                        if match and match[1].lower() not in ("login", "log in", "loading", "error", "project not found"):
                            candidate = match[1].strip()
                    if candidate and candidate != self.detected_name:
                        self.write_json(self.metadata, dict(url=self.project, name=self.name, detected_name=candidate))
                        self.detected_name = candidate
                    title_due = time.monotonic() + (30 if candidate else 5)
                except Exception:
                    # A navigation may invalidate the page while the editor loads.
                    title_due = time.monotonic() + 5
            if time.monotonic() < due:
                continue
            self.history = "同步中"
            try:
                cached = load_cached_commit_ids(self.db, pid)
                commits, note = await history_from_page(page, pid, cached)
                save_contributions(self.db, "overleaf_history", pid, self.project, commits, [], note)
                self.history = "已同步 · 每 30 分钟更新"
                due = time.monotonic() + 1800
            except Exception:
                self.history = "同步失败，请检查登录和网络 · 5 分钟后重试"
                due = time.monotonic() + 300
        await task


class Projects:
    """Keep the original database in place. Extra projects each get their own directory."""

    def __init__(self, db):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.lock = threading.Lock()
        self.root = db.parent / "projects"
        self.items = {"main": Collector(db, self.loop)}
        for meta in sorted(self.root.glob("*/project.json")):
            key = meta.parent.name
            if re.fullmatch("[a-f0-9]{24}", key):
                self.items[key] = Collector(meta.parent / "overleaf_presence.db", self.loop)

    def public(self, key):
        items = self.items.copy()
        projects = [dict(id=k, name=c.name or c.detected_name, alias=c.name, **c.public()) for k, c in items.items()]
        current = next(p for p in projects if p["id"] == key)
        return dict(**current, base_url=BASE, projects=projects)

    def update(self, data):
        if not self.lock.acquire(blocking=False):
            return 409, "正在验证其他项目，请稍后重试", None
        try:
            action = data["action"]
            key = data.get("project", "main")
            current = self.items.get(key)
            if action == "forget" and current:
                current.save(None, "")
                return 200, "已停止该项目并清除其登录信息", key
            if action not in ("test", "start") or (not current and key != "new"):
                return 400, "未知项目或操作", None
            url = project_url(data["url"])
            if key == "new":
                if any(c.project == url for c in self.items.values()):
                    return 409, "该项目已存在，请在看板中选择该项目管理登录", None
                key = url.rsplit("/", 1)[1] if self.items["main"].project else "main"
                current = self.items.get(key)
            if current and current.project and project_url(current.project) != url:
                return 409, "请使用添加项目入口，原项目数据会保留", None
            source = data.get("reuse")
            if source:
                saved = self.items[source].config
                if not saved:
                    return 400, "原项目已退出，请重新登录", None
                cookies = saved["cookies"]
            else:
                cookies = cookies_from(data["cookies"], url)
            config = dict(url=url, cookies=cookies)
            name = data.get("name", current.name if current else "").strip()[:64]
            if not asyncio.run(verify(config)):
                return 400, "无法访问项目历史，请检查登录状态和项目权限", None
            if action == "test":
                return 200, "连接成功，可以启动监控", key
            if not current:
                current = Collector(self.root / key / "overleaf_presence.db", self.loop)
            current.save(config, name)
            self.items[key] = current
            return 200, "已启动", key
        except (ValueError, KeyError, TypeError, AttributeError):
            return 400, "请检查项目地址、登录来源和 Cookie 格式", None
        except Exception:
            return 503, "连接失败，请检查网络、登录状态及数据目录权限", None
        finally:
            self.lock.release()
