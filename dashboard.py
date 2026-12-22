#!/usr/bin/env python3
"""Local web dashboard & static HTML exporter for Overleaf SQLite presence DB.

Usage:
  # Start live auto-refreshing web dashboard:
  python3 dashboard.py --db overleaf_presence.db --port 8765

  # Export a standalone single-file HTML snapshot (no server needed to view):
  python3 dashboard.py --db overleaf_presence.db --export report.html
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

from git_contributions import summarize_contributions


RANGE_DELTAS = {
    "1h": timedelta(hours=1),
    "6h": timedelta(hours=6),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "all": None,
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def cutoff_for_range(range_key: str) -> str | None:
    delta = RANGE_DELTAS.get(range_key, RANGE_DELTAS["24h"])
    if delta is None:
        return None
    return (datetime.now(timezone.utc) - delta).isoformat().replace("+00:00", "Z")


def open_db_readonly(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def query_dashboard_data(
    db_path: Path,
    range_key: str = "24h",
    member_filter: str | None = None,
    kind_filter: str | None = None,
    search_query: str | None = None,
    limit: int = 150,
) -> dict[str, Any]:
    if not db_path.exists():
        return {
            "meta": {
                "db_path": str(db_path),
                "exists": False,
                "generated_at": utc_now(),
                "range": range_key,
                "monitor_state": "no_database",
            },
            "kpis": {
                "online_members": 0,
                "active_tabs": 0,
                "total_members": 0,
                "presence_events": 0,
                "cursor_events": 0,
                "top_file": None,
            },
            "members": [],
            "files": [],
            "activity_timestamps": [],
            "events": [],
            "contributions": {"authors": [], "files": [], "recent_commits": [], "last_run": None},
        }

    cutoff = cutoff_for_range(range_key)
    conn = open_db_readonly(db_path)
    try:
        # Global meta & latest lifecycle
        meta_row = conn.execute(
            """
            SELECT COUNT(*) AS total_events,
                   MIN(timestamp) AS first_ts,
                   MAX(timestamp) AS last_ts,
                   MAX(project_url) AS project_url
            FROM events
            """
        ).fetchone()
        lifecycle_row = conn.execute(
            """
            SELECT timestamp, kind, state, generation
            FROM events
            WHERE source = 'lifecycle'
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()

        # Range filter clauses for events
        where_parts: list[str] = []
        params: list[Any] = []
        if cutoff:
            where_parts.append("timestamp >= ?")
            params.append(cutoff)
        if member_filter:
            where_parts.append("e.member_id = ?")
            params.append(member_filter)
        where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""

        # KPI counts within range (+ member filter)
        kpi_row = conn.execute(
            f"""
            SELECT
                SUM(CASE WHEN kind = 'presence' THEN 1 ELSE 0 END) AS presence_events,
                SUM(CASE WHEN kind = 'cursor' THEN 1 ELSE 0 END) AS cursor_events
            FROM events e
            {where_sql}
            """,
            params,
        ).fetchone()

        # Members table + range stats
        range_only_where = "WHERE timestamp >= ?" if cutoff else ""
        range_only_params = [cutoff] if cutoff else []
        member_stats = {
            r["member_id"]: dict(r)
            for r in conn.execute(
                f"""
                SELECT
                    member_id,
                    COUNT(*) AS event_count,
                    SUM(CASE WHEN kind = 'cursor' THEN 1 ELSE 0 END) AS cursor_count,
                    COUNT(DISTINCT substr(timestamp, 1, 16)) AS active_minutes
                FROM events
                {range_only_where}
                {"AND" if range_only_where else "WHERE"} member_id IS NOT NULL
                  AND kind IN ('presence', 'cursor')
                GROUP BY member_id
                """,
                range_only_params,
            ).fetchall()
        }

        member_top_files = {}
        for r in conn.execute(
            f"""
            SELECT member_id, file, COUNT(*) AS cnt
            FROM events
            {range_only_where}
            {"AND" if range_only_where else "WHERE"} member_id IS NOT NULL
              AND file IS NOT NULL AND file != ''
            GROUP BY member_id, file
            ORDER BY cnt DESC
            """,
            range_only_params,
        ).fetchall():
            if r["member_id"] not in member_top_files:
                member_top_files[r["member_id"]] = r["file"]

        members: list[dict[str, Any]] = []
        online_members = 0
        active_tabs = 0
        for r in conn.execute(
            """
            SELECT member_id, display_name, email, first_seen, last_seen,
                   is_online, active_clients, last_file, last_line, last_column
            FROM members
            ORDER BY is_online DESC, last_seen DESC
            """
        ).fetchall():
            m = dict(r)
            st = member_stats.get(m["member_id"], {})
            m["event_count"] = int(st.get("event_count") or 0)
            m["cursor_count"] = int(st.get("cursor_count") or 0)
            m["active_minutes"] = int(st.get("active_minutes") or 0)
            m["top_file"] = member_top_files.get(m["member_id"]) or m.get("last_file")
            m["is_online"] = bool(m["is_online"])
            if m["is_online"]:
                online_members += 1
                active_tabs += max(1, int(m.get("active_clients") or 0))
            members.append(m)

        # File hotspots
        file_where = list(where_parts)
        file_where.append("file IS NOT NULL AND file != ''")
        file_where.append("kind IN ('presence', 'cursor')")
        files = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT
                    file,
                    COUNT(*) AS count,
                    COUNT(DISTINCT member_id) AS unique_members,
                    MIN(line) AS min_line,
                    MAX(line) AS max_line,
                    MAX(timestamp) AS last_seen
                FROM events e
                WHERE {" AND ".join(file_where)}
                GROUP BY file
                ORDER BY count DESC
                LIMIT 15
                """,
                params,
            ).fetchall()
        ]

        # Activity timestamps (for client-side local-timezone timeline + 7x24 heatmap)
        ts_where = list(where_parts)
        ts_where.append("kind IN ('presence', 'cursor')")
        activity_timestamps = [
            {"ts": r["timestamp"], "kind": r["kind"]}
            for r in conn.execute(
                f"""
                SELECT timestamp, kind
                FROM events e
                WHERE {" AND ".join(ts_where)}
                ORDER BY id DESC
                LIMIT 8000
                """,
                params,
            ).fetchall()
        ]

        # Recent events table
        ev_where = list(where_parts)
        ev_params = list(params)
        if kind_filter and kind_filter != "all":
            ev_where.append("kind = ?")
            ev_params.append(kind_filter)
        if search_query:
            like = f"%{search_query}%"
            ev_where.append(
                "(COALESCE(e.member_name,m.display_name,'') LIKE ? OR COALESCE(e.member_id,'') LIKE ? "
                "OR COALESCE(file,'') LIKE ? OR COALESCE(event,'') LIKE ? OR COALESCE(kind,'') LIKE ?)"
            )
            ev_params.extend([like, like, like, like, like])
        ev_where_sql = ("WHERE " + " AND ".join(ev_where)) if ev_where else ""
        ev_params.append(max(1, min(limit, 500)))
        events = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT
                    e.id, e.timestamp, e.source, e.kind, e.event,
                    e.member_id, COALESCE(e.member_name, m.display_name) AS member_name,
                    e.client_id, e.online, e.file, e.line, e.col, e.state, e.generation
                FROM events e
                LEFT JOIN members m ON m.member_id = e.member_id
                {ev_where_sql}
                ORDER BY e.id DESC
                LIMIT ?
                """,
                ev_params,
            ).fetchall()
        ]

        return {
            "meta": {
                "db_path": str(db_path),
                "exists": True,
                "generated_at": utc_now(),
                "range": range_key,
                "project_url": meta_row["project_url"] if meta_row else None,
                "total_events": int(meta_row["total_events"] or 0) if meta_row else 0,
                "first_event_ts": meta_row["first_ts"] if meta_row else None,
                "last_event_ts": meta_row["last_ts"] if meta_row else None,
                "monitor_state": lifecycle_row["state"] if lifecycle_row else "unknown",
                "last_lifecycle": dict(lifecycle_row) if lifecycle_row else None,
            },
            "kpis": {
                "online_members": online_members,
                "active_tabs": active_tabs,
                "total_members": len(members),
                "presence_events": int((kpi_row["presence_events"] or 0) if kpi_row else 0),
                "cursor_events": int((kpi_row["cursor_events"] or 0) if kpi_row else 0),
                "top_file": files[0]["file"] if files else None,
            },
            "members": members,
            "files": files,
            "activity_timestamps": activity_timestamps,
            "events": events,
            "contributions": summarize_contributions(db_path),
        }
    finally:
        conn.close()


