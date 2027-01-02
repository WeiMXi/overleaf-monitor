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
import html
import json
from pathlib import Path
import sqlite3
import re
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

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


def prepare_activity_view(conn: sqlite3.Connection) -> None:
    """Classify observations before applying time, member or search filters.

    Keep raw events, lifecycle telemetry and live member counts intact. A
    snapshot establishes a baseline, not a login. A connection's identity
    survives monitor reloads, but an explicit disconnect ends its cursor state.
    """
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("BEGIN")
    conn.execute("CREATE TEMP TABLE ignored_activity (id INTEGER PRIMARY KEY)")

    def ignored_ids():
        online = set()
        positions = {}
        rows = conn.execute("""
            SELECT id, project_url, client_id, kind, event, online, file, line, col
            FROM events WHERE kind IN ('presence', 'cursor') ORDER BY id
        """)
        for uid, project, client, kind, event, state, file, line, col in rows:
            name = (event or "").lower()
            snapshot = name in ("getconnectedusers", "clienttracking.getconnectedusers")
            ignore = snapshot
            if client:
                key = (project, client)
                if kind == "presence":
                    if state == 0:
                        online.discard(key)
                        positions.pop(key, None)
                    elif state == 1 or snapshot:
                        ignore |= key in online and name == "clienttracking.clientupdated"
                        online.add(key)
                elif line is not None and col is not None:
                    position = (file, line, col)
                    ignore |= name == "clienttracking.clientupdated" and positions.get(key) == position
                    positions[key] = position
            if ignore:
                yield (uid,)

    conn.executemany("INSERT INTO ignored_activity VALUES (?)", ignored_ids())
    conn.execute("""
        CREATE TEMP VIEW activity_events AS
        SELECT * FROM main.events WHERE id NOT IN (SELECT id FROM ignored_activity)
    """)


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
        prepare_activity_view(conn)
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
            FROM activity_events e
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
                FROM activity_events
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
            FROM activity_events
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

        last_activity = dict(conn.execute("""
            SELECT member_id, MAX(timestamp) FROM activity_events
            WHERE kind IN ('presence', 'cursor') AND member_id IS NOT NULL GROUP BY member_id
        """))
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
            m["last_activity"] = last_activity.get(m["member_id"])
            m["event_count"] = int(st.get("event_count") or 0)
            m["cursor_count"] = int(st.get("cursor_count") or 0)
            m["active_minutes"] = int(st.get("active_minutes") or 0)
            m["top_file"] = member_top_files.get(m["member_id"])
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
                FROM activity_events e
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
                FROM activity_events e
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
                FROM activity_events e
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


def _canonical_member_key(m: dict[str, Any]) -> str:
    email = str(m.get("email") or "").strip().lower()
    if email and "@" in email:
        return "email:" + email
    name = str(m.get("display_name") or "").strip().lower()
    if name:
        return "name:" + name
    return "id:" + str(m.get("member_id") or "")


