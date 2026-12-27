"""Run with PYTHONPATH=. python tests/login_paste.py in the browser image."""
import asyncio
import os
from unittest.mock import patch

from playwright.async_api import async_playwright
from browser_login import Login


async def main():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        login = Login()
        login.ctx = await browser.new_context()
        login.url = "https://example.org/sub/project/" + "a" * 24
        login.token = "synthetic"
        page = await login.ctx.new_page()
        await page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<input>"))

        async def paste(text):
            return await login.command(dict(action="paste_login", url=login.url, token=login.token, text=text))

        for origin in ("https://example.org", "https://sso.example.org", "https://other.example.org"):
            await page.goto(origin + "/login")
            for attrs in ('name="username"', 'autocomplete="username"', 'type="email"', 'type="password"', 'name="search"'):
                await page.set_content(f"<input {attrs}>")
                field = page.locator("input")
                await field.focus()
                assert "error" in await paste("line\nbreak")
                assert "error" in await paste("x" * 513)
                expected = "other." not in origin and "search" not in attrs
                text = "test+123@example.org"
                result = await paste(text)
                assert bool(result.get("ok")) == expected, (origin, attrs, result)
                assert await field.input_value() == (text if expected else "")
        await browser.close()
        print("Login paste checks passed")


if __name__ == "__main__":
    with patch("browser_login.BASE", "https://example.org/sub"), patch.dict(
        os.environ, LOGIN_SSO_ORIGINS="https://sso.example.org"
    ):
        asyncio.run(main())
