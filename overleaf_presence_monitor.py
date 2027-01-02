#!/usr/bin/env python3
"""Authorized, passive Overleaf presence/cursor monitor with reconnects.

The monitor observes a visible, locally authenticated Playwright page. It does
not export cookies or send collaboration-protocol commands. When the page or
network becomes unhealthy it waits through a grace period, reloads the page,
and recreates the browser context if reload fails.

Install:
  python3 -m pip install playwright
  python3 -m playwright install chromium

Run:
  python3 overleaf_presence_monitor.py \
      --project-url 'https://www.overleaf.com/project/<id>' \
      --output presence.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

try:
    from playwright.async_api import BrowserContext, Page, async_playwright
except ImportError as exc:
    raise SystemExit(
        "Playwright is required. Install with: python3 -m pip install playwright "
        "&& python3 -m playwright install chromium"
    ) from exc

SENSITIVE_KEYS = {"cookie", "authorization", "token", "access_token", "csrf"}
LOGIN_PATHS = ("/login", "/users/login", "/signin", "/sign-in")
KNOWN_COLLAB_EVENTS = (
    "clienttracking.clientupdated",
    "clienttracking.clientdisconnected",
    "clienttracking.getconnectedusers",
    "getconnectedusers",
    "otupdateapplied",
)
SOCKETIO_V09_RE = re.compile(
    r"^(?P<type>[0-8]):(?P<id>\d*\+?)?:(?P<endpoint>[^:]*)?(?::(?P<data>.*))?$",
    re.DOTALL,
)
SOCKETIO_V09_ACK_RE = re.compile(r"^(?P<ack>\d+)(?:\+(?P<json>.*))?$", re.DOTALL)
SOCKETIO_PACKET_RE = re.compile(
    r"^(?P<eio>\d)(?P<sio>\d)?(?:(?P<attachments>\d+)-)?(?:(?P<nsp>/[^,\[\{]+),)?(?P<ack>\d+)?(?P<data>[\[\{].*)$",
    re.DOTALL,
)
EIO_LENGTH_PREFIX_RE = re.compile(r"^\d+:")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def stable_id(value: str | None, salt: str) -> str | None:
    if not value:
        return None
    return hashlib.sha256(f"{salt}:{value}".encode()).hexdigest()[:16]


def scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(k): "[REDACTED]" if str(k).lower() in SENSITIVE_KEYS else scrub(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [scrub(v) for v in value[:100]]
    if isinstance(value, str):
        return value[:4000]
    return value


def walk_objects(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_objects(child)


def likely_user_id(obj: dict[str, Any]) -> str | None:
    for key in (
        "user_id",
        "userId",
        "member_id",
        "memberId",
        "_id",
        "user",
        "id",
        "client_id",
        "clientId",
        "email",
    ):
        value = obj.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value)
        if isinstance(value, dict):
            nested = likely_user_id(value)
            if nested:
                return nested
    return None


def likely_client_id(obj: dict[str, Any]) -> str | None:
    for key in ("client_id", "clientId", "socket_id", "socketId", "id"):
        value = obj.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            # Avoid treating a user_id as client_id when only "id" is present
            # alongside no client-specific fields and user_id is missing.
            if key == "id" and any(k in obj for k in ("client_id", "clientId")):
                continue
            return str(value)
    return None


def extract_display_name(obj: dict[str, Any]) -> str | None:
    first = obj.get("first_name") or obj.get("firstName")
    last = obj.get("last_name") or obj.get("lastName")
    if isinstance(first, str) and first.strip():
        parts = [first.strip()]
        if isinstance(last, str) and last.strip():
            parts.append(last.strip())
        return " ".join(parts)
    name = obj.get("name") or obj.get("displayName") or obj.get("display_name")
    if isinstance(name, str) and name.strip() and name.lower() not in KNOWN_COLLAB_EVENTS:
        return name.strip()
    return None


def extract_email(obj: dict[str, Any]) -> str | None:
    email = obj.get("email")
    if isinstance(email, str) and "@" in email:
        return email.strip()
    return None


class SQLiteStore:
    """Concurrent-read (WAL) SQLite store for Overleaf presence and cursor telemetry."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS members (
                member_id TEXT PRIMARY KEY,
                display_name TEXT,
                email TEXT,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                is_online INTEGER NOT NULL DEFAULT 0,
                active_clients INTEGER NOT NULL DEFAULT 0,
                last_file TEXT,
                last_line INTEGER,
                last_column INTEGER
            );

            CREATE TABLE IF NOT EXISTS clients (
                client_id TEXT PRIMARY KEY,
                member_id TEXT,
                project_url TEXT NOT NULL,
                online INTEGER NOT NULL DEFAULT 1,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                last_file TEXT,
                last_line INTEGER,
                last_column INTEGER
            );

            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                project_url TEXT NOT NULL,
                source TEXT NOT NULL,
                kind TEXT NOT NULL,
                event TEXT,
                member_id TEXT,
                member_name TEXT,
                client_id TEXT,
                online INTEGER,
                file TEXT,
                line INTEGER,
                col INTEGER,
                state TEXT,
                generation INTEGER,
                extra_json TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_events_ts ON events(timestamp);
            CREATE INDEX IF NOT EXISTS idx_events_member_ts ON events(member_id, timestamp);
            CREATE INDEX IF NOT EXISTS idx_events_kind_ts ON events(kind, timestamp);
            CREATE INDEX IF NOT EXISTS idx_clients_member ON clients(member_id);
            """
        )
        self.conn.commit()

    def record(self, rec: dict[str, Any]) -> None:
        ts = str(rec.get("timestamp") or utc_now())
        project_url = str(rec.get("project_url") or "")
        source = str(rec.get("source") or "")
        kind = str(rec.get("kind") or "")
        event = rec.get("event")
        member_id = rec.get("member_id")
        member_name = rec.get("member_name")
        member_email = rec.get("member_email")
        client_id = rec.get("client_id")
        online_raw = rec.get("online")
        online_int = None if online_raw is None else (1 if online_raw else 0)
        file_name = rec.get("file")
        cursor = rec.get("cursor") if isinstance(rec.get("cursor"), dict) else {}
        line = cursor.get("line")
        col = cursor.get("column")
        state = rec.get("state")
        generation = rec.get("generation")

        known_keys = {
            "timestamp", "project_url", "source", "kind", "event",
            "member_id", "member_name", "member_email", "client_id",
            "online", "file", "cursor", "state", "generation",
        }
        extra = {k: v for k, v in rec.items() if k not in known_keys}
        extra_json = json.dumps(extra, ensure_ascii=False, sort_keys=True) if extra else None

        if client_id and not member_id and kind in ("presence", "cursor"):
            existing = self.conn.execute(
                "SELECT member_id FROM clients WHERE client_id = ? AND member_id IS NOT NULL",
                (client_id,),
            ).fetchone()
            if existing and existing[0]:
                member_id = existing[0]

        self.conn.execute(
            """
            INSERT INTO events (
                timestamp, project_url, source, kind, event,
                member_id, member_name, client_id, online,
                file, line, col, state, generation, extra_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts, project_url, source, kind, event,
                member_id, member_name, client_id, online_int,
                file_name, line, col, state, generation, extra_json,
            ),
        )

        if client_id and kind in ("presence", "cursor"):
            client_online = online_int if online_int is not None else 1
            # Do not insert brand-new orphan client rows for unmapped disconnects
            if member_id is not None or client_online == 1:
                self.conn.execute(
                    """
                    INSERT INTO clients (
                        client_id, member_id, project_url, online,
                        first_seen, last_seen, last_file, last_line, last_column
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(client_id) DO UPDATE SET
                        member_id = COALESCE(excluded.member_id, clients.member_id),
                        online = CASE WHEN ? IS NOT NULL THEN ? ELSE clients.online END,
                        last_seen = excluded.last_seen,
                        last_file = COALESCE(excluded.last_file, clients.last_file),
                        last_line = COALESCE(excluded.last_line, clients.last_line),
                        last_column = COALESCE(excluded.last_column, clients.last_column)
                    """,
                    (
                        client_id, member_id, project_url, client_online,
                        ts, ts, file_name, line, col,
                        online_int, online_int,
                    ),
                )
            else:
                self.conn.execute(
                    "UPDATE clients SET online = 0, last_seen = ? WHERE client_id = ?",
                    (ts, client_id),
                )

        if member_id and kind in ("presence", "cursor"):
            row = self.conn.execute(
                "SELECT COUNT(*) FROM clients WHERE member_id = ? AND online = 1",
                (member_id,),
            ).fetchone()
            active_clients = int(row[0]) if row else 0
            is_online = 1 if (active_clients > 0 or online_int == 1) else 0
            if online_int == 0 and active_clients == 0:
                is_online = 0
            self.conn.execute(
                """
                INSERT INTO members (
                    member_id, display_name, email, first_seen, last_seen,
                    is_online, active_clients, last_file, last_line, last_column
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(member_id) DO UPDATE SET
                    display_name = COALESCE(excluded.display_name, members.display_name),
                    email = COALESCE(excluded.email, members.email),
                    last_seen = excluded.last_seen,
                    is_online = excluded.is_online,
                    active_clients = excluded.active_clients,
                    last_file = COALESCE(excluded.last_file, members.last_file),
                    last_line = COALESCE(excluded.last_line, members.last_line),
                    last_column = COALESCE(excluded.last_column, members.last_column)
                """,
                (
                    member_id, member_name, member_email, ts, ts,
                    is_online, active_clients, file_name, line, col,
                ),
            )

        self.conn.commit()

    def resolve_client_member(self, client_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT member_id FROM clients WHERE client_id = ? AND member_id IS NOT NULL",
            (client_id,),
        ).fetchone()
        return str(row[0]) if row and row[0] else None

    def has_unconfirmed_clients(self, project_url: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM clients WHERE project_url = ? AND online = 1 "
            "AND julianday(last_seen) <= julianday('now', '-5 minutes') LIMIT 1",
            (project_url,),
        ).fetchone() is not None

    def online_clients(self, project_url: str) -> set[str]:
        return {row[0] for row in self.conn.execute(
            "SELECT client_id FROM clients WHERE project_url = ? AND online = 1", (project_url,)
        )}

    def reconcile_connected_clients(
        self, project_url: str, active_client_ids: set[str]
    ) -> None:
        """Mark previously online clients absent from a getConnectedUsers snapshot as offline."""
        rows = self.conn.execute(
            "SELECT client_id, member_id FROM clients WHERE project_url = ? AND online = 1",
            (project_url,),
        ).fetchall()
        stale_clients = [r[0] for r in rows if r[0] not in active_client_ids]
        affected_members = {r[1] for r in rows if r[1] and r[0] not in active_client_ids}
        if stale_clients:
            placeholders = ",".join("?" for _ in stale_clients)
            self.conn.execute(
                f"UPDATE clients SET online = 0 WHERE client_id IN ({placeholders})",
                stale_clients,
            )
        for member_id in affected_members:
            cnt_row = self.conn.execute(
                "SELECT COUNT(*) FROM clients WHERE member_id = ? AND online = 1",
                (member_id,),
            ).fetchone()
            active = int(cnt_row[0]) if cnt_row else 0
            self.conn.execute(
                "UPDATE members SET active_clients = ?, is_online = ? WHERE member_id = ?",
                (active, 1 if active > 0 else 0, member_id),
            )
        if stale_clients or affected_members:
            self.conn.commit()

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass


