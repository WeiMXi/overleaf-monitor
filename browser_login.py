"""Temporary GUI Chromium in a separate container, with no project data mount."""
import asyncio
from contextlib import AsyncExitStack
import json
import os
from pathlib import Path
import secrets
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

from collector import BASE, base_url_for_project, project_url

BRIDGE = Path("/bridge")
CONTROL = BRIDGE / "control"
TTL = 600


async def spawn(stack, *cmd):
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.DEVNULL)

    async def stop():
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()

    stack.push_async_callback(stop)
    return proc


async def ready(proc, path):
    for _ in range(100):
        if proc.returncode is not None:
            raise RuntimeError("Display process exited")
        if path.is_socket():
            return
        await asyncio.sleep(.05)
    raise TimeoutError()


class Login:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.token = None
        self.stack = None

    async def close(self):
        if self.stack:
            self.timer.cancel()
            self.token = None
            self.ctx = None
            stack, self.stack = self.stack, None
            await stack.aclose()

    async def expire(self, token):
        async with self.lock:
            if self.token == token:
                await self.close()

    async def start(self, url):
        if self.token:
            return {"error": "已有登录窗口，请先完成或取消，或等待 10 分钟超时"}
        token = secrets.token_hex(24)
        display = BRIDGE / token
        async with AsyncExitStack() as stack:
            stack.callback(display.unlink, missing_ok=True)
            x = await spawn(stack, "Xvfb", ":99", "-screen", "0", "1200x800x24", "-nolisten", "tcp")
            await ready(x, Path("/tmp/.X11-unix/X99"))
            pw = await stack.enter_async_context(async_playwright())
            browser = await pw.chromium.launch(headless=False, args=[
                "--window-position=0,0", "--window-size=1200,800", "--disable-save-password-bubble"])
            stack.push_async_callback(browser.close)
            ctx = await browser.new_context(no_viewport=True, accept_downloads=False)
            page = await ctx.new_page()
            login_url = f"{base_url_for_project(url)}/login"
            await page.goto(login_url, wait_until="commit", timeout=25000)
            vnc = await spawn(stack, "x11vnc", "-display", ":99", "-rfbport", "0", "-no6",
                              "-unixsock", str(display), "-forever", "-nopw", "-noclipboard",
                              "-nosel", "-noxrecord", "-quiet")
            await ready(vnc, display)
            self.ctx, self.url, self.token = ctx, url, token
            self.timer = asyncio.get_running_loop().call_later(
                TTL, lambda: asyncio.create_task(self.expire(token)))
            self.stack = stack.pop_all()
        return {"token": token}

    async def command(self, data):
        async with self.lock:
            action = data["action"]
            if action == "open":
                return await self.start(project_url(data["url"]))
            if not self.token or not secrets.compare_digest(self.token, data["token"]):
                return {"error": "登录窗口已过期，请重新打开"}
            if action == "paste_login":
                text = data.get("text")
                if not isinstance(text, str) or not 0 < len(text) <= 512 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
                    return {"error": "只支持 1–512 个字符的单行文本"}
                if project_url(data.get("url", "")) != self.url:
                    return {"error": "登录项目已改变，请重新打开窗口"}
                base = base_url_for_project(self.url)
                parsed = urlsplit(base)
                if parsed.scheme != "https" or parsed.username is not None:
                    return {"error": "仅支持 HTTPS 登录页"}
                origins = ["https://" + parsed.netloc]
                if base == BASE:
                    for entry in os.getenv("LOGIN_SSO_ORIGINS", "").split(","):
                        origin = entry.strip().rstrip("/")
                        if origin.startswith("https://") and origin == "https://" + urlsplit(origin).netloc:
                            origins.append(origin)
                for page in self.ctx.pages:
                    if not any(page.url.startswith(origin + "/") for origin in origins):
                        continue
                    ok = await page.evaluate(r"""([allowed, text]) => {
                        const el = document.activeElement;
                        if (!allowed.includes(location.origin) || !document.hasFocus() ||
                            document.visibilityState !== 'visible' || !(el instanceof HTMLInputElement) ||
                            el.disabled || el.readOnly) return false;
                        const account = el.type === 'text' && (
                            /(?:^|\s)(username|email)(?:\s|$)/i.test(el.autocomplete) ||
                            [el.id, el.name].some(v => /^(user[-_]?name|email|login|identifier)$/i.test(v))
                        );
                        if (!account && el.type !== 'password' && el.type !== 'email') return false;
                        return document.execCommand('insertText', false, text);
                    }""", [origins, text])
                    if ok:
                        return {"ok": True}
                return {"error": "请点击用户名、邮箱或隐藏密码框后重试"}
            if action == "cancel":
                await self.close()
                return {}
            if action == "finish" and self.url == project_url(data["url"]):
                target = urlsplit(self.url)
                if not any(urlsplit(p.url).netloc == target.netloc and
                           "/project" in urlsplit(p.url).path for p in self.ctx.pages):
                    return {"error": "请先在窗口内完成登录，等待 Overleaf 项目页出现"}
                # Only the selected Overleaf origin, never an SSO provider's cookies.
                return {"cookies": await self.ctx.cookies(self.url)}
            return {"error": "项目地址不一致，请重新登录"}

    async def handle(self, reader, writer):
        try:
            data = json.loads(await asyncio.wait_for(reader.readline(), 5))
            reply = await self.command(data)
        except Exception as exc:
            print("Login window:", type(exc).__name__)
            reply = {"error": "登录窗口无法启动或已关闭，请检查网络后重试"}
        try:
            writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()


async def main():
    os.umask(0o077)
    Path("/tmp/.X11-unix").mkdir(exist_ok=True)
    CONTROL.unlink(missing_ok=True)
    login = Login()
    server = await asyncio.start_unix_server(login.handle, path=CONTROL)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