def query_merged_dashboard_data(
    named_dbs: list[tuple[str, Path]],
    range_key: str = "24h",
    member_filter: str | None = None,
    kind_filter: str | None = None,
    search_query: str | None = None,
    limit: int = 150,
) -> dict[str, Any]:
    """Merge telemetry and contribution stats across multiple project SQLite databases."""
    if not named_dbs:
        return query_dashboard_data(Path("__nonexistent__.db"), range_key=range_key)
    if len(named_dbs) == 1:
        return query_dashboard_data(
            named_dbs[0][1],
            range_key=range_key,
            member_filter=member_filter,
            kind_filter=kind_filter,
            search_query=search_query,
            limit=limit,
        )

    # First pass: merge member directory across all selected DBs to map canonical key -> per-DB member_ids
    per_db_full: list[tuple[str, Path, dict[str, Any]]] = []
    merged_members: dict[str, dict[str, Any]] = {}
    canonical_to_ids: dict[str, set[str]] = {}

    for label, dbp in named_dbs:
        d = query_dashboard_data(dbp, range_key=range_key, limit=limit)
        per_db_full.append((label, dbp, d))
        for m in d.get("members") or []:
            ck = _canonical_member_key(m)
            canonical_to_ids.setdefault(ck, set()).add(str(m.get("member_id") or ""))
            cur = merged_members.get(ck)
            if cur is None:
                cur = dict(m)
                cur["member_id"] = ck
                merged_members[ck] = cur
            else:
                cur["event_count"] = int(cur.get("event_count") or 0) + int(m.get("event_count") or 0)
                cur["cursor_count"] = int(cur.get("cursor_count") or 0) + int(m.get("cursor_count") or 0)
                cur["active_minutes"] = int(cur.get("active_minutes") or 0) + int(m.get("active_minutes") or 0)
                cur["active_clients"] = int(cur.get("active_clients") or 0) + int(m.get("active_clients") or 0)
                cur["is_online"] = bool(cur.get("is_online") or m.get("is_online"))
                if m.get("first_seen") and (not cur.get("first_seen") or m["first_seen"] < cur["first_seen"]):
                    cur["first_seen"] = m["first_seen"]
                if m.get("last_seen") and (not cur.get("last_seen") or m["last_seen"] > cur["last_seen"]):
                    cur["last_seen"] = m["last_seen"]
                    if m.get("last_file"):
                        cur["last_file"] = m["last_file"]
                        cur["last_line"] = m.get("last_line")
                        cur["last_column"] = m.get("last_column")
                if not cur.get("display_name") and m.get("display_name"):
                    cur["display_name"] = m["display_name"]
                if not cur.get("email") and m.get("email"):
                    cur["email"] = m["email"]

    # If filtering by canonical member key, re-query per DB for matching member_ids
    filter_ids = canonical_to_ids.get(member_filter, set()) if member_filter else None

    total_events_all = 0
    first_ts: str | None = None
    last_ts: str | None = None
    presence_events = 0
    cursor_events = 0
    files_agg: dict[str, dict[str, Any]] = {}
    timestamps: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []

    # Contribution aggregation
    author_agg: dict[str, dict[str, Any]] = {}
    cfile_agg: dict[str, dict[str, Any]] = {}
    cfile_owners: dict[str, dict[str, float]] = {}
    recent_commits: list[dict[str, Any]] = []
    total_commits_synced = 0
    last_synced_at: str | None = None

    for label, dbp, d_unfiltered in per_db_full:
        meta = d_unfiltered.get("meta") or {}
        total_events_all += int(meta.get("total_events") or 0)
        if meta.get("first_event_ts") and (not first_ts or meta["first_event_ts"] < first_ts):
            first_ts = meta["first_event_ts"]
        if meta.get("last_event_ts") and (not last_ts or meta["last_event_ts"] > last_ts):
            last_ts = meta["last_event_ts"]

        # Select matching per-DB data (either unfiltered or filtered by member_id(s) in this DB)
        sub_datasets: list[dict[str, Any]] = []
        if filter_ids is not None:
            db_member_ids = {str(m.get("member_id") or "") for m in (d_unfiltered.get("members") or [])}
            matched = db_member_ids & filter_ids
            for mid in matched:
                sub_datasets.append(
                    query_dashboard_data(
                        dbp,
                        range_key=range_key,
                        member_filter=mid,
                        kind_filter=kind_filter,
                        search_query=search_query,
                        limit=limit,
                    )
                )
        elif kind_filter and kind_filter != "all" or search_query:
            sub_datasets.append(
                query_dashboard_data(
                    dbp,
                    range_key=range_key,
                    kind_filter=kind_filter,
                    search_query=search_query,
                    limit=limit,
                )
            )
        else:
            sub_datasets.append(d_unfiltered)

        for d in sub_datasets:
            kpis = d.get("kpis") or {}
            presence_events += int(kpis.get("presence_events") or 0)
            cursor_events += int(kpis.get("cursor_events") or 0)
            timestamps.extend(d.get("activity_timestamps") or [])
            for f in d.get("files") or []:
                fn = f["file"]
                cur_f = files_agg.get(fn)
                if cur_f is None:
                    files_agg[fn] = dict(f)
                else:
                    cur_f["count"] = int(cur_f.get("count") or 0) + int(f.get("count") or 0)
                    cur_f["unique_members"] = max(int(cur_f.get("unique_members") or 0), int(f.get("unique_members") or 0))
                    if f.get("min_line") is not None:
                        cur_f["min_line"] = f["min_line"] if cur_f.get("min_line") is None else min(cur_f["min_line"], f["min_line"])
                    if f.get("max_line") is not None:
                        cur_f["max_line"] = f["max_line"] if cur_f.get("max_line") is None else max(cur_f["max_line"], f["max_line"])
                    if f.get("last_seen") and (not cur_f.get("last_seen") or f["last_seen"] > cur_f["last_seen"]):
                        cur_f["last_seen"] = f["last_seen"]
            for ev in d.get("events") or []:
                ev_copy = dict(ev)
                ev_copy["source"] = f"{label} · {ev.get('source', '')}"
                events.append(ev_copy)

        # Merge contributions from unfiltered project summary
        contrib = d_unfiltered.get("contributions") or {}
        lr = contrib.get("last_run")
        if lr:
            total_commits_synced += int(lr.get("commits_synced") or 0)
            if lr.get("synced_at") and (not last_synced_at or lr["synced_at"] > last_synced_at):
                last_synced_at = lr["synced_at"]
        for a in contrib.get("authors") or []:
            akey = (str(a.get("author_email") or "").strip().lower()
                    or str(a.get("author_name") or "").strip().lower()
                    or str(a.get("author_key") or ""))
            cur_a = author_agg.get(akey)
            if cur_a is None:
                author_agg[akey] = dict(a, author_key=akey)
            else:
                cur_a["commits"] += int(a.get("commits") or 0)
                cur_a["lines_added"] += int(a.get("lines_added") or 0)
                cur_a["lines_deleted"] += int(a.get("lines_deleted") or 0)
                cur_a["net_lines"] = cur_a["lines_added"] - cur_a["lines_deleted"]
                cur_a["chars_added"] += int(a.get("chars_added") or 0)
                cur_a["chars_deleted"] += int(a.get("chars_deleted") or 0)
                cur_a["surviving_lines"] = int(cur_a.get("surviving_lines") or 0) + int(a.get("surviving_lines") or 0)
                cur_a["active_days"] = int(cur_a.get("active_days") or 0) + int(a.get("active_days") or 0)
                cur_a["files_touched"] = max(int(cur_a.get("files_touched") or 0), int(a.get("files_touched") or 0))
                if a.get("first_commit") and (not cur_a.get("first_commit") or a["first_commit"] < cur_a["first_commit"]):
                    cur_a["first_commit"] = a["first_commit"]
                if a.get("last_commit") and (not cur_a.get("last_commit") or a["last_commit"] > cur_a["last_commit"]):
                    cur_a["last_commit"] = a["last_commit"]
        for cf in contrib.get("files") or []:
            fn = cf["file"]
            weight = int(cf.get("added") or 0) + int(cf.get("deleted") or 0) or int(cf.get("commits") or 1)
            cur_cf = cfile_agg.setdefault(fn, {"file": fn, "added": 0, "deleted": 0, "commits": 0})
            cur_cf["added"] += int(cf.get("added") or 0)
            cur_cf["deleted"] += int(cf.get("deleted") or 0)
            cur_cf["commits"] += int(cf.get("commits") or 0)
            owners_map = cfile_owners.setdefault(fn, {})
            for o in cf.get("owners") or []:
                owners_map[o["name"]] = owners_map.get(o["name"], 0.0) + weight * (float(o.get("pct") or 0.0) / 100.0)
        for rc in contrib.get("recent_commits") or []:
            rc_copy = dict(rc)
            rc_copy["message"] = f"[{label}] {rc.get('message') or ''}"
            recent_commits.append(rc_copy)

    # Finalize sorted lists & recompute contribution shares
    members_list = sorted(
        merged_members.values(),
        key=lambda m: (bool(m.get("is_online")), str(m.get("last_seen") or "")),
        reverse=True,
    )
    online_members = sum(1 for m in members_list if m.get("is_online"))
    active_tabs = sum(max(1, int(m.get("active_clients") or 0)) for m in members_list if m.get("is_online"))
    files_list = sorted(files_agg.values(), key=lambda f: int(f.get("count") or 0), reverse=True)[:15]
    timestamps.sort(key=lambda x: str(x.get("ts") or ""), reverse=True)
    timestamps = timestamps[:8000]
    events.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)
    events = events[: max(1, min(limit, 500))]
    recent_commits.sort(key=lambda x: str(x.get("timestamp") or ""), reverse=True)
    recent_commits = recent_commits[:80]

    total_line_churn = sum(a["lines_added"] + a["lines_deleted"] for a in author_agg.values())
    total_char_churn = sum(a["chars_added"] + a["chars_deleted"] for a in author_agg.values())
    total_commits = sum(a["commits"] for a in author_agg.values())
    total_surviving = sum(int(a.get("surviving_lines") or 0) for a in author_agg.values())
    authors_out = []
    for a in author_agg.values():
        lc = a["lines_added"] + a["lines_deleted"]
        cc = a["chars_added"] + a["chars_deleted"]
        ls = (lc / total_line_churn) if total_line_churn > 0 else 0.0
        cs = (cc / total_char_churn) if total_char_churn > 0 else ls
        cms = (a["commits"] / total_commits) if total_commits > 0 else 0.0
        a["contribution_pct"] = round((0.5 * ls + 0.3 * cs + 0.2 * cms) * 100.0, 1)
        a["surviving_pct"] = round((a["surviving_lines"] / total_surviving) * 100.0, 1) if total_surviving > 0 else None
        authors_out.append(a)
    authors_out.sort(key=lambda x: (x["contribution_pct"], x["lines_added"], x["commits"]), reverse=True)

    cfiles_out = []
    for fn, tot in sorted(
        cfile_agg.items(), key=lambda kv: kv[1]["added"] + kv[1]["deleted"] + kv[1]["commits"], reverse=True
    )[:20]:
        omap = cfile_owners.get(fn, {})
        osorted = sorted(omap.items(), key=lambda kv: kv[1], reverse=True)
        ototal = sum(v for _, v in osorted) or 1.0
        cfiles_out.append(
            {
                **tot,
                "owners": [{"name": n, "pct": round((v / ototal) * 100.0, 1)} for n, v in osorted[:5]],
            }
        )

    labels_joined = " + ".join(lbl for lbl, _ in named_dbs)
    return {
        "meta": {
            "db_path": f"merged ({len(named_dbs)} projects)",
            "exists": True,
            "generated_at": utc_now(),
            "range": range_key,
            "project_url": None,
            "merged_projects": [lbl for lbl, _ in named_dbs],
            "total_events": total_events_all,
            "first_event_ts": first_ts,
            "last_event_ts": last_ts,
            "monitor_state": "connected",
            "last_lifecycle": None,
        },
        "kpis": {
            "online_members": online_members,
            "active_tabs": active_tabs,
            "total_members": len(members_list),
            "presence_events": presence_events,
            "cursor_events": cursor_events,
            "top_file": files_list[0]["file"] if files_list else None,
        },
        "members": members_list,
        "files": files_list,
        "activity_timestamps": timestamps,
        "events": events,
        "contributions": {
            "authors": authors_out,
            "files": cfiles_out,
            "recent_commits": recent_commits,
            "last_run": {
                "source": "merged",
                "synced_at": last_synced_at or utc_now(),
                "commits_synced": total_commits_synced,
                "note": f"合并统计：{labels_joined}",
            } if authors_out else None,
        },
    }