@dataclass
class SocketIOPacket:
    kind: str  # "event", "ack", "json", "control"
    event_name: str | None = None
    ack_id: str | None = None
    data: Any = None


def _split_eio_packets(payload: str) -> list[str]:
    """Split Engine.IO v4 (\\x1e-delimited) or length-prefixed polling payloads."""
    if SOCKETIO_V09_RE.match(payload):
        return [payload]
    if "\x1e" in payload:
        return [part for part in payload.split("\x1e") if part]
    # Engine.IO v3 text polling format: <len>:<packet><len>:<packet>...
    # Only accept when the length-prefixed framing consumes the entire payload.
    if EIO_LENGTH_PREFIX_RE.match(payload):
        packets: list[str] = []
        idx = 0
        total = len(payload)
        while idx < total:
            colon = payload.find(":", idx)
            if colon == -1:
                break
            length_str = payload[idx:colon]
            if not length_str.isdigit():
                break
            length = int(length_str)
            start = colon + 1
            end = start + length
            if end > total:
                break
            packets.append(payload[start:end])
            idx = end
        if packets and idx == total:
            return packets
    return [payload]


def decode_socketio_payload(payload: Any) -> list[SocketIOPacket]:
    """Decode raw WebSocket/EventSource/polling payloads into Socket.IO packets."""
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8", errors="replace")
    if not isinstance(payload, str):
        if isinstance(payload, (dict, list)):
            return [SocketIOPacket(kind="json", data=payload)]
        return []
    text = payload.strip()
    if not text:
        return []

    packets: list[SocketIOPacket] = []
    for chunk in _split_eio_packets(text):
        chunk = chunk.strip()
        if not chunk:
            continue
        # Engine.IO ping/pong/noop/close (e.g., "2", "3", "6", "40")
        if chunk.isdigit():
            packets.append(SocketIOPacket(kind="control", data=chunk))
            continue
        # Pure JSON payload (non-Socket.IO WebSocket or EventSource)
        if chunk[0] in "{[":
            try:
                decoded = json.loads(chunk)
                packets.append(SocketIOPacket(kind="json", data=decoded))
                continue
            except json.JSONDecodeError:
                pass
        # Socket.IO v0.9 framing (used by Overleaf: /socket.io/1/websocket/...)
        # e.g. "1::", "2::", "5:::{\"name\":...,\"args\":[...]}", "5:1+::{...}", "6:::1+[...]"
        v09 = SOCKETIO_V09_RE.match(chunk)
        if v09:
            pkt_type = v09.group("type")
            pkt_id = (v09.group("id") or "").rstrip("+") or None
            pkt_data = v09.group("data")
            if pkt_type in ("0", "1", "2", "7", "8"):
                packets.append(SocketIOPacket(kind="control", data=chunk))
                continue
            if pkt_type == "5" and pkt_data:
                try:
                    decoded = json.loads(pkt_data)
                except json.JSONDecodeError:
                    continue
                if isinstance(decoded, dict) and isinstance(decoded.get("name"), str):
                    ev_name = decoded["name"]
                    args = decoded.get("args")
                    ev_list = [ev_name, *args] if isinstance(args, list) else [ev_name]
                    packets.append(
                        SocketIOPacket(kind="event", event_name=ev_name, ack_id=pkt_id, data=ev_list)
                    )
                else:
                    packets.append(SocketIOPacket(kind="json", ack_id=pkt_id, data=decoded))
                continue
            if pkt_type == "6" and pkt_data:
                ack_match = SOCKETIO_V09_ACK_RE.match(pkt_data)
                if not ack_match:
                    continue
                ack_id = ack_match.group("ack")
                ack_json = ack_match.group("json")
                if not ack_json:
                    packets.append(SocketIOPacket(kind="control", ack_id=ack_id, data=None))
                    continue
                try:
                    decoded = json.loads(ack_json)
                except json.JSONDecodeError:
                    continue
                packets.append(SocketIOPacket(kind="ack", ack_id=ack_id, data=decoded))
                continue
            if pkt_type in ("3", "4") and pkt_data:
                try:
                    decoded = json.loads(pkt_data)
                    packets.append(SocketIOPacket(kind="json", ack_id=pkt_id, data=decoded))
                except json.JSONDecodeError:
                    packets.append(SocketIOPacket(kind="control", data=pkt_data))
                continue
            continue

        # Socket.IO v2/v3/v4 framing (e.g. "42[...]", "431[...]")
        match = SOCKETIO_PACKET_RE.match(chunk)
        if not match:
            continue
        eio = match.group("eio")
        sio = match.group("sio")
        ack_id = match.group("ack")
        raw_data = match.group("data")
        try:
            decoded = json.loads(raw_data)
        except json.JSONDecodeError:
            continue
        if eio == "4" and sio in ("2", "5"):
            event_name = (
                str(decoded[0])
                if isinstance(decoded, list) and decoded and isinstance(decoded[0], str)
                else None
            )
            packets.append(
                SocketIOPacket(kind="event", event_name=event_name, ack_id=ack_id, data=decoded)
            )
        elif eio == "4" and sio in ("3", "6"):
            packets.append(SocketIOPacket(kind="ack", ack_id=ack_id, data=decoded))
        else:
            packets.append(SocketIOPacket(kind="control", data=decoded))
    return packets


