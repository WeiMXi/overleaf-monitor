#!/usr/bin/env python3
"""End-to-end smoke tests for Telegram/SMTP scheduled reporting and dashboard API."""

from __future__ import annotations

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import json
from pathlib import Path
import smtplib
import sys
import tempfile
import threading
from unittest.mock import patch
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dashboard import make_handler
from git_contributions import save_contributions
from notifier import (
    ReportScheduler,
    build_report,
    compute_next_run,
    normalize_config,
    redact_config,
    send_smtp,
    send_telegram,
)
from overleaf_presence_monitor import SQLiteStore


def seed_db(db_path: Path) -> None:
    store = SQLiteStore(db_path)
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    store.record(
        {
            "timestamp": now,
            "project_url": "https://www.overleaf.com/project/0123456789abcdef01234567",
            "source": "websocket",
            "kind": "presence",
            "event": "clienttracking.clientupdated",
            "member_id": "m1",
            "member_name": "Alice <PhD>",
            "member_email": "alice@univ.edu",
            "client_id": "c1",
            "online": True,
        }
    )
    store.record(
        {
            "timestamp": now,
            "project_url": "https://www.overleaf.com/project/0123456789abcdef01234567",
            "source": "websocket",
            "kind": "cursor",
            "event": "clienttracking.clientupdated",
            "member_id": "m1",
            "member_name": "Alice <PhD>",
            "client_id": "c1",
            "file": "sections/results.tex",
            "cursor": {"line": 42, "column": 8},
        }
    )
    store.close()
    save_contributions(
        db_path,
        "overleaf_history",
        "0123456789abcdef01234567",
        "https://www.overleaf.com/project/0123456789abcdef01234567",
        [
            {
                "commit_id": "ol:demo:1-2",
                "source": "overleaf_history",
                "project_id": "0123456789abcdef01234567",
                "timestamp": now,
                "author_key": "alice@univ.edu",
                "author_name": "Alice <PhD>",
                "author_email": "alice@univ.edu",
                "message": "Draft results",
                "files_changed": 1,
                "lines_added": 50,
                "lines_deleted": 10,
                "chars_added": 1200,
                "chars_deleted": 200,
                "files_json": json.dumps([{"file": "sections/results.tex", "added": 50, "deleted": 10}]),
            }
        ],
        [],
        "seed",
    )


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        db_path = tmp_dir / "overleaf_presence.db"
        seed_db(db_path)

        # 1. Report generation & HTML escaping
        report = build_report([("Demo Paper", db_path)], range_key="24h", tz_name="Asia/Shanghai")
        assert report["total_online"] == 1
        assert report["total_events"] == 2
        assert "Alice &lt;PhD&gt;" in report["telegram_html"]
        assert "sections/results.tex" in report["telegram_html"]
        assert "50" in report["html_body"]

        # 2. Schedule calculation
        ref = datetime(2026, 12, 24, 13, 0, tzinfo=timezone.utc)  # 21:00 Asia/Shanghai
        nxt_daily = compute_next_run({"mode": "daily", "time": "22:00", "timezone": "Asia/Shanghai"}, now_utc=ref)
        assert nxt_daily == datetime(2026, 12, 24, 14, 0, tzinfo=timezone.utc), nxt_daily
        nxt_int = compute_next_run({"mode": "interval", "interval_hours": 6, "timezone": "UTC"}, now_utc=ref)
        assert nxt_int == datetime(2026, 12, 24, 19, 0, tzinfo=timezone.utc), nxt_int

        # 3. Mock Telegram Bot API delivery
        tg_received: list[dict] = []

        class MockTG(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length))
                tg_received.append({"path": self.path, "body": body})
                resp = json.dumps({"ok": True, "result": {"message_id": 1}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        tg_srv = HTTPServer(("127.0.0.1", 0), MockTG)
        tg_port = tg_srv.server_address[1]
        threading.Thread(target=tg_srv.serve_forever, daemon=True).start()
        try:
            ok, msg = send_telegram(
                {
                    "bot_token": "123:SECRET_TOKEN",
                    "chat_id": "-100999",
                    "api_base": f"http://127.0.0.1:{tg_port}",
                },
                report["telegram_html"],
            )
            assert ok, msg
            assert len(tg_received) == 1
            assert tg_received[0]["path"] == "/bot123:SECRET_TOKEN/sendMessage"
            assert tg_received[0]["body"]["chat_id"] == "-100999"
            assert tg_received[0]["body"]["parse_mode"] == "HTML"
        finally:
            tg_srv.shutdown()
            tg_srv.server_close()

        # 4. Mocked SMTP delivery (SSL + STARTTLS)
        sent_emails: list[dict] = []

        class FakeSMTP:
            def __init__(self, host, port, timeout=15, context=None):
                self.host = host
                self.port = port
                self.tls = False
                self.logged_in = None

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def ehlo(self):
                pass

            def starttls(self, context=None):
                self.tls = True

            def login(self, user, pwd):
                self.logged_in = (user, pwd)

            def send_message(self, msg, from_addr=None, to_addrs=None):
                sent_emails.append({"from": from_addr, "to": to_addrs, "subject": msg["Subject"], "tls": self.tls})

        with patch.object(smtplib, "SMTP", FakeSMTP):
            ok, msg = send_smtp(
                {
                    "host": "smtp.example.com",
                    "port": 587,
                    "security": "starttls",
                    "username": "bot@example.com",
                    "password": "app-password",
                    "from_addr": "bot@example.com",
                    "to_addrs": "a@example.com, b@example.com",
                },
                report["subject"],
                report["text_body"],
                report["html_body"],
            )
            assert ok, msg
            assert len(sent_emails) == 1 and sent_emails[0]["tls"] is True
            assert sent_emails[0]["to"] == ["a@example.com", "b@example.com"]

        # 5. Secret redaction & preservation + Dashboard /api/notifications HTTP endpoints
        cfg_path = tmp_dir / ".session" / "notifications.json"
        scheduler = ReportScheduler(cfg_path, lambda: [("Demo Paper", db_path)])
        dash_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(db_path, ROOT / "dashboard.html", None, scheduler))
        dash_port = dash_srv.server_address[1]
        threading.Thread(target=dash_srv.serve_forever, daemon=True).start()
        try:
            # GET /notifications HTML page
            with urllib.request.urlopen(f"http://127.0.0.1:{dash_port}/notifications", timeout=5) as r:
                assert r.status == 200
                assert "定时汇报设置" in r.read().decode("utf-8")

            # POST /api/notifications save
            save_payload = {
                "action": "save",
                "config": {
                    "enabled": True,
                    "schedule": {"mode": "daily", "time": "23:15", "range": "24h", "timezone": "Asia/Shanghai"},
                    "telegram": {"enabled": True, "bot_token": "999:TOPSECRET", "chat_id": "42"},
                    "smtp": {"enabled": False, "host": "smtp.qq.com", "port": 465, "security": "ssl", "password": "pw1"},
                },
            }
            req = urllib.request.Request(
                f"http://127.0.0.1:{dash_port}/api/notifications",
                data=json.dumps(save_payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Origin": f"http://127.0.0.1:{dash_port}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                res = json.loads(r.read().decode("utf-8"))
                st = res["state"]
                assert "bot_token" not in st["config"]["telegram"]
                assert st["config"]["telegram"]["has_bot_token"] is True
                assert "password" not in st["config"]["smtp"]
                assert st["config"]["smtp"]["has_password"] is True
                assert st["status"]["next_run_at"] is not None

            # Re-save with empty secrets -> must preserve stored secrets
            save_payload2 = {
                "action": "save",
                "config": {
                    "enabled": True,
                    "telegram": {"enabled": True, "bot_token": "", "chat_id": "43"},
                    "smtp": {"enabled": False, "password": ""},
                },
            }
            req2 = urllib.request.Request(
                f"http://127.0.0.1:{dash_port}/api/notifications",
                data=json.dumps(save_payload2).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Origin": f"http://127.0.0.1:{dash_port}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req2, timeout=5) as r:
                res2 = json.loads(r.read().decode("utf-8"))
                assert res2["state"]["config"]["telegram"]["has_bot_token"] is True
                assert res2["state"]["config"]["telegram"]["chat_id"] == "43"
                assert scheduler.config["telegram"]["bot_token"] == "999:TOPSECRET"
                assert scheduler.config["smtp"]["password"] == "pw1"

            # Preview action
            req3 = urllib.request.Request(
                f"http://127.0.0.1:{dash_port}/api/notifications",
                data=json.dumps({"action": "preview", "config": {}}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Origin": f"http://127.0.0.1:{dash_port}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req3, timeout=5) as r:
                res3 = json.loads(r.read().decode("utf-8"))
                assert res3["preview"]["total_events"] == 2
                assert "Demo Paper" in res3["preview"]["text_body"]
        finally:
            scheduler.stop()
            dash_srv.shutdown()
            dash_srv.server_close()

    print("ALL NOTIFIER SMOKE TESTS PASSED!")


if __name__ == "__main__":
    main()
