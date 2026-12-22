"""Optional local interactive sign-in for a managed loopback dashboard."""
import argparse
import json
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler

from playwright.sync_api import sync_playwright
from collector import project_url


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--project", default="main", help="main, new, or an existing project ID")
    args = parser.parse_args()
    origin = f"http://127.0.0.1:{args.port}"
    endpoint = origin + "/api/setup"
    client = build_opener(ProxyHandler({}), NoRedirect())
    with client.open(endpoint, timeout=5) as response:
        projects = json.load(response)["projects"]
        selected = next((p for p in projects if p["id"] == args.project), None)
        if not selected and args.project != "new":
            raise SystemExit("未知项目")
        url = project_url((selected and selected["url"]) or input("Overleaf 项目地址："))
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded")
        print(f"请在新窗口完成登录并打开项目 {url}")
        if input(f"将本次 Overleaf 登录保存到本机 {origin} 并启动监控？[y/N] ").lower() != "y":
            return
        payload = dict(action="start", project=args.project, url=url, cookies=json.dumps(context.cookies(url)))
        request = Request(endpoint, data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json", "Origin": origin})
        try:
            with client.open(request, timeout=60) as result:
                print(json.load(result)["message"])
        except HTTPError as exc:
            raise SystemExit(f"验证失败（{exc.code}），请检查登录或项目权限") from None


if __name__ == "__main__":
    main()