def _extract_cursor(obj: dict[str, Any]) -> tuple[dict[str, int], str | None]:
    cursor_source = obj.get("cursorData") if isinstance(obj.get("cursorData"), dict) else obj
    cursor: dict[str, int] = {}
    for source in ("row", "line"):
        original = next((k for k in cursor_source if str(k).lower() == source), None)
        if original is not None and isinstance(cursor_source[original], (int, float)):
            cursor["line"] = int(cursor_source[original])
            break
    for source in ("column", "col"):
        original = next((k for k in cursor_source if str(k).lower() == source), None)
        if original is not None and isinstance(cursor_source[original], (int, float)):
            cursor["column"] = int(cursor_source[original])
            break
    file_name = None
    for container in (cursor_source, obj):
        if not isinstance(container, dict):
            continue
        file_name = next(
            (
                container[k]
                for k in container
                if str(k).lower() in ("file", "filename", "path", "doc", "doc_id", "docid")
                and isinstance(container[k], str)
            ),
            None,
        )
        if file_name is not None:
            break
    return cursor, file_name


def _looks_like_connected_user(obj: dict[str, Any]) -> bool:
    keys = {str(k).lower() for k in obj}
    has_client = "client_id" in keys or "clientid" in keys
    has_user_meta = any(
        k in keys for k in ("user_id", "userid", "email", "first_name", "firstname", "last_name", "cursordata")
    )
    return has_client and has_user_meta