def project_counts(db, range_key):
    conn = open_db_readonly(db)
    try:
        cutoff = cutoff_for_range(range_key) or ""
        row = conn.execute("""
            SELECT (SELECT COUNT(*) FROM members WHERE is_online = 1) AS online,
                   (SELECT COUNT(*) FROM events WHERE kind IN ('presence', 'cursor')
                    AND timestamp >= ?) AS activity
        """, (cutoff,)).fetchone()
        return dict(row)
    finally:
        conn.close()


def make_handler(db_path: Path, html_path: Path, collector=None):
    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_bytes(self, body: bytes, content_type: str, status: int = HTTPStatus.OK) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def local_host(self):
            return re.fullmatch(r"(?:localhost|127\.0\.0\.1)(?::[0-9]+)?", self.headers.get("Host", ""))

        def do_POST(self):
            if not collector or self.path != "/api/setup":
                return self.send_error(404)
            if (not self.local_host() or self.headers.get("Origin") != "http://" + self.headers["Host"]
                    or self.headers.get_content_type() != "application/json"):
                return self.send_error(403)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 65536:
                    return self.send_error(413)
                data = json.loads(self.rfile.read(size))
            except ValueError:
                return self.send_error(400)
            if not isinstance(data, dict):
                return self.send_error(400)
            if data.get("action") in ("open", "finish", "cancel"):
                from login_bridge import login_action
                code, result = login_action(collector, data)
                return self._send_bytes(json.dumps(result).encode(), "application/json", code)
            code, message, key = collector.update(data)
            self._send_bytes(json.dumps({"message": message, "project": key}).encode(), "application/json", code)

        def do_GET(self) -> None:
            if collector and not self.local_host():
                return self.send_error(403)
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            key = qs.get("project", ["main"])[0]
            if collector and parsed.path.startswith("/novnc/"):
                from login_bridge import serve_script
                return serve_script(self, parsed.path)
            if collector and parsed.path.startswith("/display/"):
                from login_bridge import display
                return display(self, parsed.path)
            if collector and parsed.path == "/setup":
                return self._send_bytes(html_path.with_name("setup.html").read_bytes(), "text/html; charset=utf-8")
            if collector and key not in collector.items:
                return self._send_bytes(b'{"error":"Unknown project"}', "application/json", 404)
            if collector and parsed.path == "/api/setup":
                return self._send_bytes(json.dumps(collector.public(key)).encode(), "application/json")
            if parsed.path in ("/", "/index.html", "/dashboard.html"):
                if not html_path.exists():
                    self._send_bytes(b"dashboard.html not found", "text/plain", HTTPStatus.NOT_FOUND)
                    return
                body = html_path.read_bytes()
                if collector:
                    body = body.replace(b"<body>", b"<body data-managed>")
                self._send_bytes(body, "text/html; charset=utf-8")
                return

            if parsed.path == "/api/dashboard":
                range_key = qs.get("range", ["24h"])[0]
                member = qs.get("member", [""])[0] or None
                kind = qs.get("kind", ["all"])[0] or "all"
                search = qs.get("q", [""])[0] or None
                try:
                    limit = int(qs.get("limit", ["150"])[0])
                except ValueError:
                    limit = 150
                try:
                    payload = query_dashboard_data(
                        collector.items[key].db if collector else db_path,
                        range_key=range_key,
                        member_filter=member,
                        kind_filter=kind,
                        search_query=search,
                        limit=limit,
                    )
                    if collector:
                        overview = collector.public(key)
                        for item in overview["projects"]:
                            try:
                                item.update(project_counts(collector.items[item["id"]].db, range_key))
                            except sqlite3.Error:
                                item.update(activity=None, online=None)
                        payload["overview"] = overview
                    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self._send_bytes(data, "application/json; charset=utf-8")
                except Exception as exc:
                    err = json.dumps({"error": str(exc)}).encode("utf-8")
                    self._send_bytes(err, "application/json; charset=utf-8", HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            self._send_bytes(b"Not Found", "text/plain", HTTPStatus.NOT_FOUND)

    return DashboardHandler


def export_static_html(db_path: Path, html_path: Path, out_path: Path, range_key: str) -> None:
    template = html_path.read_text(encoding="utf-8")
    data = query_dashboard_data(db_path, range_key=range_key, limit=300)
    injected = f"<script>window.__STATIC_DASHBOARD_DATA__ = {json.dumps(data, ensure_ascii=False)};</script>"
    if "<!--STATIC_DATA_PLACEHOLDER-->" in template:
        rendered = template.replace("<!--STATIC_DATA_PLACEHOLDER-->", injected, 1)
    else:
        rendered = template.replace("</head>", f"{injected}\n</head>", 1)
    out_path.write_text(rendered, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("overleaf_presence.db"), help="Path to SQLite DB")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--export", type=Path, default=None, help="Export standalone HTML snapshot instead of serving")
    parser.add_argument("--range", default="all", choices=list(RANGE_DELTAS.keys()), help="Time range for --export")
    parser.add_argument("--managed", action="store_true", help="Enable local collector and setup")
    args = parser.parse_args()

    html_path = Path(__file__).resolve().parent / "dashboard.html"
    if args.export is not None:
        export_static_html(args.db, html_path, args.export, args.range)
        print(f"Exported standalone snapshot to {args.export.resolve()}")
        return

    collector = None
    if args.managed:
        from collector import Projects
        collector = Projects(args.db)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.db, html_path, collector))
    print(f"Overleaf Presence Dashboard -> http://{args.host}:{args.port} (DB: {args.db})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
