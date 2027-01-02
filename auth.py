#!/usr/bin/env python3
"""Optional Keycloak OIDC (Authorization Code + PKCE) & multi-user workspace manager.

Zero third-party dependencies (uses Python stdlib urllib, hmac, hashlib, sqlite3).
Disabled by default; enabled when KEYCLOAK_ENABLED=1 (or KEYCLOAK_ISSUER + KEYCLOAK_CLIENT_ID
are both set).

Environment variables:
  KEYCLOAK_ENABLED=1                 Enable Keycloak OIDC authentication
  KEYCLOAK_ISSUER=https://.../realms/<realm>
  KEYCLOAK_CLIENT_ID=overleaf-monitor
  KEYCLOAK_CLIENT_SECRET=            Optional (for confidential clients)
  PUBLIC_BASE_URL=http://127.0.0.1:8766   External base URL for OIDC redirect_uri
  KEYCLOAK_ADMIN_ROLE=overleaf-admin Realm/client role that grants admin privileges
  KEYCLOAK_ADMIN_USERS=alice,bob     Comma-separated usernames/emails granted admin
  ALLOW_SELF_REGISTRATION=1          Allow new Keycloak users automatically (default: 1)
  DEFAULT_MAX_PROJECTS=5             Default concurrent project quota per user
  SESSION_SECRET=                    Optional HMAC secret (auto-generated if omitted)
  SESSION_TTL_HOURS=24               Session cookie lifetime in hours
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request


SESSION_COOKIE = "ol_session"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


def _decode_jwt_payload_unverified(jwt_token: str) -> dict[str, Any]:
    """Extract claims from an OIDC ID/access token (identity is verified via userinfo)."""
    parts = jwt_token.split(".")
    if len(parts) < 2:
        return {}
    try:
        return json.loads(_b64url_decode(parts[1]).decode("utf-8"))
    except Exception:
        return {}


def safe_user_dir_id(sub: str) -> str:
    return hashlib.sha256(sub.encode("utf-8")).hexdigest()[:24]


@dataclass
class KeycloakConfig:
    enabled: bool
    issuer: str
    client_id: str
    client_secret: str
    public_base_url: str
    admin_role: str
    admin_users: set[str]
    allow_self_registration: bool
    default_max_projects: int
    session_ttl_seconds: int
    scopes: str = "openid profile email"
    required_client_role: str = ""

    @classmethod
    def from_env(cls) -> "KeycloakConfig":
        issuer = os.environ.get("KEYCLOAK_ISSUER", "").strip().rstrip("/")
        client_id = os.environ.get("KEYCLOAK_CLIENT_ID", "").strip()
        raw_enabled = os.environ.get("KEYCLOAK_ENABLED", "").strip().lower()
        if raw_enabled in ("1", "true", "yes", "on"):
            enabled = True
        elif raw_enabled in ("0", "false", "no", "off"):
            enabled = False
        else:
            enabled = bool(issuer and client_id)

        if enabled and (not issuer or not client_id):
            raise ValueError("KEYCLOAK_ENABLED=1 requires KEYCLOAK_ISSUER and KEYCLOAK_CLIENT_ID")

        admin_users = {
            x.strip().lower()
            for x in os.environ.get("KEYCLOAK_ADMIN_USERS", "").split(",")
            if x.strip()
        }
        allow_reg = os.environ.get("ALLOW_SELF_REGISTRATION", "1").strip().lower() not in ("0", "false", "no", "off")
        try:
            max_proj = max(1, int(os.environ.get("DEFAULT_MAX_PROJECTS", "5")))
        except ValueError:
            max_proj = 5
        try:
            ttl_hours = max(1, int(os.environ.get("SESSION_TTL_HOURS", "24")))
        except ValueError:
            ttl_hours = 24

        return cls(
            enabled=enabled,
            issuer=issuer,
            client_id=client_id,
            client_secret=os.environ.get("KEYCLOAK_CLIENT_SECRET", "").strip(),
            public_base_url=os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/"),
            required_client_role=os.getenv("KEYCLOAK_REQUIRED_CLIENT_ROLE", "").strip(),
            admin_role=os.environ.get("KEYCLOAK_ADMIN_ROLE", "overleaf-admin").strip(),
            admin_users=admin_users,
            allow_self_registration=allow_reg,
            default_max_projects=max_proj,
            session_ttl_seconds=ttl_hours * 3600,
        )


class UserStore:
    """SQLite-backed multi-user directory & role store."""

    def __init__(self, db_path: Path, default_max_projects: int = 5) -> None:
        self.db_path = db_path
        self.default_max_projects = default_max_projects
        self.lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    sub TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    email TEXT,
                    role TEXT NOT NULL DEFAULT 'user',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    max_projects INTEGER NOT NULL DEFAULT 5,
                    created_at TEXT NOT NULL,
                    last_login_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_users_username ON users(username);
                CREATE TABLE IF NOT EXISTS project_shares (
                    owner_sub TEXT NOT NULL,
                    project_key TEXT NOT NULL,
                    viewer_sub TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (owner_sub, project_key, viewer_sub)
                );
                CREATE INDEX IF NOT EXISTS idx_shares_viewer ON project_shares(viewer_sub);
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    def get(self, sub: str) -> dict[str, Any] | None:
        with self.lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE sub = ?", (sub,)).fetchone()
            return self._normalize_row(row) if row else None

    def list_all(self) -> list[dict[str, Any]]:
        with self.lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM users ORDER BY CASE role WHEN 'admin' THEN 0 ELSE 1 END, last_login_at DESC"
            ).fetchall()
            return [self._normalize_row(r) for r in rows]

    def upsert_on_login(
        self,
        sub: str,
        username: str,
        display_name: str,
        email: str | None,
        grant_admin: bool,
        allow_self_registration: bool,
        client_roles_only: bool = False,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Create or update a user on OIDC login. Returns (user, error_reason)."""
        now = utc_now()
        with self.lock, self._connect() as conn:
            existing = conn.execute("SELECT * FROM users WHERE sub = ?", (sub,)).fetchone()
            if existing is None:
                total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                is_first = total_users == 0 and not client_roles_only
                if not is_first and not grant_admin and not allow_self_registration:
                    return None, "当前系统已关闭自动注册，请联系管理员开通账号"
                role = "admin" if (is_first or grant_admin) else "user"
                conn.execute(
                    """
                    INSERT INTO users (sub, username, display_name, email, role, enabled, max_projects, created_at, last_login_at)
                    VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (sub, username, display_name, email, role, self.default_max_projects, now, now),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM users WHERE sub = ?", (sub,)).fetchone()
                return self._normalize_row(row), None

            if not existing["enabled"]:
                return None, "该账号已被管理员禁用"
            new_role = "admin" if grant_admin else existing["role"]
            if client_roles_only and not grant_admin:
                new_role = "user"
            conn.execute(
                """
                UPDATE users
                SET username = ?, display_name = ?, email = COALESCE(?, email),
                    role = ?, last_login_at = ?
                WHERE sub = ?
                """,
                (username, display_name, email, new_role, now, sub),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM users WHERE sub = ?", (sub,)).fetchone()
            return self._normalize_row(row), None

    def update_user(
        self,
        sub: str,
        actor_sub: str,
        role: str | None = None,
        enabled: bool | None = None,
        max_projects: int | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        with self.lock, self._connect() as conn:
            existing = conn.execute("SELECT * FROM users WHERE sub = ?", (sub,)).fetchone()
            if not existing:
                return None, "用户不存在"
            if sub == actor_sub:
                if enabled is False:
                    return None, "不能禁用当前登录的管理员账号"
                if role is not None and role != "admin":
                    return None, "不能取消当前登录账号的管理员权限"

            new_role = existing["role"]
            if role is not None:
                if role not in ("admin", "user"):
                    return None, "角色必须为 admin 或 user"
                new_role = role

            new_enabled = existing["enabled"]
            if enabled is not None:
                new_enabled = 1 if enabled else 0

            new_quota = existing["max_projects"]
            if max_projects is not None:
                if not 1 <= int(max_projects) <= 50:
                    return None, "项目配额需在 1–50 之间"
                new_quota = int(max_projects)

            conn.execute(
                "UPDATE users SET role = ?, enabled = ?, max_projects = ? WHERE sub = ?",
                (new_role, new_enabled, new_quota, sub),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM users WHERE sub = ?", (sub,)).fetchone()
            return self._normalize_row(row), None

    def delete_user(self, sub: str, actor_sub: str) -> tuple[bool, str]:
        if sub == actor_sub:
            return False, "不能删除当前登录的管理员账号"
        with self.lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM users WHERE sub = ?", (sub,))
            conn.execute("DELETE FROM project_shares WHERE owner_sub = ? OR viewer_sub = ?", (sub, sub))
            conn.commit()
            if cur.rowcount == 0:
                return False, "用户不存在"
        return True, "用户已删除（其历史数据目录保留在磁盘）"

    def find_user(self, identifier: str) -> dict[str, Any] | None:
        ident = identifier.strip()
        if not ident:
            return None
        with self.lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM users
                WHERE sub = ? OR LOWER(username) = LOWER(?) OR LOWER(COALESCE(email, '')) = LOWER(?)
                LIMIT 1
                """,
                (ident, ident, ident),
            ).fetchone()
            return self._normalize_row(row) if row else None

    def share_project(
        self, owner_sub: str, project_key: str, target_identifier: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        viewer = self.find_user(target_identifier)
        if not viewer:
            return None, "未找到该用户（请确认对方已至少登录过一次本系统）"
        if not viewer.get("enabled"):
            return None, "目标用户账号已被禁用"
        if viewer["sub"] == owner_sub:
            return None, "不能将项目共享给自己"
        now = utc_now()
        with self.lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO project_shares (owner_sub, project_key, viewer_sub, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (owner_sub, project_key, viewer["sub"], now),
            )
            conn.commit()
        return viewer, None

    def unshare_project(self, owner_sub: str, project_key: str, viewer_sub: str) -> tuple[bool, str]:
        with self.lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM project_shares WHERE owner_sub = ? AND project_key = ? AND viewer_sub = ?",
                (owner_sub, project_key, viewer_sub),
            )
            conn.commit()
            if cur.rowcount == 0:
                return False, "未找到该共享记录"
        return True, "已取消共享"

    def list_project_viewers(self, owner_sub: str, project_key: str) -> list[dict[str, Any]]:
        with self.lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT u.sub, u.username, u.display_name, u.email, u.enabled, s.created_at AS shared_at
                FROM project_shares s
                JOIN users u ON u.sub = s.viewer_sub
                WHERE s.owner_sub = ? AND s.project_key = ?
                ORDER BY s.created_at DESC
                """,
                (owner_sub, project_key),
            ).fetchall()
            return [
                {
                    "sub": r["sub"],
                    "username": r["username"],
                    "display_name": r["display_name"],
                    "email": r["email"],
                    "enabled": bool(r["enabled"]),
                    "shared_at": r["shared_at"],
                }
                for r in rows
            ]

    def list_shared_with_user(self, viewer_sub: str) -> list[dict[str, Any]]:
        with self.lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT s.owner_sub, s.project_key, s.created_at AS shared_at,
                       u.username AS owner_username, u.display_name AS owner_display_name
                FROM project_shares s
                JOIN users u ON u.sub = s.owner_sub
                WHERE s.viewer_sub = ? AND u.enabled = 1
                ORDER BY s.created_at DESC
                """,
                (viewer_sub,),
            ).fetchall()
            return [
                {
                    "owner_sub": r["owner_sub"],
                    "owner_workspace_id": safe_user_dir_id(r["owner_sub"]),
                    "owner_username": r["owner_username"],
                    "owner_display_name": r["owner_display_name"],
                    "project_key": r["project_key"],
                    "shared_at": r["shared_at"],
                }
                for r in rows
            ]

    def resolve_shared_access(
        self, viewer_sub: str, owner_workspace_id: str, project_key: str
    ) -> dict[str, Any] | None:
        for item in self.list_shared_with_user(viewer_sub):
            if item["owner_workspace_id"] == owner_workspace_id and item["project_key"] == project_key:
                return item
        return None

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self.lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        now = utc_now()
        with self.lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, str(value), now),
            )
            conn.commit()

    def get_sync_interval_minutes(self, default: int = 30) -> int:
        raw = self.get_setting("sync_interval_minutes")
        if raw is None:
            raw = os.environ.get("HISTORY_SYNC_INTERVAL_MINUTES", str(default))
        try:
            val = int(raw)
        except (TypeError, ValueError):
            val = default
        return max(1, min(1440, val))

    def set_sync_interval_minutes(self, minutes: Any) -> tuple[int | None, str | None]:
        try:
            val = int(minutes)
        except (TypeError, ValueError):
            return None, "同步间隔必须为整数（分钟）"
        if not 1 <= val <= 1440:
            return None, "同步间隔需在 1 到 1440 分钟（24 小时）之间"
        self.set_setting("sync_interval_minutes", str(val))
        return val, None

    @staticmethod
    def _normalize_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        d["workspace_id"] = safe_user_dir_id(d["sub"])
        return d