def _collect_doc_paths(folder: Any, prefix: str, out: dict[str, str]) -> None:
    if isinstance(folder, list):
        for item in folder:
            _collect_doc_paths(item, prefix, out)
        return
    if not isinstance(folder, dict):
        return
    name = folder.get("name")
    cur_prefix = prefix
    if isinstance(name, str) and name and name != "rootFolder":
        cur_prefix = f"{prefix}/{name}" if prefix else name
    for doc in folder.get("docs") or []:
        if isinstance(doc, dict) and isinstance(doc.get("_id"), str) and isinstance(doc.get("name"), str):
            doc_path = f"{cur_prefix}/{doc['name']}" if cur_prefix else doc["name"]
            out[doc["_id"]] = doc_path
    for sub in folder.get("folders") or []:
        _collect_doc_paths(sub, cur_prefix, out)


def extract_events(
    value: Any,
    salt: str,
    event_hint: str | None = None,
    client_to_user: dict[str, str] | None = None,
    doc_paths: dict[str, str] | None = None,
    anonymize: bool = False,
    self_client_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Extract strongly identified collaboration presence/cursor records."""
    events: list[dict[str, Any]] = []
    normalized_hint = (event_hint or "").lower()

    # Handle Socket.IO event array: ["eventName", arg1, ...]
    if isinstance(value, list) and value and isinstance(value[0], str):
        ev_name = value[0].lower()
        normalized_hint = ev_name or normalized_hint
        args = value[1:]
        if ev_name == "joinprojectresponse" and args and isinstance(args[0], dict):
            public_id = args[0].get("publicId")
            if self_client_ids is not None and isinstance(public_id, str) and public_id.strip():
                self_client_ids.add(public_id.strip())
            project = args[0].get("project")
            if doc_paths is not None and isinstance(project, dict):
                _collect_doc_paths(project.get("rootFolder"), "", doc_paths)
            return events
        if ev_name == "otupdateapplied" and args and isinstance(args[0], dict):
            upd = args[0]
            meta = upd.get("meta") if isinstance(upd.get("meta"), dict) else {}
            client_raw = meta.get("source") or likely_client_id(meta) or likely_client_id(upd)
            if isinstance(client_raw, (str, int)):
                client_raw = str(client_raw).strip() or None
            else:
                client_raw = None
            if self_client_ids is not None and client_raw and client_raw in self_client_ids:
                return events
            user_raw = likely_user_id(meta) or likely_user_id(upd)
            if client_to_user is not None and client_raw and user_raw and user_raw != client_raw:
                client_to_user[client_raw] = user_raw
            elif client_to_user is not None and client_raw and (user_raw is None or user_raw == client_raw):
                user_raw = client_to_user.get(client_raw) or user_raw
            doc_id = upd.get("doc") or upd.get("doc_id") or upd.get("docId")
            file_name = doc_paths.get(doc_id, doc_id) if (doc_paths is not None and isinstance(doc_id, str)) else (doc_id if isinstance(doc_id, str) else None)
            if user_raw or client_raw:
                ev_rec: dict[str, Any] = {
                    "kind": "presence",
                    "member_id": stable_id(user_raw, salt),
                    "client_id": stable_id(client_raw, salt),
                    "online": True,
                    "event": "otupdateapplied",
                }
                if file_name:
                    ev_rec["file"] = file_name
                events.append(ev_rec)
            return events
        if ev_name == "clienttracking.clientdisconnected" and args:
            target = args[0]
            client_raw = (
                str(target)
                if isinstance(target, (str, int))
                else likely_client_id(target) if isinstance(target, dict) else None
            )
            if self_client_ids is not None and client_raw and client_raw in self_client_ids:
                return events
            user_raw = (
                likely_user_id(target)
                if isinstance(target, dict)
                else (client_to_user.get(client_raw) if client_to_user and client_raw else None)
            )
            if client_raw or user_raw:
                events.append(
                    {
                        "kind": "presence",
                        "member_id": stable_id(user_raw, salt),
                        "client_id": stable_id(client_raw, salt),
                        "online": False,
                        "event": ev_name,
                    }
                )
            return events
        if len(args) == 1 and isinstance(args[0], dict):
            value = {**args[0], "event": value[0]}
        elif args:
            value = args

    is_hint_collab = normalized_hint in KNOWN_COLLAB_EVENTS or "clienttracking" in normalized_hint

    for obj in walk_objects(value):
        keys = {str(k).lower() for k in obj}
        # Skip nested cursorData dicts as standalone objects; parent object handles them.
        if keys <= {"row", "column", "line", "col", "doc_id", "docid", "file"}:
            continue

        client_raw = likely_client_id(obj)
        if self_client_ids is not None and client_raw and client_raw in self_client_ids:
            continue
        user_raw = likely_user_id(obj)
        if client_to_user is not None and client_raw and user_raw and user_raw != client_raw:
            client_to_user[client_raw] = user_raw
        elif client_to_user is not None and client_raw and (user_raw is None or user_raw == client_raw):
            mapped = client_to_user.get(client_raw)
            if mapped:
                user_raw = mapped

        member_id = stable_id(user_raw, salt)
        client_id = stable_id(client_raw, salt)
        member_name = None if anonymize else extract_display_name(obj)
        member_email = None if anonymize else extract_email(obj)
        event_name = str(obj.get("event", "")).lower() or normalized_hint
        is_collab_event = (
            is_hint_collab
            or event_name in KNOWN_COLLAB_EVENTS
            or "clienttracking" in event_name
        )
        has_identity = user_raw is not None or client_raw is not None
        has_presence_signal = (
            is_collab_event
            or _looks_like_connected_user(obj)
            or any(key in keys for key in ("online", "isonline", "connected", "cursordata"))
        )

        if has_identity and has_presence_signal:
            online: bool | None = None
            for key in ("online", "isonline", "connected", "active"):
                original = next((k for k in obj if str(k).lower() == key), None)
                if original is not None and isinstance(obj[original], bool):
                    online = obj[original]
                    break
            if online is None:
                if "disconnected" in event_name:
                    online = False
                elif (
                    "clientupdated" in event_name
                    or "getconnectedusers" in event_name
                    or _looks_like_connected_user(obj)
                ):
                    online = True
            ev_rec: dict[str, Any] = {
                "kind": "presence",
                "member_id": member_id,
                "client_id": client_id,
                "online": online,
                "event": event_name or None,
            }
            if member_name:
                ev_rec["member_name"] = member_name
            if member_email:
                ev_rec["member_email"] = member_email
            events.append(ev_rec)

        cursor, file_name = _extract_cursor(obj)
        if doc_paths is not None and file_name in doc_paths:
            file_name = doc_paths[file_name]
        has_cursor_coords = "line" in cursor and "column" in cursor
        if has_identity and has_cursor_coords and (
            is_collab_event
            or "cursordata" in keys
            or "doc_id" in keys
            or "docid" in keys
            or file_name is not None
        ):
            cur_rec: dict[str, Any] = {
                "kind": "cursor",
                "member_id": member_id,
                "client_id": client_id,
                "file": file_name,
                "cursor": cursor,
                "event": event_name or None,
            }
            if member_name:
                cur_rec["member_name"] = member_name
            events.append(cur_rec)
    return events


@dataclass
class Monitor:
    project_url: str
    output: Path | None
    profile_dir: Path
    salt: str
    db_path: Path | None = None
    anonymize: bool = False
    include_self: bool = False
    debug_frames: bool = False
    health_interval: float = 5.0
    stale_after: float = 45.0
    reload_timeout: float = 30.0
    max_backoff: float = 60.0
    max_failures: int = 12

    session_cookies: list[dict[str, Any]] = field(default_factory=list, repr=False)
    project_name: str = field(default="", init=False)
    access_denied: bool = field(default=False, init=False)
    stop_event: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False)
    refresh_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    context: BrowserContext | None = field(default=None, init=False, repr=False)
    page: Page | None = field(default=None, init=False, repr=False)
    store: SQLiteStore | None = field(default=None, init=False, repr=False)
    websockets: set[Any] = field(default_factory=set, init=False, repr=False)
    tasks: set[asyncio.Task[Any]] = field(default_factory=set, init=False, repr=False)
    pending_acks: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    client_to_user: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    self_client_ids: set[str] = field(default_factory=set, init=False, repr=False)
    doc_paths: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    recent_frame_hashes: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    generation: int = field(default=0, init=False)
    state: str = field(default="starting", init=False)
    last_activity: float = field(default_factory=time.monotonic, init=False)
    last_http_success: float = field(default_factory=time.monotonic, init=False)
    last_online: bool | None = field(default=None, init=False)
    consecutive_failures: int = field(default=0, init=False)
    refresh_requested: bool = field(default=False, init=False)
    last_presence_check: float = field(default_factory=time.monotonic, init=False)

    def __post_init__(self) -> None:
        if self.db_path is not None:
            self.store = SQLiteStore(self.db_path)

    def reset_presence(self) -> None:
        """Only live state belongs to the current connection, never rewrite history."""
        self.pending_acks.clear()
        self.client_to_user.clear()
        self.recent_frame_hashes.clear()
        self.last_presence_check = time.monotonic()
        if self.store:
            self.store.reconcile_connected_clients(self.project_url, set())

    def needs_presence_snapshot(self, now: float) -> bool:
        # Use a normal editor reload to get a passive snapshot, not synthetic
        # socket commands. Inactivity alone never proves that a user left.
        if not self.store or now - self.last_presence_check < 300:
            return False
        self.last_presence_check = now
        return self.store.has_unconfirmed_clients(self.project_url)

    def write(self, record: dict[str, Any]) -> None:
        if self.output is not None:
            self.output.parent.mkdir(parents=True, exist_ok=True)
            with self.output.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        if self.store is not None:
            self.store.record(record)

    def record_events(self, source: str, events: list[dict[str, Any]], raw: Any = None) -> None:
        for event in events:
            record = {"timestamp": utc_now(), "project_url": self.project_url,
                      "source": source, **event}
            if self.debug_frames and raw is not None:
                record["payload"] = scrub(raw)
            self.write(record)

    def record_debug_frame(self, source: str, packet: SocketIOPacket) -> None:
        if not self.debug_frames or packet.kind == "control":
            return
        self.write(
            {
                "timestamp": utc_now(),
                "project_url": self.project_url,
                "source": source,
                "kind": "debug_frame",
                "packet_kind": packet.kind,
                "event": packet.event_name,
                "ack_id": packet.ack_id,
                "payload": scrub(packet.data),
            }
        )

    def status(self, kind: str, **fields: Any) -> None:
        self.write({"timestamp": utc_now(), "project_url": self.project_url,
                    "source": "lifecycle", "kind": kind, "state": self.state,
                    "generation": self.generation, **fields})

    def schedule(self, coroutine: Any) -> None:
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def _is_duplicate_frame(self, raw_text: str) -> bool:
        window = max(10.0, self.health_interval * 2.5)
        now = time.monotonic()
        digest = hashlib.sha1(raw_text.encode("utf-8", errors="replace")).hexdigest()
        prev = self.recent_frame_hashes.get(digest)
        self.recent_frame_hashes[digest] = now
        if len(self.recent_frame_hashes) > 512:
            cutoff = now - window
            self.recent_frame_hashes = {
                k: ts for k, ts in self.recent_frame_hashes.items() if ts >= cutoff
            }
        return prev is not None and (now - prev) < window

    def _process_outbound_payload(self, payload: Any) -> None:
        for packet in decode_socketio_payload(payload):
            if packet.kind == "event" and packet.ack_id and packet.event_name:
                self.pending_acks[packet.ack_id] = packet.event_name.lower()
                if len(self.pending_acks) > 200:
                    oldest = next(iter(self.pending_acks))
                    self.pending_acks.pop(oldest, None)

    def _process_inbound_payload(self, source: str, payload: Any, deduplicate: bool = True) -> None:
        raw_text = (
            payload.decode("utf-8", errors="replace")
            if isinstance(payload, bytes)
            else payload if isinstance(payload, str) else None
        )
        if raw_text is not None:
            if not raw_text.strip():
                return
            self.last_activity = time.monotonic()
            if deduplicate and self._is_duplicate_frame(raw_text):
                return
        packets = decode_socketio_payload(payload)
        if not packets:
            return
        self.last_activity = time.monotonic()
        for packet in packets:
            if packet.kind == "control":
                continue
            event_hint = packet.event_name
            if packet.kind == "ack" and packet.ack_id:
                event_hint = self.pending_acks.pop(packet.ack_id, event_hint)
            data = packet.data
            if (isinstance(data, list) and len(data) > 1 and data[0] == "joinProjectResponse"
                    and isinstance(data[1], dict)):
                project = data[1].get("project")
                if isinstance(project, dict) and isinstance(project.get("name"), str):
                    self.project_name = project["name"].strip()
            previous_self_count = len(self.self_client_ids)
            events = extract_events(
                packet.data,
                self.salt,
                event_hint=event_hint,
                client_to_user=self.client_to_user,
                doc_paths=self.doc_paths,
                anonymize=self.anonymize,
                self_client_ids=None if self.include_self else self.self_client_ids,
            )
            if self.store and len(self.self_client_ids) > previous_self_count:
                # A snapshot may arrive before joinProjectResponse. Only retire
                # our own socket, never other tabs belonging to the same user.
                active = self.store.online_clients(self.project_url)
                active.difference_update(stable_id(cid, self.salt) for cid in self.self_client_ids)
                self.store.reconcile_connected_clients(self.project_url, active)
            filtered_events: list[dict[str, Any]] = []
            for ev in events:
                if (
                    ev.get("kind") == "presence"
                    and ev.get("online") is False
                    and not ev.get("member_id")
                ):
                    cid = ev.get("client_id")
                    resolved = self.store.resolve_client_member(cid) if (self.store and cid) else None
                    if resolved:
                        ev["member_id"] = resolved
                    elif not self.debug_frames:
                        # Skip orphan ghost disconnects for clients never seen online
                        continue
                filtered_events.append(ev)

            if filtered_events:
                self.record_events(source, filtered_events, packet.data)
            else:
                self.record_debug_frame(source, packet)

            if (
                self.store is not None
                and event_hint
                and "getconnectedusers" in event_hint.lower()
            ):
                active_cids = {
                    ev["client_id"]
                    for ev in filtered_events
                    if ev.get("kind") == "presence" and ev.get("online") is not False and ev.get("client_id")
                }
                self.store.reconcile_connected_clients(self.project_url, active_cids)
                self.last_presence_check = time.monotonic()

    async def inspect_page_state(self, page: Page, generation: int) -> None:
        if page is not self.page or generation != self.generation or page.is_closed():
            return
        try:
            state = await page.evaluate(
                """() => ({
                  online: navigator.onLine,
                  initial: window.__INITIAL_STATE__ ?? null,
                  next: window.__NEXT_DATA__ ?? null,
                  title: document.title,
                  url: location.href,
                  frames: (window.__overleafMonitorFrames || []).splice(0, 100),
                  sentFrames: (window.__overleafMonitorSentFrames || []).splice(0, 100)
                })"""
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.status("page_check_failed", error=type(exc).__name__)
            self.refresh_requested = True
            return
        online = bool(state.get("online", True))
        if self.last_online is None:
            self.last_online = online
        elif online != self.last_online:
            self.last_online = online
            self.state = "connected" if online else "offline"
            self.status("online" if online else "offline")
            if online:
                self.refresh_requested = True
        current_url = str(state.get("url", "")).lower()
        if any(path in current_url for path in LOGIN_PATHS):
            if self.state != "manual_intervention":
                self.state = "manual_intervention"
                self.status("auth_required")
            return
        if self.state == "manual_intervention":
            self.state = "connected"
            self.last_activity = time.monotonic()
            self.status("auth_recovered")
        for sent in state.get("sentFrames", []):
            raw = sent.get("data") if isinstance(sent, dict) else sent
            self._process_outbound_payload(raw)
        # navigator.onLine is a transport hint, not a collaboration event.
        for frame in state.get("frames", []):
            raw = frame.get("data") if isinstance(frame, dict) else frame
            source = frame.get("kind", "page-realtime") if isinstance(frame, dict) else "page-realtime"
            self._process_inbound_payload(source, raw, deduplicate=True)

    async def handle_response(self, response: Any, page: Page, generation: int) -> None:
        if page is not self.page or generation != self.generation:
            return
        status = response.status
        url_lower = response.url.lower()
        if self.session_cookies and response.url.split("?")[0] in (
            self.project_url, self.project_url + "/updates"
        ) and status in (401, 403, 404):
            self.access_denied = True
        relevant = any(word in url_lower
                       for word in ("presence", "collabor", "socket", "editor", "project"))
        if relevant and 200 <= status < 400:
            self.last_http_success = time.monotonic()
        if relevant and (status in (408, 429) or status >= 500):
            self.status("http_failure", status=status)
        if not relevant or not (200 <= status < 300):
            return
        try:
            content_type = response.headers.get("content-type", "").lower()
            if "json" in content_type:
                payload = await response.json()
                if generation != self.generation:
                    return
                events = extract_events(
                    payload,
                    self.salt,
                    client_to_user=self.client_to_user,
                    doc_paths=self.doc_paths,
                    anonymize=self.anonymize,
                    self_client_ids=None if self.include_self else self.self_client_ids,
                )
                if events:
                    self.record_events("http", events, payload)
            elif "socket.io" in url_lower and "text" in content_type:
                text = await response.text()
                if generation != self.generation:
                    return
                self._process_inbound_payload("http-polling", text, deduplicate=True)
        except Exception:
            return

    async def handle_request_failed(self, request: Any, page: Page, generation: int) -> None:
        if page is self.page and generation == self.generation:
            self.status("request_failed", resource=request.resource_type)

    async def handle_frame(self, payload: Any, websocket: Any, generation: int) -> None:
        if generation != self.generation or websocket not in self.websockets:
            return
        self._process_inbound_payload("websocket", payload, deduplicate=True)

    async def handle_frame_sent(self, payload: Any, websocket: Any, generation: int) -> None:
        if generation != self.generation or websocket not in self.websockets:
            return
        self._process_outbound_payload(payload)

    def handle_websocket(self, websocket: Any, page: Page, generation: int) -> None:
        """Register listeners synchronously so early frames are not missed."""
        if page is not self.page or generation != self.generation:
            return
        self.websockets.add(websocket)

        def received(payload: Any) -> None:
            self.schedule(self.handle_frame(payload, websocket, generation))

        def sent(payload: Any) -> None:
            self.schedule(self.handle_frame_sent(payload, websocket, generation))

        def closed(_: Any = None) -> None:
            self.websockets.discard(websocket)
            if page is self.page and generation == self.generation:
                self.status("websocket_closed")
                self.refresh_requested = True

        def socket_error(error: Any = None) -> None:
            self.websockets.discard(websocket)
            if page is self.page and generation == self.generation:
                self.status("websocket_error", error=str(error)[:200] if error else None)
                self.refresh_requested = True

        websocket.on("framereceived", received)
        websocket.on("framesent", sent)
        websocket.on("close", closed)
        websocket.on("socketerror", socket_error)

    async def attach_page(self, page: Page) -> None:
        self.page = page
        self.generation += 1
        self.websockets.clear()
        self.pending_acks.clear()
        page.on("response", lambda response: self.schedule(self.handle_response(response, page, self.generation)))
        page.on("requestfailed", lambda request: self.schedule(self.handle_request_failed(request, page, self.generation)))
        page.on("websocket", lambda websocket: self.handle_websocket(websocket, page, self.generation))
        page.on("close", lambda: self._page_lost("page_closed", page))
        page.on("crash", lambda: self._page_lost("page_crashed", page))
        await page.add_init_script(
            """(() => {
              window.__overleafMonitorFrames = [];
              window.__overleafMonitorSentFrames = [];
              const push = (bucket, kind, data) => {
                try {
                  const text = typeof data === 'string' ? data : JSON.stringify(data);
                  if (text && bucket.length < 500)
                    bucket.push({kind, data: text.slice(0, 20000)});
                } catch (_) {}
              };
              const NativeWebSocket = window.WebSocket;
              if (NativeWebSocket) {
                const WrappedWebSocket = function(...args) {
                  const socket = new NativeWebSocket(...args);
                  socket.addEventListener('message', event => push(window.__overleafMonitorFrames, 'websocket-page', event.data));
                  const origSend = socket.send.bind(socket);
                  socket.send = function(data) {
                    push(window.__overleafMonitorSentFrames, 'websocket-page-sent', data);
                    return origSend(data);
                  };
                  return socket;
                };
                Object.setPrototypeOf(WrappedWebSocket, NativeWebSocket);
                WrappedWebSocket.prototype = NativeWebSocket.prototype;
                Object.defineProperty(window, 'WebSocket', {value: WrappedWebSocket, configurable: true, writable: true});
              }
              const NativeEventSource = window.EventSource;
              if (NativeEventSource) {
                const WrappedEventSource = function(...args) {
                  const source = new NativeEventSource(...args);
                  source.addEventListener('message', event => push(window.__overleafMonitorFrames, 'eventsource-page', event.data));
                  return source;
                };
                Object.setPrototypeOf(WrappedEventSource, NativeEventSource);
                WrappedEventSource.prototype = NativeEventSource.prototype;
                Object.defineProperty(window, 'EventSource', {value: WrappedEventSource, configurable: true, writable: true});
              }
              window.addEventListener('online', () => window.__overleafMonitorOnline = true);
              window.addEventListener('offline', () => window.__overleafMonitorOnline = false);
            })()"""
        )

    def _page_lost(self, reason: str, page: Page) -> None:
        if page is self.page and not self.stop_event.is_set():
            self.status(reason)
            self.refresh_requested = True

    async def refresh_page(self) -> bool:
        async with self.refresh_lock:
            if self.stop_event.is_set() or self.page is None or self.page.is_closed():
                return False
            self.generation += 1
            self.websockets.clear()
            self.reset_presence()
            generation = self.generation
            self.state = "refreshing"
            self.status("refresh_started")
            try:
                await self.page.reload(wait_until="domcontentloaded", timeout=int(self.reload_timeout * 1000))
                await self.inspect_page_state(self.page, generation)
                if self.page.is_closed():
                    raise RuntimeError("page closed after reload")
            except Exception as exc:
                self.state = "degraded"
                self.status("refresh_failed", error=type(exc).__name__)
                return False
            self.last_activity = time.monotonic()
            self.last_http_success = self.last_activity
            self.refresh_requested = False
            self.consecutive_failures = 0
            if self.state != "manual_intervention":
                self.state = "connected"
            self.status("refresh_succeeded")
            return True

    async def close_context(self) -> None:
        self.generation += 1
        self.websockets.clear()
        self.reset_presence()
        if self.context is not None:
            try:
                await self.context.close()
            except Exception:
                pass
        self.context = None
        self.page = None

    async def launch_context(self, playwright: Any, headless: bool) -> None:
        self.context = await playwright.chromium.launch_persistent_context(
            str(self.profile_dir), headless=headless,
            viewport={"width": 1440, "height": 1000},
        )
        if self.session_cookies:
            await self.context.add_cookies(self.session_cookies)
        page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        await self.attach_page(page)
        response = await page.goto(self.project_url, wait_until="domcontentloaded",
                        timeout=int(self.reload_timeout * 1000))
        if self.session_cookies and response and response.status in (401, 403, 404):
            self.access_denied = True
            self.state = "manual_intervention"
            self.status("auth_required")
            return
        self.state = "starting"
        await self.inspect_page_state(page, self.generation)
        if self.state == "manual_intervention":
            return
        self.state = "connected"
        self.consecutive_failures = 0
        self.last_activity = time.monotonic()
        self.status("connected")

    async def run(self, headless: bool) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        async with async_playwright() as playwright:
            try:
                while not self.stop_event.is_set():
                    if self.context is None or self.page is None or self.page.is_closed():
                        await self.close_context()
                        try:
                            await self.launch_context(playwright, headless)
                        except Exception as exc:
                            await self.close_context()
                            self.consecutive_failures += 1
                            self.state = "degraded"
                            self.status("reconnect_failed", error=type(exc).__name__,
                                        attempt=self.consecutive_failures)
                            if self.consecutive_failures >= self.max_failures:
                                self.state = "manual_intervention"
                                self.status("manual_intervention", reason="too_many_failures")
                                await asyncio.sleep(self.max_backoff)
                            else:
                                delay = min(self.max_backoff,
                                            2 ** min(self.consecutive_failures, 6)) + random.random()
                                await asyncio.sleep(delay)
                            continue
                    await self.inspect_page_state(self.page, self.generation)
                    now = time.monotonic()
                    stale = now - max(self.last_activity, self.last_http_success) > self.stale_after
                    offline = self.last_online is False
                    waiting_for_auth = self.state == "manual_intervention"
                    if not offline and not waiting_for_auth and (
                        self.refresh_requested or stale or self.needs_presence_snapshot(now)
                    ):
                        if not await self.refresh_page():
                            await self.close_context()
                    await asyncio.sleep(max(0.5, self.health_interval))
            finally:
                for task in list(self.tasks):
                    task.cancel()
                if self.tasks:
                    await asyncio.gather(*self.tasks, return_exceptions=True)
                await self.close_context()
                if self.store is not None:
                    self.store.close()

    def stop(self) -> None:
        self.stop_event.set()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-url", required=True, help="Authorized Overleaf project URL")
    parser.add_argument("--db", type=Path, default=Path("overleaf_presence.db"),
                        help="SQLite database path (default: overleaf_presence.db)")
    parser.add_argument("--no-db", action="store_true", help="Disable SQLite recording")
    parser.add_argument("--output", type=Path, default=Path("overleaf_presence.jsonl"),
                        help="Optional JSONL log path (set --no-jsonl to disable)")
    parser.add_argument("--no-jsonl", action="store_true", help="Disable JSONL file output")
    parser.add_argument("--anonymize", action="store_true",
                        help="Omit member display names and emails (keep only salted hashes)")
    parser.add_argument("--include-self", action="store_true",
                        help="Include the monitor's own browser session in presence/cursor records")
    parser.add_argument("--profile-dir", type=Path, default=Path.home() / ".cache" / "overleaf-monitor")
    parser.add_argument("--interval", type=float, default=5.0, help="Health-check interval in seconds")
    parser.add_argument("--stale-after", type=float, default=45.0,
                        help="Seconds without activity before a refresh is attempted")
    parser.add_argument("--reload-timeout", type=float, default=30.0,
                        help="Page reload/navigation timeout in seconds")
    parser.add_argument("--max-backoff", type=float, default=60.0,
                        help="Maximum reconnect delay in seconds")
    parser.add_argument("--max-failures", type=int, default=12,
                        help="Failures before manual-intervention status")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--debug-frames", action="store_true", help="Store scrubbed raw payloads")
    parser.add_argument("--salt", default=os.environ.get("OVERLEAF_MONITOR_SALT", "local-monitor"),
                        help="Salt for one-way member IDs; keep stable to correlate records")
    return parser.parse_args()


async def main() -> None:
    args = parse_args()
    parsed = urlparse(args.project_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise SystemExit("Refusing invalid project URL (expected http:// or https:// URL)")
    args.project_url = args.project_url.strip()
    monitor = Monitor(
        project_url=args.project_url,
        output=None if args.no_jsonl else args.output,
        profile_dir=args.profile_dir,
        salt=args.salt,
        db_path=None if args.no_db else args.db,
        anonymize=args.anonymize,
        include_self=args.include_self,
        debug_frames=args.debug_frames,
        health_interval=max(0.5, args.interval),
        stale_after=max(args.stale_after, args.interval * 2),
        reload_timeout=max(5.0, args.reload_timeout),
        max_backoff=max(1.0, args.max_backoff),
        max_failures=max(1, args.max_failures),
    )
    try:
        await monitor.run(args.headless)
    except asyncio.CancelledError:
        monitor.stop()
        raise


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
