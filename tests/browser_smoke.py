"""Isolated Docker test with a synthetic Overleaf site and private /bridge tmpfs."""
import asyncio
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import patch

from playwright.async_api import Browser, BrowserType
from playwright.sync_api import sync_playwright

import browser_login
from collector import Projects
from dashboard import make_handler, ThreadingHTTPServer

URL = "https://www.overleaf.com/project/" + "a" * 24


async def respond(route):
    if route.request.url.endswith("/login"):
        await route.fulfill(content_type="text/html", body=f"<script>location.replace('{URL}')</script>")
    elif "/updates?" in route.request.url:
        assert "example=synthetic" in (await route.request.all_headers()).get("cookie", "")
        await route.fulfill(json={"updates": []})
    else:
        await route.fulfill(content_type="text/html", headers={"Set-Cookie":"example=synthetic; Path=/; HttpOnly; Secure"},
                            body="<title>Mock - Overleaf</title><h1>Test project</h1>")


def mocked(method):
    async def launch(*args, **kwargs):
        context = await method(*args, **kwargs)
        await context.route("**/*", respond)
        return context
    return launch


def run(folder):
    Path("/tmp/.X11-unix").mkdir(exist_ok=True)
    login = browser_login.Login()
    async def serve():
        server = await asyncio.start_unix_server(login.handle, path=browser_login.CONTROL)
        await server.serve_forever()
    threading.Thread(target=asyncio.run, args=(serve(),), daemon=True).start()
    projects = Projects(Path(folder) / "test.db")
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(projects.items["main"].db, Path("dashboard.html"), projects))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    root = f"http://127.0.0.1:{server.server_port}"
    with sync_playwright() as p:
        b = p.chromium.launch()
        t = b.new_page()
        t.set_default_timeout(12000)
        t.on("pageerror", lambda e: print("JS", e))
        t.on("console", lambda msg: print(msg.text[:120]) if msg.type == "error" else None)
        t.goto(root + "/setup")
        t.fill("#url", URL)
        for mode in ("cancel", "finish"):
            t.click('[value=open]')
            try:
                t.get_by_text("请在上方浏览器中操作").wait_for()
                t.wait_for_function("document.querySelector('#screen canvas')?.width === 1200")
            except Exception:
                print(t.inner_text('body')[-320:])
                raise
            t.click('#' + mode)
            if mode == "cancel":
                for _ in range(80):
                    if login.token is None:
                        break
                    time.sleep(.1)
                assert not projects.items["main"].file.exists() and not login.token
        t.wait_for_url(root + '/')
        assert projects.items["main"].file.exists() and not login.token
        assert 'synthetic' not in t.request.get(root + '/api/setup').text()
        print("Browser window, cancellation, completion and session isolation OK")
        asyncio.run_coroutine_threadsafe(projects.items["main"].replace(None), projects.loop).result()
    server.shutdown()


with tempfile.TemporaryDirectory() as folder, patch.object(Browser, 'new_context', mocked(Browser.new_context)), \
        patch.object(BrowserType, 'launch_persistent_context', mocked(BrowserType.launch_persistent_context)):
    run(folder)
