#!/usr/bin/env python3
"""End-to-end smoke tests for optional Keycloak OIDC login & multi-user isolation."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from auth import KeycloakAuth, KeycloakConfig, UserWorkspaces
from dashboard import make_handler
from overleaf_presence_monitor import SQLiteStore


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main() -> None:
    # 1. Mock Keycloak OIDC IdP
    kc_users = {
        "code-alice": {"sub": "sub-alice-001", "preferred_username": "alice", "name": "Alice Admin", "email": "alice@univ.edu"},
        "code-bob": {"sub": "sub-bob-002", "preferred_username": "bob", "name": "Bob User", "email": "bob@univ.edu"},
    }
    issued_tokens: dict[str, dict] = {}

    class MockKeycloak(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            host = self.headers["Host"]
            if parsed.path == "/realms/demo/.well-known/openid-configuration":
                body = json.dumps(
                    {
                        "issuer": f"http://{host}/realms/demo",
                        "authorization_endpoint": f"http://{host}/realms/demo/protocol/openid-connect/auth",
                        "token_endpoint": f"http://{host}/realms/demo/protocol/openid-connect/token",
                        "userinfo_endpoint": f"http://{host}/realms/demo/protocol/openid-connect/userinfo",
                        "end_session_endpoint": f"http://{host}/realms/demo/protocol/openid-connect/logout",
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/realms/demo/protocol/openid-connect/userinfo":
                authz = self.headers.get("Authorization", "")
                tok = authz.removeprefix("Bearer ").strip()
                user = issued_tokens.get(tok)
                if not user:
                    self.send_error(401)
                    return
                body = json.dumps(user).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)

        def do_POST(self):
            if self.path == "/realms/demo/protocol/openid-connect/token":
                length = int(self.headers.get("Content-Length", "0"))
                form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
                code = form.get("code", [""])[0]
                assert form.get("code_verifier", [""])[0], "PKCE code_verifier missing"
                user = kc_users.get(code)
                if not user:
                    self.send_error(400)
                    return
                tok = "at-" + code
                issued_tokens[tok] = user
                body = json.dumps({"access_token": tok, "token_type": "Bearer"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)

    kc_srv = HTTPServer(("127.0.0.1", 0), MockKeycloak)
    kc_port = kc_srv.server_address[1]
    threading.Thread(target=kc_srv.serve_forever, daemon=True).start()

    opener = urllib.request.build_opener(NoRedirect())

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        cfg = KeycloakConfig(
            enabled=True,
            issuer=f"http://127.0.0.1:{kc_port}/realms/demo",
            client_id="overleaf-monitor",
            client_secret="secret123",
            public_base_url="",
            admin_role="overleaf-admin",
            admin_users=set(),
            allow_self_registration=True,
            default_max_projects=3,
            session_ttl_seconds=3600,
        )
        auth = KeycloakAuth(cfg, tmp_dir)
        workspaces = UserWorkspaces(tmp_dir, managed=False)
        dash_srv = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(tmp_dir / "overleaf_presence.db", ROOT / "dashboard.html", None, None, auth, workspaces),
        )
        port = dash_srv.server_address[1]
        threading.Thread(target=dash_srv.serve_forever, daemon=True).start()

        try:
            # 1. /healthz is public
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as r:
                assert r.status == 200

            # 2. Unauthenticated /api/dashboard returns 401
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/dashboard", timeout=5)
                raise AssertionError("Expected 401")
            except urllib.error.HTTPError as exc:
                assert exc.code == 401

            # 3. Helper to run full OIDC PKCE login flow for a mock user
            def login_as(code: str) -> str:
                try:
                    opener.open(f"http://127.0.0.1:{port}/auth/login?next=/", timeout=5)
                    raise AssertionError("Expected 302 redirect to Keycloak")
                except urllib.error.HTTPError as exc:
                    assert exc.code == 302
                    loc = exc.headers["Location"]
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)
                assert qs["code_challenge_method"] == ["S256"]
                state = qs["state"][0]
                try:
                    opener.open(f"http://127.0.0.1:{port}/auth/callback?code={code}&state={state}", timeout=5)
                    raise AssertionError("Expected 302 redirect after callback")
                except urllib.error.HTTPError as exc:
                    assert exc.code == 302
                    set_cookie = exc.headers["Set-Cookie"]
                    assert "HttpOnly" in set_cookie
                    return set_cookie.split(";", 1)[0]

            # First user (Alice) becomes admin automatically
            alice_cookie = login_as("code-alice")
            # Second user (Bob) becomes regular user
            bob_cookie = login_as("code-bob")

            # Verify /api/me for both
            def get_json(path: str, cookie: str):
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"Cookie": cookie})
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))

            _, me_alice = get_json("/api/me", alice_cookie)
            assert me_alice["auth_enabled"] is True and me_alice["user"]["role"] == "admin"
            _, me_bob = get_json("/api/me", bob_cookie)
            assert me_bob["user"]["role"] == "user"

            # Verify workspace isolation (different DB paths)
            _, dash_alice = get_json("/api/dashboard", alice_cookie)
            _, dash_bob = get_json("/api/dashboard", bob_cookie)
            assert dash_alice["meta"]["db_path"] != dash_bob["meta"]["db_path"]

            # Seed an event in Alice's DB and verify inter-user project sharing
            alice_db = workspaces.user_db_path(me_alice["user"]["workspace_id"])
            store = SQLiteStore(alice_db)
            store.record({
                "timestamp": "2026-12-30T02:00:00Z",
                "project_url": "https://www.overleaf.com/project/0123456789abcdef01234567",
                "source": "websocket", "kind": "presence", "event": "clienttracking.clientupdated",
                "member_id": "m-alice", "member_name": "Alice", "client_id": "c-a", "online": True,
            })
            store.close()
            shared_key = f"shared:{me_alice['user']['workspace_id']}:main"

            # Before sharing: Bob gets 403 on Alice's shared key
            try:
                get_json(f"/api/dashboard?project={shared_key}", bob_cookie)
                raise AssertionError("Expected 403 before sharing")
            except urllib.error.HTTPError as exc:
                assert exc.code == 403

            # Alice shares project 'main' with Bob (by username)
            share_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/shares",
                data=json.dumps({"action": "add", "project": "main", "target": "bob"}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Cookie": alice_cookie,
                    "Origin": f"http://127.0.0.1:{port}",
                },
                method="POST",
            )
            with urllib.request.urlopen(share_req, timeout=5) as r:
                sres = json.loads(r.read().decode("utf-8"))
                assert len(sres["viewers"]) == 1 and sres["viewers"][0]["username"] == "bob"

            # Now Bob can view Alice's shared project read-only
            _, shared_dash = get_json(f"/api/dashboard?project={shared_key}&range=all", bob_cookie)
            assert shared_dash["share_info"]["is_shared"] is True
            assert shared_dash["kpis"]["online_members"] == 1
            assert any(m["display_name"] == "Alice" for m in shared_dash["members"])

            # Bob cannot re-share Alice's shared project (403)
            try:
                reshare_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/shares",
                    data=json.dumps({"action": "add", "project": shared_key, "target": "alice"}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Cookie": bob_cookie,
                        "Origin": f"http://127.0.0.1:{port}",
                    },
                    method="POST",
                )
                urllib.request.urlopen(reshare_req, timeout=5)
                raise AssertionError("Expected 403 on re-sharing")
            except urllib.error.HTTPError as exc:
                assert exc.code == 403

            # Alice revokes Bob's access -> Bob immediately gets 403 again
            unshare_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/shares",
                data=json.dumps({"action": "remove", "project": "main", "viewer_sub": "sub-bob-002"}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Cookie": alice_cookie,
                    "Origin": f"http://127.0.0.1:{port}",
                },
                method="POST",
            )
            with urllib.request.urlopen(unshare_req, timeout=5) as r:
                ures = json.loads(r.read().decode("utf-8"))
                assert ures["viewers"] == []
            try:
                get_json(f"/api/dashboard?project={shared_key}", bob_cookie)
                raise AssertionError("Expected 403 after unshare")
            except urllib.error.HTTPError as exc:
                assert exc.code == 403

            # Regular user (Bob) gets 403 on /api/admin/users
            try:
                get_json("/api/admin/users", bob_cookie)
                raise AssertionError("Expected 403 for Bob on admin endpoint")
            except urllib.error.HTTPError as exc:
                assert exc.code == 403

            # Admin (Alice) lists users and disables Bob
            _, admin_data = get_json("/api/admin/users", alice_cookie)
            assert len(admin_data["users"]) == 2
            assert admin_data["settings"]["sync_interval_minutes"] == 30

            # Admin updates global history sync interval to 12 minutes
            set_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/admin/users",
                data=json.dumps({"action": "update_settings", "sync_interval_minutes": 12}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Cookie": alice_cookie,
                    "Origin": f"http://127.0.0.1:{port}",
                },
                method="POST",
            )
            with urllib.request.urlopen(set_req, timeout=5) as r:
                s_body = json.loads(r.read().decode("utf-8"))
                assert s_body["settings"]["sync_interval_minutes"] == 12
            assert auth.users.get_sync_interval_minutes() == 12

            # Invalid sync interval rejected (400)
            try:
                bad_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/admin/users",
                    data=json.dumps({"action": "update_settings", "sync_interval_minutes": 0}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Cookie": alice_cookie,
                        "Origin": f"http://127.0.0.1:{port}",
                    },
                    method="POST",
                )
                urllib.request.urlopen(bad_req, timeout=5)
                raise AssertionError("Expected 400 for invalid sync interval")
            except urllib.error.HTTPError as exc:
                assert exc.code == 400
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/admin/users",
                data=json.dumps({"action": "update", "sub": "sub-bob-002", "enabled": False}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Cookie": alice_cookie,
                    "Origin": f"http://127.0.0.1:{port}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                assert r.status == 200

            # Disabled Bob immediately loses access (401)
            try:
                get_json("/api/dashboard", bob_cookie)
                raise AssertionError("Expected 401 for disabled Bob")
            except urllib.error.HTTPError as exc:
                assert exc.code == 401
        finally:
            workspaces.stop_all()
            dash_srv.shutdown()
            dash_srv.server_close()
            kc_srv.shutdown()
            kc_srv.server_close()

    print("ALL KEYCLOAK AUTH & MULTI-USER SMOKE TESTS PASSED!")


if __name__ == "__main__":
    main()
