"""Run with PYTHONPATH=. python tests/managed_smoke.py. Uses only synthetic sessions."""
import asyncio
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import patch

from playwright.async_api import Browser, BrowserType
from playwright.sync_api import sync_playwright

from collector import Projects
from dashboard import make_handler, ThreadingHTTPServer, query_dashboard_data

URL = "https://www.overleaf.com/project/" + "a" * 24
expired = threading.Event()
history_calls = []
limited = threading.Event()


async def respond(route):
    if expired.is_set() or "session=demo" not in (await route.request.all_headers()).get("cookie", ""):
        await route.fulfill(status=401, body="login")
    elif "/updates?" in route.request.url:
        history_calls.append(route.request.url)
        if limited.is_set():
            await route.fulfill(status=429, body="private response")
            return
        await route.fulfill(json={"updates": [{"fromV": 1, "toV": 2, "meta": {"users": [{"name": "Alice" if URL in route.request.url else "Bob"}]}}]})
    else:
        await route.fulfill(content_type="text/html; charset=utf-8", body="<title>论文 A - Overleaf, Online LaTeX Editor</title>")


def mocked(method):
    async def launch(*args, **kwargs):
        context = await method(*args, **kwargs)
        await context.route("**/*", respond)
        return context
    return launch


def wait_until(test):
    for _ in range(100):
        if test():
            return
        time.sleep(.15)
    raise AssertionError("Timed out awaiting collector state")


def run(folder):
    db = Path(folder) / "test.db"
    projects = Projects(db)
    collector = projects.items["main"]
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(db, Path("dashboard.html"), projects))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root = f"http://127.0.0.1:{server.server_port}"
    with sync_playwright() as p:
        b = p.chromium.launch()
        t = b.new_page()
        t.set_default_timeout(10000)
        t.goto(root)
        assert t.request.get(root + "/assets/logo.svg").ok
        t.get_by_text("此项目尚未连接", exact=False).wait_for()
        assert "git_contributions.py" not in t.inner_text("#contrib-body")
        t.click('#setup-link')
        t.fill('#url', URL)
        t.select_option("#reuse", "")
        t.fill('#cookies', 'session=bad')
        t.click('[value=test]')
        t.get_by_text("无法访问项目历史", exact=False).wait_for()
        assert not collector.file.exists()
        t.set_input_files('#file', dict(name="test.json", mimeType="application/json",
                                        buffer=b'[{"name":"session","value":"demo","domain":".overleaf.com"}]'))
        t.click('[value=test]')
        t.get_by_text("连接成功", exact=False).wait_for()
        assert not collector.file.exists()
        t.click('[value=start]')
        t.wait_for_url(root + '/')
        wait_until(lambda: collector.history.startswith('已同步'))
        assert projects.public("main")["name"] == "论文 A", projects.public("main")["name"]
        assert projects.public("main")["alias"] == ""
        assert query_dashboard_data(db)["contributions"]["authors"][0]["author_name"] == "Alice"
        assert collector.file.stat().st_mode & 0o777 == 0o600
        assert "demo" not in t.request.get(root + "/api/setup").text()
        assert t.request.post(root + "/api/setup", data={"action":"forget"}).status == 403
        # Age the cache without waiting a minute, then exercise real page events.
        count = len(history_calls)
        collector.history_finished -= 61
        t.reload()
        t.wait_for_selector("#contrib-body tbody")
        wait_until(lambda: len(history_calls) > count and not collector.history_busy)
        t.reload()
        t.wait_for_selector("#contrib-body tbody")
        assert not collector.history_busy and len(history_calls) == count + 1
        collector.history_finished -= 11
        t.click("#refresh-btn")
        wait_until(lambda: len(history_calls) == count + 2 and not collector.history_busy)
        assert 1790 < collector.history_due - time.monotonic() <= 1800
        collector.history_finished -= 11
        t.reload()
        t.wait_for_selector('#history-now:enabled')
        t.click('#history-now')
        wait_until(lambda: len(history_calls) == count + 3 and not collector.history_busy)
        t.reload()
        t.wait_for_selector('#history-now:enabled')
        assert "增量同步完成" in t.locator('#history-log').text_content()
        assert "上次成功" in t.inner_text('#contrib-sync-info')
        assert '下次同步' in t.inner_text('#history-next')
        collector.history_due = 0
        wait_until(lambda: len(history_calls) == count + 4 and not collector.history_busy)
        limited.set()
        collector.history_due = 0
        wait_until(lambda: "429" in collector.history and not collector.history_busy)
        assert 290 < collector.history_due - time.monotonic() <= 300
        t.reload()
        t.get_by_text("修订列表 HTTP 429", exact=False).first.wait_for()
        assert "private response" not in t.inner_text("body")
        assert "Alice" in t.inner_text("#contrib-body")
        limited.clear()
        collector.history_finished -= 11
        t.click("#history-now")
        wait_until(lambda: collector.history.startswith("已同步"))
        second = "b" * 24
        t.click("#add-project")
        t.fill("#name", "Beta")
        t.fill("#url", "https://www.overleaf.com/project/" + second)
        t.click("[value=start]")
        t.wait_for_url(root + "/?project=" + second)
        beta = projects.items[second]
        wait_until(lambda: beta.history.startswith("已同步"))
        assert collector.status == beta.status == "监控中"
        assert beta.db != db
        assert t.request.get(root + "/api/dashboard?project=invalid").status == 404
        t.click('[data-range="all"]')
        t.wait_for_selector('#projects a[href*="range=all"]')
        assert "Bob" in t.inner_text("#contrib-body") and "Alice" not in t.inner_text("#contrib-body")
        t.click('#projects a[href*="project=main"]')
        t.wait_for_selector("#contrib-body tbody")
        assert "Alice" in t.inner_text("#contrib-body") and "Bob" not in t.inner_text("#contrib-body")
        assert t.locator("#projects a").count() == 2
        for c in (collector, beta):
            asyncio.run_coroutine_threadsafe(c.replace(None), c.loop).result()
        server.shutdown()
        projects = Projects(db)
        collector = projects.items["main"]
        wait_until(lambda: collector.history.startswith('已同步'))
        beta = projects.items[second]
        wait_until(lambda: beta.history.startswith("已同步"))
        assert projects.public(second)["name"] == "Beta"
        assert projects.public("main")["name"] == "论文 A", projects.public("main")["name"]
        assert projects.update(dict(action="forget", project=second))[0] == 200
        assert beta.db.exists() and not beta.file.exists() and collector.status == "监控中"
        expired.set()
        asyncio.run_coroutine_threadsafe(collector.replace(collector.config), collector.loop).result()
        wait_until(lambda: "重新登录" in collector.status)
        assert projects.update(dict(action="forget"))[0] == 200
        assert not collector.file.exists()
        print("Setup, history, restart and reset OK")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder, patch.object(Browser, 'new_context', mocked(Browser.new_context)), \
            patch.object(BrowserType, 'launch_persistent_context', mocked(BrowserType.launch_persistent_context)):
        run(folder)