def project_counts(db, range_key):
    conn = open_db_readonly(db)
    try:
        prepare_activity_view(conn)
        cutoff = cutoff_for_range(range_key) or ""
        row = conn.execute("""
            SELECT (SELECT COUNT(*) FROM members WHERE is_online = 1) AS online,
                   (SELECT COUNT(*) FROM activity_events WHERE kind IN ('presence', 'cursor')
                    AND timestamp >= ?) AS activity
        """, (cutoff,)).fetchone()
        return dict(row)
    finally:
        conn.close()


def make_handler(db_path: Path, html_path: Path, collector=None, scheduler=None, auth=None, workspaces=None):
    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_bytes(
            self,
            body: bytes,
            content_type: str,
            status: int = HTTPStatus.OK,
            extra_headers: list[tuple[str, str]] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in extra_headers or []:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _redirect(self, location: str, extra_headers: list[tuple[str, str]] | None = None) -> None:
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", location)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            for k, v in extra_headers or []:
                self.send_header(k, v)
            self.end_headers()

        def local_host(self):
            return re.fullmatch(r"(?:localhost|127\.0\.0\.1)(?::[0-9]+)?", self.headers.get("Host", ""))

        def _is_https(self) -> bool:
            if auth and auth.cfg.public_base_url.startswith("https://"):
                return True
            return (self.headers.get("X-Forwarded-Proto") or "").lower() == "https"

        def _valid_post_origin(self) -> bool:
            origin = self.headers.get("Origin", "")
            host = self.headers.get("Host", "")
            if not auth:
                return bool(self.local_host() and origin == "http://" + host)
            allowed = {f"http://{host}", f"https://{host}"}
            if auth.cfg.public_base_url:
                allowed.add(auth.cfg.public_base_url)
            return origin in allowed

        def _require_user(self, is_api: bool = False) -> dict[str, Any] | None:
            if not auth:
                return None
            user = auth.verify_cookie_header(self.headers.get("Cookie"))
            if user:
                return user
            if is_api:
                self._send_bytes(
                    json.dumps({"error": "Authentication required", "message": "请先登录"}).encode("utf-8"),
                    "application/json; charset=utf-8",
                    HTTPStatus.UNAUTHORIZED,
                )
            else:
                self._redirect("/auth/login?next=" + quote(self.path, safe="/?=&"))
            return None

        def _resolve_context(self, user: dict[str, Any] | None):
            if auth and workspaces and user:
                wid = user["workspace_id"]
                return (
                    workspaces.user_db_path(wid),
                    workspaces.collector_for(wid),
                    workspaces.scheduler_for(wid),
                )
            return db_path, collector, scheduler

        def _parse_shared_key(self, key: str) -> tuple[str, str] | None:
            m = re.fullmatch(r"shared:([a-f0-9]{24}):(main|[a-f0-9]{24})", key)
            return (m[1], m[2]) if m else None

        def _shared_project_cards(self, user: dict[str, Any], range_key: str) -> list[dict[str, Any]]:
            if not auth or not workspaces or not user:
                return []
            cards: list[dict[str, Any]] = []
            for item in auth.users.list_shared_with_user(user["sub"]):
                owid = item["owner_workspace_id"]
                okey = item["project_key"]
                sid = f"shared:{owid}:{okey}"
                owner_name = item["owner_display_name"] or item["owner_username"]
                ocol = workspaces.collector_for(owid)
                if ocol is not None:
                    if okey not in ocol.items:
                        continue
                    c = ocol.items[okey]
                    pub = c.public()
                    card = dict(
                        id=sid,
                        name=c.name or c.detected_name,
                        alias=c.name,
                        shared=True,
                        owner_name=owner_name,
                        owner_username=item["owner_username"],
                        **pub,
                    )
                    target_db = c.db
                else:
                    if okey != "main":
                        continue
                    target_db = workspaces.user_db_path(owid)
                    card = dict(
                        id=sid,
                        name=f"{owner_name} 的项目",
                        alias="",
                        url="",
                        configured=target_db.exists(),
                        status="共享只读",
                        history="",
                        paused=False,
                        syncing=False,
                        sync={"next_at": None, "log": []},
                        shared=True,
                        owner_name=owner_name,
                        owner_username=item["owner_username"],
                    )
                try:
                    if target_db.exists():
                        card.update(project_counts(target_db, range_key))
                    else:
                        card.update(online=0, activity=0)
                except sqlite3.Error:
                    card.update(online=None, activity=None)
                cards.append(card)
            return cards

        def do_POST(self):
            if self.path not in ("/api/setup", "/api/notifications", "/api/admin/users", "/api/shares"):
                return self.send_error(404)
            if not self._valid_post_origin() or self.headers.get_content_type() != "application/json":
                return self.send_error(403)
            user = self._require_user(is_api=True)
            if auth and not user:
                return
            req_db, req_collector, req_scheduler = self._resolve_context(user)

            if self.path == "/api/shares" and (not auth or not user):
                return self.send_error(404)
            if self.path == "/api/setup" and not req_collector:
                return self.send_error(404)
            if self.path == "/api/notifications" and not req_scheduler:
                return self.send_error(404)
            if self.path == "/api/admin/users":
                if not auth or not user or user.get("role") != "admin":
                    return self._send_bytes(
                        json.dumps({"message": "需要管理员权限"}, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8",
                        HTTPStatus.FORBIDDEN,
                    )

            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 65536:
                    return self.send_error(413)
                data = json.loads(self.rfile.read(size))
            except ValueError:
                return self.send_error(400)
            if not isinstance(data, dict):
                return self.send_error(400)

            if self.path == "/api/shares":
                proj_key = str(data.get("project") or "main")
                if self._parse_shared_key(proj_key):
                    return self._send_bytes(
                        json.dumps({"message": "不能二次共享他人分享给你的项目"}, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8",
                        HTTPStatus.FORBIDDEN,
                    )
                if req_collector is not None and proj_key not in req_collector.items:
                    return self._send_bytes(
                        json.dumps({"message": "项目不存在"}, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8",
                        HTTPStatus.NOT_FOUND,
                    )
                if req_collector is None and proj_key != "main":
                    return self._send_bytes(
                        json.dumps({"message": "项目不存在"}, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8",
                        HTTPStatus.NOT_FOUND,
                    )
                action = data.get("action")
                if action == "add":
                    target = str(data.get("target") or "").strip()
                    viewer, err = auth.users.share_project(user["sub"], proj_key, target)
                    if err:
                        return self._send_bytes(
                            json.dumps({"message": err}, ensure_ascii=False).encode("utf-8"),
                            "application/json; charset=utf-8",
                            HTTPStatus.BAD_REQUEST,
                        )
                    viewers = auth.users.list_project_viewers(user["sub"], proj_key)
                    return self._send_bytes(
                        json.dumps(
                            {
                                "message": f"已将项目共享给 {viewer['display_name']} ({viewer['username']})",
                                "viewers": viewers,
                            },
                            ensure_ascii=False,
                        ).encode("utf-8"),
                        "application/json; charset=utf-8",
                    )
                if action == "remove":
                    viewer_sub = str(data.get("viewer_sub") or "").strip()
                    ok, msg = auth.users.unshare_project(user["sub"], proj_key, viewer_sub)
                    viewers = auth.users.list_project_viewers(user["sub"], proj_key)
                    return self._send_bytes(
                        json.dumps({"message": msg, "viewers": viewers}, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8",
                        HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                    )
                return self._send_bytes(
                    json.dumps({"message": "未知操作"}, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                    HTTPStatus.BAD_REQUEST,
                )

            if self.path == "/api/admin/users":
                action = data.get("action")
                target_sub = str(data.get("sub") or "")
                if action == "update":
                    updated, err = auth.users.update_user(
                        target_sub,
                        actor_sub=user["sub"],
                        role=data.get("role"),
                        enabled=data.get("enabled"),
                        max_projects=data.get("max_projects"),
                    )
                    if err:
                        return self._send_bytes(
                            json.dumps({"message": err}, ensure_ascii=False).encode("utf-8"),
                            "application/json; charset=utf-8",
                            HTTPStatus.BAD_REQUEST,
                        )
                    users_list = auth.users.list_all()
                    for u in users_list:
                        u["project_count"] = workspaces.project_count(u["workspace_id"]) if workspaces else 0
                    return self._send_bytes(
                        json.dumps({"message": "用户信息已更新", "users": users_list}, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8",
                    )
                if action == "update_settings":
                    val, err = auth.users.set_sync_interval_minutes(data.get("sync_interval_minutes"))
                    if err:
                        return self._send_bytes(
                            json.dumps({"message": err}, ensure_ascii=False).encode("utf-8"),
                            "application/json; charset=utf-8",
                            HTTPStatus.BAD_REQUEST,
                        )
                    if workspaces is not None:
                        workspaces.reschedule_all_syncs()
                    return self._send_bytes(
                        json.dumps(
                            {
                                "message": f"历史同步间隔已更新为每 {val} 分钟（已即时生效）",
                                "settings": {"sync_interval_minutes": val},
                            },
                            ensure_ascii=False,
                        ).encode("utf-8"),
                        "application/json; charset=utf-8",
                    )
                if action == "delete":
                    ok, msg = auth.users.delete_user(target_sub, actor_sub=user["sub"])
                    users_list = auth.users.list_all()
                    for u in users_list:
                        u["project_count"] = workspaces.project_count(u["workspace_id"]) if workspaces else 0
                    return self._send_bytes(
                        json.dumps({"message": msg, "users": users_list}, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8",
                        HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                    )
                return self._send_bytes(
                    json.dumps({"message": "未知操作"}, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                    HTTPStatus.BAD_REQUEST,
                )

            if self.path == "/api/notifications":
                action = data.get("action")
                cfg_in = data.get("config") if isinstance(data.get("config"), dict) else {}
                try:
                    if action == "save":
                        state = req_scheduler.update_config(cfg_in)
                        return self._send_bytes(
                            json.dumps({"message": "定时汇报配置已保存", "state": state}, ensure_ascii=False).encode("utf-8"),
                            "application/json; charset=utf-8",
                        )
                    if action in ("test_telegram", "test_smtp"):
                        ch = "telegram" if action == "test_telegram" else "smtp"
                        ok, msg = req_scheduler.test_channel(ch, cfg_in)
                        return self._send_bytes(
                            json.dumps({"message": msg, "state": req_scheduler.public_state()}, ensure_ascii=False).encode("utf-8"),
                            "application/json; charset=utf-8",
                            HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                        )
                    if action == "send_now":
                        ok, msg = req_scheduler.send_now(cfg_override=cfg_in, respect_idle=False)
                        return self._send_bytes(
                            json.dumps({"message": msg, "state": req_scheduler.public_state()}, ensure_ascii=False).encode("utf-8"),
                            "application/json; charset=utf-8",
                            HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST,
                        )
                    if action == "preview":
                        prev = req_scheduler.preview(cfg_in)
                        return self._send_bytes(
                            json.dumps({"message": "已生成汇报预览", "preview": prev, "state": req_scheduler.public_state()}, ensure_ascii=False).encode("utf-8"),
                            "application/json; charset=utf-8",
                        )
                    return self._send_bytes(
                        json.dumps({"message": "未知操作"}, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8",
                        HTTPStatus.BAD_REQUEST,
                    )
                except ValueError as exc:
                    return self._send_bytes(
                        json.dumps({"message": str(exc)}, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8",
                        HTTPStatus.BAD_REQUEST,
                    )

            # Block setup mutations on shared read-only projects
            if str(data.get("project", "")).startswith("shared:"):
                return self._send_bytes(
                    json.dumps({"message": "共享项目为只读，无法修改配置或登录态"}, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                    HTTPStatus.FORBIDDEN,
                )

            # Quota check for multi-user mode when adding a new project
            if auth and user and data.get("action") == "start" and data.get("project") == "new":
                cur_count = sum(1 for c in req_collector.items.values() if c.project)
                if cur_count >= int(user.get("max_projects", 5)):
                    return self._send_bytes(
                        json.dumps({"message": f"已达到项目配额上限（{user['max_projects']} 个），请联系管理员调整"}).encode("utf-8"),
                        "application/json; charset=utf-8",
                        HTTPStatus.FORBIDDEN,
                    )

            if data.get("action") in ("open", "finish", "cancel", "paste_login"):
                from login_bridge import login_action
                code, result = login_action(req_collector, data)
                return self._send_bytes(json.dumps(result).encode(), "application/json", code)
            code, message, key = req_collector.update(data)
            self._send_bytes(json.dumps({"message": message, "project": key}).encode(), "application/json", code)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)

            if parsed.path == "/healthz":
                return self._send_bytes(b'{"status":"ok"}', "application/json")
            if parsed.path in ("/assets/logo.svg", "/favicon.ico"):
                logo_file = html_path.with_name("assets") / "logo.svg"
                if logo_file.is_file():
                    return self._send_bytes(logo_file.read_bytes(), "image/svg+xml; charset=utf-8")
                return self.send_error(404)

            # Keycloak OIDC auth endpoints
            if auth and parsed.path == "/auth/login":
                nxt = qs.get("next", ["/"])[0]
                url = auth.start_login(self.headers.get("Host", "127.0.0.1"), self.headers.get("X-Forwarded-Proto"), nxt)
                return self._redirect(url)
            if auth and parsed.path == "/auth/callback":
                code = qs.get("code", [""])[0]
                state = qs.get("state", [""])[0]
                err_param = qs.get("error_description", qs.get("error", [""]))[0]
                if err_param or not code or not state:
                    msg = html.escape(err_param or "Keycloak 授权取消或参数缺失")
                    body = f"<!doctype html><meta charset=utf-8><body style='background:#0b1020;color:#e2e8f0;font-family:sans-serif;padding:40px'><h2>登录失败</h2><p>{msg}</p><a href='/auth/login' style='color:#38bdf8'>重新登录</a></body>".encode("utf-8")
                    return self._send_bytes(body, "text/html; charset=utf-8", HTTPStatus.FORBIDDEN)
                user, err, nxt = auth.finish_login(code, state)
                if err or not user:
                    err_html = html.escape(err or "未知错误")
                    body = f"<!doctype html><meta charset=utf-8><body style='background:#0b1020;color:#e2e8f0;font-family:sans-serif;padding:40px'><h2>无法登录</h2><p>{err_html}</p><a href='/auth/login' style='color:#38bdf8'>重试</a></body>".encode("utf-8")
                    return self._send_bytes(body, "text/html; charset=utf-8", HTTPStatus.FORBIDDEN)
                cookie = auth.cookie_header_value(auth.sign_session(user["sub"]), secure=self._is_https())
                return self._redirect(nxt or "/", extra_headers=[("Set-Cookie", cookie)])
            if auth and parsed.path == "/auth/logout":
                clear = auth.cookie_header_value("", secure=self._is_https(), max_age=0)
                target = auth.logout_url(self.headers.get("Host", "127.0.0.1"), self.headers.get("X-Forwarded-Proto"))
                return self._redirect(target, extra_headers=[("Set-Cookie", clear)])

            if not auth and collector and not self.local_host():
                return self.send_error(403)

            if parsed.path == "/api/me":
                if not auth:
                    return self._send_bytes(b'{"auth_enabled":false}', "application/json")
                user = auth.verify_cookie_header(self.headers.get("Cookie"))
                if not user:
                    return self._send_bytes(b'{"auth_enabled":true,"user":null}', "application/json", HTTPStatus.UNAUTHORIZED)
                return self._send_bytes(
                    json.dumps({"auth_enabled": True, "user": user}, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                )

            is_api = parsed.path.startswith("/api/")
            user = self._require_user(is_api=is_api)
            if auth and not user:
                return

            if auth and parsed.path == "/admin/users":
                if user.get("role") != "admin":
                    return self._send_bytes(b"Forbidden: admin role required", "text/plain", HTTPStatus.FORBIDDEN)
                return self._send_bytes(html_path.with_name("users.html").read_bytes(), "text/html; charset=utf-8")

            if auth and parsed.path == "/api/admin/users":
                if user.get("role") != "admin":
                    return self._send_bytes(
                        json.dumps({"message": "需要管理员权限"}, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8",
                        HTTPStatus.FORBIDDEN,
                    )
                users_list = auth.users.list_all()
                for u in users_list:
                    u["project_count"] = workspaces.project_count(u["workspace_id"]) if workspaces else 0
                return self._send_bytes(
                    json.dumps(
                        {
                            "current_sub": user["sub"],
                            "users": users_list,
                            "settings": {"sync_interval_minutes": auth.users.get_sync_interval_minutes()},
                        },
                        ensure_ascii=False,
                    ).encode("utf-8"),
                    "application/json; charset=utf-8",
                )

            req_db, req_collector, req_scheduler = self._resolve_context(user)
            key = qs.get("project", ["main"])[0]
            shared_ref = self._parse_shared_key(key) if auth and user else None

            if auth and user and parsed.path == "/api/shares":
                if shared_ref:
                    return self._send_bytes(
                        json.dumps({"message": "共享项目不支持管理共享列表"}, ensure_ascii=False).encode("utf-8"),
                        "application/json; charset=utf-8",
                        HTTPStatus.FORBIDDEN,
                    )
                if req_collector is not None and key not in req_collector.items:
                    return self._send_bytes(b'{"error":"Unknown project"}', "application/json", 404)
                viewers = auth.users.list_project_viewers(user["sub"], key)
                return self._send_bytes(
                    json.dumps({"project": key, "viewers": viewers}, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                )

            if req_collector and parsed.path.startswith("/novnc/"):
                from login_bridge import serve_script
                return serve_script(self, parsed.path)
            if req_collector and parsed.path.startswith("/display/"):
                from login_bridge import display
                return display(self, parsed.path)
            if req_scheduler and parsed.path == "/notifications":
                return self._send_bytes(html_path.with_name("notifications.html").read_bytes(), "text/html; charset=utf-8")
            if req_scheduler and parsed.path == "/api/notifications":
                return self._send_bytes(
                    json.dumps(req_scheduler.public_state(), ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                )
            if req_collector and parsed.path == "/setup":
                if shared_ref:
                    return self._send_bytes(b"Forbidden: shared project is read-only", "text/plain", HTTPStatus.FORBIDDEN)
                return self._send_bytes(html_path.with_name("setup.html").read_bytes(), "text/html; charset=utf-8")
            if req_collector and not shared_ref and key not in req_collector.items:
                return self._send_bytes(b'{"error":"Unknown project"}', "application/json", 404)
            if req_collector and parsed.path == "/api/setup":
                if shared_ref:
                    return self._send_bytes(
                        json.dumps({"error": "共享项目为只读"}).encode("utf-8"),
                        "application/json; charset=utf-8",
                        HTTPStatus.FORBIDDEN,
                    )
                return self._send_bytes(json.dumps(req_collector.public(key)).encode(), "application/json")
            if parsed.path in ("/", "/index.html", "/dashboard.html"):
                if not html_path.exists():
                    self._send_bytes(b"dashboard.html not found", "text/plain", HTTPStatus.NOT_FOUND)
                    return
                body = html_path.read_bytes()
                if req_collector:
                    body = body.replace(b"<body>", b"<body data-managed>")
                self._send_bytes(body, "text/html; charset=utf-8")
                return

            if parsed.path == "/api/dashboard":
                range_key = qs.get("range", ["24h"])[0]
                member = qs.get("member", [""])[0] or None
                kind = qs.get("kind", ["all"])[0] or "all"
                search = qs.get("q", [""])[0] or None
                merge_raw = qs.get("projects", [""])[0].strip()
                try:
                    limit = int(qs.get("limit", ["150"])[0])
                except ValueError:
                    limit = 150
                try:
                    if merge_raw:
                        shared_cards = self._shared_project_cards(user, range_key) if (auth and user) else []
                        all_targets: list[tuple[str, str, Path]] = []
                        if req_collector is not None:
                            for pid_k, c in req_collector.items.copy().items():
                                lbl = c.name or c.detected_name or (c.project[-8:] if c.project else pid_k)
                                all_targets.append((pid_k, lbl, c.db))
                        else:
                            all_targets.append(("main", req_db.stem, req_db))
                        for sc in shared_cards:
                            sref = self._parse_shared_key(sc["id"])
                            if not sref:
                                continue
                            owid, okey = sref
                            ocol = workspaces.collector_for(owid)
                            sdb = ocol.items[okey].db if (ocol is not None and okey in ocol.items) else workspaces.user_db_path(owid)
                            all_targets.append((sc["id"], sc.get("name") or sc["id"], sdb))

                        if merge_raw == "all":
                            selected_ids = [t[0] for t in all_targets]
                        else:
                            req_ids = [x.strip() for x in merge_raw.split(",") if x.strip()]
                            allowed_map = {t[0]: t for t in all_targets}
                            selected_ids = [x for x in req_ids if x in allowed_map]
                            if not selected_ids:
                                return self._send_bytes(
                                    json.dumps({"error": "未选择有效的可访问项目"}, ensure_ascii=False).encode("utf-8"),
                                    "application/json; charset=utf-8",
                                    HTTPStatus.BAD_REQUEST,
                                )
                        selected_map = {t[0]: (t[1], t[2]) for t in all_targets}
                        named_dbs = [selected_map[sid] for sid in selected_ids]
                        payload = query_merged_dashboard_data(
                            named_dbs,
                            range_key=range_key,
                            member_filter=member,
                            kind_filter=kind,
                            search_query=search,
                            limit=limit,
                        )
                        if req_collector:
                            own_overview = req_collector.public("main")
                            own_projects = []
                            for item in own_overview["projects"]:
                                item["shared"] = False
                                try:
                                    item.update(project_counts(req_collector.items[item["id"]].db, range_key))
                                except sqlite3.Error:
                                    item.update(activity=None, online=None)
                                own_projects.append(item)
                            payload["overview"] = dict(
                                id="merged",
                                name=f"合并视图（{len(selected_ids)} 个项目）",
                                url="",
                                configured=True,
                                status=f"已合并 {len(selected_ids)} 个项目",
                                history="按成员邮箱/姓名自动归并",
                                paused=False,
                                syncing=False,
                                sync={"next_at": None, "log": []},
                                is_shared=True,
                                is_merged=True,
                                merged_ids=selected_ids,
                                owner_name="",
                                projects=own_projects + shared_cards,
                            )
                        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                        self._send_bytes(data, "application/json; charset=utf-8")
                        return

                    share_meta = None
                    if shared_ref:
                        owid, okey = shared_ref
                        share_meta = auth.users.resolve_shared_access(user["sub"], owid, okey)
                        if not share_meta:
                            return self._send_bytes(
                                json.dumps({"error": "无权查看该共享项目"}, ensure_ascii=False).encode("utf-8"),
                                "application/json; charset=utf-8",
                                HTTPStatus.FORBIDDEN,
                            )
                        ocol = workspaces.collector_for(owid)
                        if ocol is not None:
                            if okey not in ocol.items:
                                return self._send_bytes(b'{"error":"Shared project not found"}', "application/json", 404)
                            target_db = ocol.items[okey].db
                        else:
                            if okey != "main":
                                return self._send_bytes(b'{"error":"Shared project not found"}', "application/json", 404)
                            target_db = workspaces.user_db_path(owid)
                    else:
                        target_db = req_collector.items[key].db if req_collector else req_db

                    payload = query_dashboard_data(
                        target_db,
                        range_key=range_key,
                        member_filter=member,
                        kind_filter=kind,
                        search_query=search,
                        limit=limit,
                    )
                    shared_cards = self._shared_project_cards(user, range_key) if (auth and user) else []
                    if req_collector:
                        own_overview = req_collector.public("main" if shared_ref else key)
                        own_projects = []
                        for item in own_overview["projects"]:
                            item["shared"] = False
                            if not shared_ref and item["id"] == key and not member:
                                kpis = payload["kpis"]
                                item.update(online=kpis["online_members"],
                                            activity=kpis["presence_events"] + kpis["cursor_events"])
                            else:
                                try:
                                    item.update(project_counts(req_collector.items[item["id"]].db, range_key))
                                except sqlite3.Error:
                                    item.update(activity=None, online=None)
                            own_projects.append(item)

                        if shared_ref and share_meta:
                            cur_card = next((c for c in shared_cards if c["id"] == key), None)
                            if cur_card:
                                overview = dict(**cur_card, is_shared=True, projects=own_projects + shared_cards)
                            else:
                                overview = dict(
                                    id=key,
                                    name="共享项目",
                                    url="",
                                    configured=True,
                                    status="共享只读",
                                    history="",
                                    paused=False,
                                    syncing=False,
                                    sync={"next_at": None, "log": []},
                                    is_shared=True,
                                    owner_name=share_meta["owner_display_name"],
                                    projects=own_projects + shared_cards,
                                )
                        else:
                            overview = dict(**own_overview, is_shared=False)
                            overview["projects"] = own_projects + shared_cards
                        payload["overview"] = overview
                    elif auth and user:
                        payload["share_info"] = {
                            "is_shared": bool(shared_ref),
                            "owner_name": share_meta["owner_display_name"] if share_meta else None,
                            "shared_projects": shared_cards,
                        }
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
    parser.add_argument("--merge-db", type=Path, nargs="+", default=None, help="Merge multiple SQLite DBs when using --export")
    parser.add_argument("--range", default="all", choices=list(RANGE_DELTAS.keys()), help="Time range for --export")
    parser.add_argument("--managed", action="store_true", help="Enable local collector and setup")
    args = parser.parse_args()

    html_path = Path(__file__).resolve().parent / "dashboard.html"
    if args.export is not None:
        if args.merge_db:
            template = html_path.read_text(encoding="utf-8")
            data = query_merged_dashboard_data([(p.stem, p) for p in args.merge_db], range_key=args.range, limit=300)
            injected = f"<script>window.__STATIC_DASHBOARD_DATA__ = {json.dumps(data, ensure_ascii=False)};</script>"
            rendered = template.replace("<!--STATIC_DATA_PLACEHOLDER-->", injected, 1)
            args.export.write_text(rendered, encoding="utf-8")
        else:
            export_static_html(args.db, html_path, args.export, args.range)
        print(f"Exported standalone snapshot to {args.export.resolve()}")
        return

    from auth import KeycloakAuth, KeycloakConfig, UserWorkspaces

    kc_cfg = KeycloakConfig.from_env()
    auth = KeycloakAuth(kc_cfg, args.db.parent) if kc_cfg.enabled else None
    workspaces = (
        UserWorkspaces(
            args.db.parent,
            managed=args.managed,
            sync_interval_getter=auth.users.get_sync_interval_minutes,
        )
        if auth
        else None
    )

    collector = None
    scheduler = None
    if not auth:
        if args.managed:
            from collector import Projects
            collector = Projects(args.db)

        from notifier import ReportScheduler

        def targets_provider() -> list[tuple[str, Path]]:
            if collector is not None:
                items = collector.items.copy()
                return [
                    (c.name or c.detected_name or (k if k != "main" else args.db.stem), c.db)
                    for k, c in items.items()
                    if c.db.exists()
                ]
            return [(args.db.stem, args.db)]

        notif_cfg_path = args.db.parent / ".session" / "notifications.json"
        scheduler = ReportScheduler(notif_cfg_path, targets_provider)

    server = ThreadingHTTPServer(
        (args.host, args.port),
        make_handler(args.db, html_path, collector, scheduler, auth, workspaces),
    )
    mode_tag = "Keycloak Multi-User" if auth else ("Managed" if args.managed else "Standalone")
    print(f"Overleaf Presence Dashboard [{mode_tag}] -> http://{args.host}:{args.port} (DB: {args.db})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        if scheduler is not None:
            scheduler.stop()
        if workspaces is not None:
            workspaces.stop_all()
        server.server_close()


if __name__ == "__main__":
    main()
