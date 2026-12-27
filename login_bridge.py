"""Dashboard side of the local, per-login Unix socket bridge."""
import json
from pathlib import Path
import re
import select
import socket

ROOT = Path("/bridge")
STATIC = Path("/usr/share/novnc")


def command(action, data):
    request = dict(action=action, token=data.get("token", ""), url=data.get("url", ""))
    if action == "paste_login":
        request["text"] = data.get("text")
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(50)
        conn.connect(str(ROOT / "control"))
        conn.sendall(json.dumps(request).encode() + b"\n")
        with conn.makefile("rb") as f:
            return json.loads(f.readline(262144))


def login_action(projects, data):
    action = data["action"]
    try:
        reply = command(action, data)
        if "error" in reply:
            return 400, {"message": reply["error"]}
        if action != "finish":
            return 200, reply
        code, message, key = projects.update(dict(
            action="start", project=data.get("project", "main"), url=data["url"],
            name=data.get("name", ""), cookies=json.dumps(reply["cookies"])))
        if code == 200:
            try:
                command("cancel", data)
            except OSError:
                pass
        return code, {"message": message, "project": key}
    except (OSError, ValueError, KeyError):
        return 503, {"message": "登录服务暂不可用，请检查 Docker Compose 的 login 服务"}


def serve_script(handler, path):
    target = (STATIC / path.removeprefix("/novnc/")).resolve()
    if target.is_relative_to(STATIC) and target.suffix == ".js" and target.is_file():
        return handler._send_bytes(target.read_bytes(), "text/javascript")
    handler.send_error(404)


def display(handler, path):
    # Pass only an authenticated, same-origin WebSocket upgrade to libvncserver.
    headers = handler.headers
    token = path.removeprefix("/display/")
    key = headers.get("Sec-WebSocket-Key", "")
    if (not re.fullmatch("[a-f0-9]{48}", token)
            or headers.get("Origin") != ("https://" if handler._is_https() else "http://") + headers["Host"]
            or headers.get("Upgrade", "").lower() != "websocket"
            or not re.fullmatch("[A-Za-z0-9+/]{22}==", key)):
        return handler.send_error(403)
    handler.close_connection = True
    with socket.socket(socket.AF_UNIX) as desktop:
        try:
            desktop.connect(str(ROOT / token))
        except OSError:
            return handler.send_error(404)
        desktop.sendall(("GET /websockify HTTP/1.1\r\nHost: localhost\r\nOrigin: http://localhost\r\n"
                         "Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
                         f"Sec-WebSocket-Key: {key}\r\n\r\n").encode())
        peers = {desktop: handler.connection, handler.connection: desktop}
        try:
            while True:
                readable, _, _ = select.select(list(peers), [], [], 610)
                if not readable:
                    return
                for src in readable:
                    buf = src.recv(65536)
                    if not buf:
                        return
                    peers[src].sendall(buf)
        except OSError:
            return