class KeycloakAuth:
    """Keycloak OIDC Authorization Code + PKCE authenticator with signed session cookies."""

    def __init__(self, cfg: KeycloakConfig, data_dir: Path) -> None:
        self.cfg = cfg
        self.data_dir = data_dir
        self.session_dir = data_dir / ".session"
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.secret = self._load_or_create_secret()
        self.users = UserStore(self.session_dir / "users.db", cfg.default_max_projects)
        self._lock = threading.Lock()
        self._pending_states: dict[str, dict[str, Any]] = {}
        self._discovery: dict[str, Any] | None = None

    def _load_or_create_secret(self) -> bytes:
        env_secret = os.environ.get("SESSION_SECRET", "").strip()
        if env_secret:
            return env_secret.encode("utf-8")
        secret_file = self.session_dir / "auth_secret"
        if secret_file.exists():
            return secret_file.read_bytes().strip()
        raw = secrets.token_hex(32).encode("ascii")
        fd = os.open(secret_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, raw)
        finally:
            os.close(fd)
        return raw

    def _endpoints(self) -> dict[str, str]:
        if self._discovery:
            return self._discovery
        disc_url = f"{self.cfg.issuer}/.well-known/openid-configuration"
        try:
            req = urllib.request.Request(disc_url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self._discovery = {
                    "authorization_endpoint": data["authorization_endpoint"],
                    "token_endpoint": data["token_endpoint"],
                    "userinfo_endpoint": data["userinfo_endpoint"],
                    "end_session_endpoint": data.get("end_session_endpoint", ""),
                }
                return self._discovery
        except Exception:
            base = f"{self.cfg.issuer}/protocol/openid-connect"
            return {
                "authorization_endpoint": f"{base}/auth",
                "token_endpoint": f"{base}/token",
                "userinfo_endpoint": f"{base}/userinfo",
                "end_session_endpoint": f"{base}/logout",
            }

    def base_url_for(self, host_header: str, forwarded_proto: str | None = None) -> str:
        if self.cfg.public_base_url:
            return self.cfg.public_base_url
        scheme = "https" if (forwarded_proto or "").lower() == "https" else "http"
        return f"{scheme}://{host_header}"

    def start_login(self, host_header: str, forwarded_proto: str | None = None, next_path: str = "/") -> str:
        if not next_path.startswith("/") or next_path.startswith("//"):
            next_path = "/"
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)
        challenge = _b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())
        redirect_uri = self.base_url_for(host_header, forwarded_proto) + "/auth/callback"

        now = time.monotonic()
        with self._lock:
            self._pending_states = {
                k: v for k, v in self._pending_states.items() if now - v["created"] < 600
            }
            self._pending_states[state] = {
                "verifier": verifier,
                "redirect_uri": redirect_uri,
                "next": next_path,
                "created": now,
            }

        ep = self._endpoints()["authorization_endpoint"]
        qs = urllib.parse.urlencode(
            {
                "client_id": self.cfg.client_id,
                "response_type": "code",
                "scope": self.cfg.scopes,
                "redirect_uri": redirect_uri,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        return f"{ep}?{qs}"

    def finish_login(self, code: str, state: str) -> tuple[dict[str, Any] | None, str | None, str]:
        """Exchange auth code for tokens, fetch userinfo, upsert user. Returns (user, error, next_path)."""
        with self._lock:
            pending = self._pending_states.pop(state, None)
        if not pending or time.monotonic() - pending["created"] > 600:
            return None, "登录会话已过期或 state 无效，请重试", "/"

        ep = self._endpoints()
        form: dict[str, str] = {
            "grant_type": "authorization_code",
            "client_id": self.cfg.client_id,
            "code": code,
            "redirect_uri": pending["redirect_uri"],
            "code_verifier": pending["verifier"],
        }
        if self.cfg.client_secret:
            form["client_secret"] = self.cfg.client_secret

        req = urllib.request.Request(
            ep["token_endpoint"],
            data=urllib.parse.urlencode(form).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                tokens = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            return None, f"Keycloak 换取令牌失败：{type(exc).__name__}", "/"

        access_token = tokens.get("access_token", "")
        id_token = tokens.get("id_token", "")
        if not access_token:
            return None, "Keycloak 未返回 access_token", "/"

        # Verify identity directly against Keycloak's userinfo endpoint
        u_req = urllib.request.Request(
            ep["userinfo_endpoint"],
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(u_req, timeout=15.0) as resp:
                userinfo = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            return None, f"Keycloak 获取用户信息失败：{type(exc).__name__}", "/"

        sub = str(userinfo.get("sub") or "").strip()
        if not sub:
            return None, "Keycloak 用户信息缺少 sub 字段", "/"

        username = str(userinfo.get("preferred_username") or userinfo.get("email") or sub[:12]).strip()
        display_name = str(userinfo.get("name") or username).strip()
        email = str(userinfo.get("email") or "").strip() or None

        if self.cfg.required_client_role:
            # Only inspect this client's roles in the server-to-server token response.
            claims = _decode_jwt_payload_unverified(access_token)
            resources = claims.get("resource_access")
            client = resources.get(self.cfg.client_id) if isinstance(resources, dict) else None
            assigned = client.get("roles") if isinstance(client, dict) else None
            if not isinstance(assigned, list):
                assigned = []
            grant_admin = bool(self.cfg.admin_role and self.cfg.admin_role in assigned)
            if not grant_admin and self.cfg.required_client_role not in assigned:
                return None, "未授予访问权限", "/"
        else:
            # Collect roles from access_token / id_token / userinfo
            roles: set[str] = set()
            for claims in (
                _decode_jwt_payload_unverified(access_token),
                _decode_jwt_payload_unverified(id_token),
                userinfo,
            ):
                realm_roles = (claims.get("realm_access") or {}).get("roles") or []
                if isinstance(realm_roles, list):
                    roles.update(str(r) for r in realm_roles)
                res_roles = ((claims.get("resource_access") or {}).get(self.cfg.client_id) or {}).get("roles") or []
                if isinstance(res_roles, list):
                    roles.update(str(r) for r in res_roles)
                top_roles = claims.get("roles") or []
                if isinstance(top_roles, list):
                    roles.update(str(r) for r in top_roles)

            grant_admin = (
                (bool(self.cfg.admin_role) and self.cfg.admin_role in roles)
                or username.lower() in self.cfg.admin_users
                or (email is not None and email.lower() in self.cfg.admin_users)
            )
        user, err = self.users.upsert_on_login(
            sub=sub,
            username=username,
            display_name=display_name,
            email=email,
            grant_admin=grant_admin,
            client_roles_only=bool(self.cfg.required_client_role),
            allow_self_registration=self.cfg.allow_self_registration,
        )
        return user, err, pending["next"]

    def logout_url(self, host_header: str, forwarded_proto: str | None = None) -> str:
        end_ep = self._endpoints().get("end_session_endpoint")
        post_logout = self.base_url_for(host_header, forwarded_proto) + "/auth/login"
        if not end_ep:
            return "/auth/login"
        qs = urllib.parse.urlencode(
            {
                "client_id": self.cfg.client_id,
                "post_logout_redirect_uri": post_logout,
            }
        )
        return f"{end_ep}?{qs}"

    def sign_session(self, sub: str) -> str:
        payload = {"sub": sub, "exp": int(time.time()) + self.cfg.session_ttl_seconds}
        body = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        sig = _b64url_encode(hmac.new(self.secret, body.encode("ascii"), hashlib.sha256).digest())
        return f"{body}.{sig}"

    def verify_cookie_header(self, cookie_header: str | None) -> dict[str, Any] | None:
        if not cookie_header:
            return None
        token = None
        for part in cookie_header.split(";"):
            part = part.strip()
            if part.startswith(SESSION_COOKIE + "="):
                token = part.split("=", 1)[1].strip()
                break
        if not token or "." not in token:
            return None
        body, sig = token.split(".", 1)
        expected = _b64url_encode(hmac.new(self.secret, body.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            return None
        try:
            payload = json.loads(_b64url_decode(body).decode("utf-8"))
        except Exception:
            return None
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        sub = str(payload.get("sub") or "")
        if not sub:
            return None
        user = self.users.get(sub)
        if not user or not user.get("enabled"):
            return None
        return user

    def cookie_header_value(self, token: str, secure: bool, max_age: int | None = None) -> str:
        age = self.cfg.session_ttl_seconds if max_age is None else max_age
        parts = [f"{SESSION_COOKIE}={token}", "Path=/", "HttpOnly", "SameSite=Lax", f"Max-Age={age}"]
        if secure:
            parts.append("Secure")
        return "; ".join(parts)


class UserWorkspaces:
    """Lazy-initialized isolated collector + notification scheduler per authenticated user."""

    def __init__(
        self,
        base_data_dir: Path,
        managed: bool,
        sync_interval_getter: Callable[[], int] | None = None,
    ) -> None:
        self.base_data_dir = base_data_dir
        self.managed = managed
        self.sync_interval_getter = sync_interval_getter
        self.users_root = base_data_dir / "users"
        self.users_root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._collectors: dict[str, Any] = {}
        self._schedulers: dict[str, Any] = {}

    def user_db_path(self, workspace_id: str) -> Path:
        udir = self.users_root / workspace_id
        udir.mkdir(parents=True, exist_ok=True)
        return udir / "overleaf_presence.db"

    def collector_for(self, workspace_id: str) -> Any:
        if not self.managed:
            return None
        with self.lock:
            col = self._collectors.get(workspace_id)
            if col is None:
                from collector import Projects
                col = Projects(self.user_db_path(workspace_id), sync_interval_getter=self.sync_interval_getter)
                self._collectors[workspace_id] = col
            return col

    def reschedule_all_syncs(self) -> None:
        with self.lock:
            for col in self._collectors.values():
                try:
                    col.reschedule_syncs()
                except Exception:
                    pass

    def scheduler_for(self, workspace_id: str) -> Any:
        with self.lock:
            sched = self._schedulers.get(workspace_id)
            if sched is None:
                from notifier import ReportScheduler
                db_path = self.user_db_path(workspace_id)

                def targets_provider() -> list[tuple[str, Path]]:
                    col = self.collector_for(workspace_id)
                    if col is not None:
                        items = col.items.copy()
                        return [
                            (c.name or c.detected_name or (k if k != "main" else db_path.stem), c.db)
                            for k, c in items.items()
                            if c.db.exists()
                        ]
                    return [(db_path.stem, db_path)]

                sched = ReportScheduler(db_path.parent / ".session" / "notifications.json", targets_provider)
                self._schedulers[workspace_id] = sched
            return sched

    def project_count(self, workspace_id: str) -> int:
        with self.lock:
            col = self._collectors.get(workspace_id)
            if col is not None:
                return sum(1 for c in col.items.values() if c.project)
        udir = self.users_root / workspace_id
        if not udir.exists():
            return 0
        count = 1 if (udir / ".session" / "config.json").exists() else 0
        proj_root = udir / "projects"
        if proj_root.exists():
            count += sum(1 for _ in proj_root.glob("*/project.json"))
        return count

    def stop_all(self) -> None:
        with self.lock:
            for sched in self._schedulers.values():
                try:
                    sched.stop()
                except Exception:
                    pass
