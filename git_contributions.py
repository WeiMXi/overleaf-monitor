#!/usr/bin/env python3
"""Download Overleaf Git or Web History revisions and quantify member contributions.

Supports two data sources:
  1. Git repository (`--source git`, `--git-url`, or `--repo-dir`):
     Clones/updates an Overleaf Git Bridge repo (`https://git.overleaf.com/<id>`)
     or any Git mirror (GitHub/GitLab/local repo), parses full `git log --numstat`,
     and runs `git blame` on current text files to compute surviving lines.
  2. Overleaf Web History API (`--source history`, automatic fallback in `--source auto`):
     Uses the authenticated Playwright profile (`~/.cache/overleaf-monitor`) to fetch
     `/project/<id>/updates` and `/project/<id>/diff`, so contribution analysis works
     even on free Overleaf accounts where Git Bridge is disabled.

Results are stored in the same SQLite database (`overleaf_presence.db`) so
`dashboard.py` / `dashboard.html` automatically display contribution leaderboards.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from typing import Any
from urllib.parse import urlencode, urlparse


TEXT_EXTS = {
    ".tex", ".bib", ".sty", ".cls", ".bst", ".md", ".txt", ".py", ".sh",
    ".r", ".c", ".cpp", ".h", ".hpp", ".json", ".yaml", ".yml", ".csv",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def extract_project_id(project_url: str | None, git_url: str | None, repo_dir: Path | None) -> str:
    for url in (project_url, git_url):
        if not url:
            continue
        m = re.search(r"/project/([0-9a-fA-F]{16,32})", url)
        if m:
            return m.group(1)
        m = re.search(r"git\.overleaf\.com/([0-9a-fA-F]{16,32})", url)
        if m:
            return m.group(1)
        parsed = urlparse(url)
        tail = Path(parsed.path).stem
        if tail:
            return tail
    if repo_dir is not None:
        return repo_dir.resolve().name
    return "default"


def init_contrib_schema(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS contrib_commits (
            commit_id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            project_id TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            author_key TEXT NOT NULL,
            author_name TEXT NOT NULL,
            author_email TEXT,
            message TEXT,
            files_changed INTEGER NOT NULL DEFAULT 0,
            lines_added INTEGER NOT NULL DEFAULT 0,
            lines_deleted INTEGER NOT NULL DEFAULT 0,
            chars_added INTEGER NOT NULL DEFAULT 0,
            chars_deleted INTEGER NOT NULL DEFAULT 0,
            files_json TEXT
        );

        CREATE TABLE IF NOT EXISTS contrib_blame (
            project_id TEXT NOT NULL,
            author_key TEXT NOT NULL,
            author_name TEXT NOT NULL,
            author_email TEXT,
            file TEXT NOT NULL,
            surviving_lines INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (project_id, author_key, file)
        );

        CREATE TABLE IF NOT EXISTS history_heads (
            project_id TEXT PRIMARY KEY, revision TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS history_done (
            project_id TEXT, revision TEXT, PRIMARY KEY(project_id, revision)
        );

        CREATE TABLE IF NOT EXISTS contrib_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            synced_at TEXT NOT NULL,
            source TEXT NOT NULL,
            project_id TEXT NOT NULL,
            repo_ref TEXT,
            commits_synced INTEGER NOT NULL DEFAULT 0,
            note TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_contrib_commits_proj_ts
            ON contrib_commits(project_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_contrib_commits_author
            ON contrib_commits(author_key);
        """
    )
    conn.commit()


def normalize_author(name: str | None, email: str | None) -> tuple[str, str, str | None]:
    clean_email = email.strip().lower() if isinstance(email, str) and "@" in email else None
    clean_name = name.strip() if isinstance(name, str) and name.strip() else None
    if not clean_name and clean_email:
        clean_name = clean_email.split("@", 1)[0]
    if not clean_name:
        clean_name = "Unknown"
    author_key = clean_email or clean_name.lower()
    return author_key, clean_name, clean_email


def _run_git(args: list[str], cwd: Path | None = None, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    env = {"GIT_TERMINAL_PROMPT": "0"}
    import os
    full_env = {**os.environ, **env}
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        env=full_env,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def clone_or_update_git(git_url: str | None, repo_dir: Path) -> tuple[bool, str]:
    """Clone or fetch+update a git repo without hanging on interactive prompts."""
    if (repo_dir / ".git").exists():
        if git_url:
            _run_git(["remote", "set-url", "origin", git_url], cwd=repo_dir)
        res = _run_git(["fetch", "--all", "--prune"], cwd=repo_dir)
        if res.returncode != 0:
            # Allow analyzing an already-cloned local repo even if offline
            return True, f"using local repo (fetch warning: {res.stderr.strip()[:160]})"
        # Fast-forward current branch if upstream exists
        _run_git(["pull", "--ff-only"], cwd=repo_dir)
        return True, "updated existing git repository"

    if not git_url:
        return False, "no git URL and no existing local git repository"

    repo_dir.parent.mkdir(parents=True, exist_ok=True)
    res = _run_git(["clone", git_url, str(repo_dir)])
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip()
        return False, err[:300]
    return True, f"cloned {git_url}"


def parse_git_commits(repo_dir: Path, project_id: str) -> list[dict[str, Any]]:
    sep = "\x1f"
    rec_sep = "\x1e"
    fmt = f"{rec_sep}%H{sep}%aI{sep}%an{sep}%ae{sep}%s"
    res = _run_git(["log", "--all", f"--format={fmt}", "--numstat"], cwd=repo_dir, timeout=180)
    if res.returncode != 0:
        raise RuntimeError(f"git log failed: {res.stderr.strip()}")

    commits: list[dict[str, Any]] = []
    for raw_block in res.stdout.split(rec_sep):
        block = raw_block.strip()
        if not block:
            continue
        lines = block.splitlines()
        header = lines[0].split(sep)
        if len(header) < 5:
            continue
        sha, iso_ts, aname, aemail, subject = header[0], header[1], header[2], header[3], header[4]
        try:
            ts_utc = datetime.fromisoformat(iso_ts).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        except ValueError:
            ts_utc = iso_ts
        author_key, clean_name, clean_email = normalize_author(aname, aemail)

        files: list[dict[str, Any]] = []
        total_add = 0
        total_del = 0
        for line in lines[1:]:
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            add_s, del_s, fpath = parts[0], parts[1], parts[2]
            added = int(add_s) if add_s.isdigit() else 0
            deleted = int(del_s) if del_s.isdigit() else 0
            total_add += added
            total_del += deleted
            files.append({"file": fpath, "added": added, "deleted": deleted})

        commits.append(
            {
                "commit_id": sha,
                "source": "git",
                "project_id": project_id,
                "timestamp": ts_utc,
                "author_key": author_key,
                "author_name": clean_name,
                "author_email": clean_email,
                "message": subject[:500],
                "files_changed": len(files),
                "lines_added": total_add,
                "lines_deleted": total_del,
                "chars_added": 0,
                "chars_deleted": 0,
                "files_json": json.dumps(files, ensure_ascii=False),
            }
        )
    return commits


def compute_git_blame(repo_dir: Path, project_id: str) -> list[dict[str, Any]]:
    res = _run_git(["ls-files"], cwd=repo_dir)
    if res.returncode != 0:
        return []
    now = utc_now()
    counts: dict[tuple[str, str], dict[str, Any]] = {}
    for rel_path in res.stdout.splitlines():
        rel_path = rel_path.strip()
        if not rel_path or Path(rel_path).suffix.lower() not in TEXT_EXTS:
            continue
        blame = _run_git(["blame", "--line-porcelain", "HEAD", "--", rel_path], cwd=repo_dir, timeout=60)
        if blame.returncode != 0:
            continue
        cur_name: str | None = None
        cur_email: str | None = None
        for line in blame.stdout.splitlines():
            if line.startswith("author "):
                cur_name = line[7:].strip()
            elif line.startswith("author-mail "):
                cur_email = line[12:].strip().strip("<>")
            elif line.startswith("\t"):
                akey, cname, cemail = normalize_author(cur_name, cur_email)
                key = (akey, rel_path)
                entry = counts.get(key)
                if entry is None:
                    counts[key] = {
                        "project_id": project_id,
                        "author_key": akey,
                        "author_name": cname,
                        "author_email": cemail,
                        "file": rel_path,
                        "surviving_lines": 1,
                        "updated_at": now,
                    }
                else:
                    entry["surviving_lines"] += 1
                cur_name = None
                cur_email = None
    return list(counts.values())


def _count_diff_stats(diff_entries: list[dict[str, Any]]) -> tuple[int, int, int, int]:
    """Return (lines_added, lines_deleted, chars_added, chars_deleted) from Overleaf diff."""
    la = ld = ca = cd = 0
    for item in diff_entries:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("i"), str):
            txt = item["i"]
            ca += len(txt)
            la += txt.count("\n") + (1 if txt and not txt.endswith("\n") else 0)
        if isinstance(item.get("d"), str):
            txt = item["d"]
            cd += len(txt)
            ld += txt.count("\n") + (1 if txt and not txt.endswith("\n") else 0)
    return la, ld, ca, cd


async def fetch_overleaf_history(
    project_id: str,
    profile_dir: Path,
    max_updates: int = 120,
    max_diffs: int = 60,
    headless: bool = True,
    existing_with_diffs: set[str] | None = None,
    project_url: str | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Fetch revision updates & diffs from Overleaf Web History API using Playwright session.

    Pass max_updates=0 or max_diffs=0 for unlimited (fetch all available history).
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError("Playwright is required for Overleaf Web History mode") from exc

    existing_done = existing_with_diffs or set()
    target_url = project_url.strip() if project_url else f"https://www.overleaf.com/project/{project_id}"

    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            str(profile_dir), headless=headless, viewport={"width": 1280, "height": 900}
        )
        try:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            await page.goto(
                target_url,
                wait_until="domcontentloaded",
                timeout=30000,
            )
            if "/login" in page.url.lower():
                raise RuntimeError("Overleaf session not logged in; run monitor once to authenticate")

            return await history_from_page(page, project_id, existing_done, max_updates, max_diffs)
        finally:
            await ctx.close()


class HistoryError(RuntimeError):
    """Only safe, locally generated messages may be shown in the dashboard."""


async def history_json(page, path, field):
    label = "修订列表" if field == "updates" else "文件差异"
    try:
        result = await asyncio.wait_for(page.evaluate(
            """async path => {
                const response = await fetch(path, {signal: AbortSignal.timeout(40000)});
                if (response.redirected && /\\/login/.test(response.url)) return {status: 401};
                return {status: response.status, body: response.ok
                    ? await response.json().catch(() => null) : null};
            }""", path), timeout=45)
    except asyncio.TimeoutError:
        raise HistoryError(f"{label}请求超时") from None
    except Exception as exc:
        reason = "请求超时" if "Timeout" in str(exc) else "网络中断或编辑器页面已刷新"
        raise HistoryError(f"{label}请求失败，{reason}") from None
    status = result["status"]
    if status != 200:
        reason = {401: "登录已失效，请重新登录", 403: "无权读取，请检查项目权限",
                  404: "记录或接口不存在", 429: "请求过于频繁，稍后重试"}.get(status, "服务器请求失败")
        raise HistoryError(f"{label} HTTP {status}，{reason}")
    body = result.get("body")
    if not isinstance(body, dict) or not isinstance(body.get(field), list):
        raise HistoryError(f"{label}响应格式异常，请检查登录和接口兼容性")
    return body


def history_prefix(page, project_id):
    # Derive base path prefix for subpath self-hosted deployments (e.g. /overleaf)
    page_path = urlparse(getattr(page, "url", "") or "").path
    marker = f"/project/{project_id}"
    base_prefix = page_path.split(marker, 1)[0].rstrip("/") if marker in page_path else ""
    return f"{base_prefix}/project/{project_id}"


async def history_pages(page, project_id):
    prefix = history_prefix(page, project_id)
    cursor = None
    seen = set()
    while True:
        suffix = "" if cursor is None else f"&before={cursor}"
        body = await history_json(page, f"{prefix}/updates?min_count=50{suffix}", "updates")
        updates = body["updates"]
        if updates:
            yield updates
        cursor = body.get("nextBeforeTimestamp")
        if not cursor:
            return
        if not str(cursor).isdigit() or str(cursor) in seen:
            raise HistoryError("历史分页标记无效或重复，未确认完整同步")
        seen.add(str(cursor))


async def history_from_page(page, project_id, existing_done, max_updates=120, max_diffs=60):
    """Standalone CLI limits are independent of managed dashboard sync."""
    updates = []
    async for batch in history_pages(page, project_id):
        updates.extend(batch)
        if max_updates and len(updates) >= max_updates:
            updates = updates[:max_updates]
            break
    return await history_commits(page, project_id, updates, existing_done, max_diffs)


async def history_commits(page, project_id, all_updates, existing_done, max_diffs=0):
    api_prefix = history_prefix(page, project_id)
    commits: list[dict[str, Any]] = []
    diff_calls = 0
    skipped_cached = 0

    for idx, upd in enumerate(all_updates, 1):
        from_v = upd.get("fromV")
        to_v = upd.get("toV")
        commit_id = f"ol:{project_id}:{from_v}-{to_v}"
        if commit_id in existing_done:
            skipped_cached += 1
            continue

        meta = upd.get("meta") or {}
        end_ts = meta.get("end_ts") or meta.get("start_ts")
        if isinstance(end_ts, (int, float)):
            ts_utc = datetime.fromtimestamp(end_ts / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        else:
            ts_utc = utc_now()

        users = meta.get("users") or []
        u0 = next((u for u in users if isinstance(u, dict)), None)
        if u0 is not None:
            full_name = " ".join(
                part.strip()
                for part in (u0.get("first_name"), u0.get("last_name"))
                if isinstance(part, str) and part.strip()
            ) or u0.get("name")
            author_key, author_name, author_email = normalize_author(full_name, u0.get("email"))
        else:
            raw_uid = next((str(u).strip() for u in users if isinstance(u, (str, int)) and str(u).strip()), None)
            author_key, author_name, author_email = normalize_author(raw_uid or "Unknown", None)

        pathnames = [pn for pn in (upd.get("pathnames") or []) if isinstance(pn, str)]
        if not pathnames:
            for op in upd.get("project_ops") or []:
                if not isinstance(op, dict):
                    continue
                for op_key in ("add", "remove", "rename"):
                    sub = op.get(op_key)
                    if isinstance(sub, dict):
                        p = sub.get("pathname") or sub.get("newPathname")
                        if isinstance(p, str) and p and p not in pathnames:
                            pathnames.append(p)
        labels = [
            lb.get("comment") for lb in (upd.get("labels") or [])
            if isinstance(lb, dict) and lb.get("comment")
        ]
        msg = "; ".join(labels) if labels else (
            f"Edited {', '.join(pathnames[:3])}" if pathnames else f"Project update v{from_v}→v{to_v}"
        )

        files_info: list[dict[str, Any]] = []
        total_la = total_ld = total_ca = total_cd = 0

        for pn in pathnames:
            la = ld = ca = cd = 0
            can_diff = (max_diffs == 0 or diff_calls < max_diffs)
            if can_diff and from_v is not None and to_v is not None:
                diff_calls += 1
                if diff_calls % 25 == 0:
                    print(f"[History] Progress: {idx}/{len(all_updates)} updates, {diff_calls} diffs...", file=sys.stderr)
                    await asyncio.sleep(0.25)
                query = urlencode({"pathname": pn, "from": from_v, "to": to_v})
                dres = await history_json(page, f"{api_prefix}/diff?{query}", "diff")
                la, ld, ca, cd = _count_diff_stats(dres["diff"])
            total_la += la
            total_ld += ld
            total_ca += ca
            total_cd += cd
            files_info.append(
                {"file": pn, "added": la, "deleted": ld, "chars_added": ca, "chars_deleted": cd}
            )

        commits.append(
            {
                "commit_id": commit_id,
                "source": "overleaf_history",
                "project_id": project_id,
                "timestamp": ts_utc,
                "author_key": author_key,
                "author_name": author_name,
                "author_email": author_email,
                "message": msg[:500],
                "files_changed": len(files_info),
                "lines_added": total_la,
                "lines_deleted": total_ld,
                "chars_added": total_ca,
                "chars_deleted": total_cd,
                "files_json": json.dumps(files_info, ensure_ascii=False),
            }
        )
    note = (
        f"fetched {len(commits)} new/updated revisions ({diff_calls} diffs, "
        f"{skipped_cached} cached skipped) via Overleaf History API"
    )
    return commits, note


def save_contributions(
    db_path: Path,
    source: str,
    project_id: str,
    repo_ref: str | None,
    commits: list[dict[str, Any]],
    blame_rows: list[dict[str, Any]],
    note: str,
    *,
    checkpoint: bool = False,
    completed: tuple[str, int] | None = None,
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    try:
        init_contrib_schema(conn)
        for c in commits:
            # If Overleaf coalesced an earlier revision (same fromV, larger toV), remove superseded rows.
            cid = str(c.get("commit_id", ""))
            m_coal = re.fullmatch(r"ol:([^:]+):(\d+)-(\d+)", cid)
            if m_coal:
                c_pid, c_from, c_to = m_coal[1], m_coal[2], int(m_coal[3])
                prefix = f"ol:{c_pid}:{c_from}-"
                existing_rows = conn.execute(
                    "SELECT commit_id FROM contrib_commits WHERE project_id = ? AND commit_id LIKE ?",
                    (c_pid, prefix + "%"),
                ).fetchall()
                for (old_cid,) in existing_rows:
                    if old_cid == cid:
                        continue
                    old_m = re.fullmatch(r"ol:[^:]+:\d+-(\d+)", old_cid)
                    if old_m and int(old_m[1]) < c_to:
                        conn.execute("DELETE FROM contrib_commits WHERE commit_id = ?", (old_cid,))
                        conn.execute("DELETE FROM history_done WHERE project_id = ? AND revision = ?", (c_pid, old_cid))
            conn.execute(
                """
                INSERT INTO contrib_commits (
                    commit_id, source, project_id, timestamp,
                    author_key, author_name, author_email, message,
                    files_changed, lines_added, lines_deleted,
                    chars_added, chars_deleted, files_json
                ) VALUES (
                    :commit_id, :source, :project_id, :timestamp,
                    :author_key, :author_name, :author_email, :message,
                    :files_changed, :lines_added, :lines_deleted,
                    :chars_added, :chars_deleted, :files_json
                )
                ON CONFLICT(commit_id) DO UPDATE SET
                    author_name = excluded.author_name,
                    author_email = COALESCE(excluded.author_email, contrib_commits.author_email),
                    lines_added = excluded.lines_added,
                    lines_deleted = excluded.lines_deleted,
                    chars_added = excluded.chars_added,
                    chars_deleted = excluded.chars_deleted,
                    files_changed = excluded.files_changed,
                    files_json = excluded.files_json
                """,
                c,
            )
        if blame_rows:
            conn.execute("DELETE FROM contrib_blame WHERE project_id = ?", (project_id,))
            conn.executemany(
                """
                INSERT INTO contrib_blame (
                    project_id, author_key, author_name, author_email,
                    file, surviving_lines, updated_at
                ) VALUES (
                    :project_id, :author_key, :author_name, :author_email,
                    :file, :surviving_lines, :updated_at
                )
                """,
                blame_rows,
            )
        if checkpoint:
            conn.executemany("INSERT OR IGNORE INTO history_done VALUES (?, ?)",
                             [(project_id, c["commit_id"]) for c in commits])
            conn.commit()
            return
        count = len(commits)
        if completed is not None:
            head, count = completed
            conn.execute("INSERT OR REPLACE INTO history_heads VALUES (?, ?)", (project_id, head))
        conn.execute(
            """
            INSERT INTO contrib_runs (synced_at, source, project_id, repo_ref, commits_synced, note)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (utc_now(), source, project_id, repo_ref, count, note),
        )
        conn.commit()
    finally:
        conn.close()


def summarize_contributions(db_path: Path, project_id: str | None = None) -> dict[str, Any]:
    """Compute per-author and per-file contribution metrics from SQLite."""
    if not db_path.exists():
        return {"authors": [], "files": [], "recent_commits": [], "last_run": None}

    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "contrib_commits" not in tables:
            return {"authors": [], "files": [], "recent_commits": [], "last_run": None}

        where = "WHERE project_id = ?" if project_id else ""
        params = [project_id] if project_id else []

        last_run_row = conn.execute(
            f"SELECT * FROM contrib_runs {where} ORDER BY id DESC LIMIT 1", params
        ).fetchone()

        blame_by_author: dict[str, int] = defaultdict(int)
        if "contrib_blame" in tables:
            for r in conn.execute(
                f"SELECT author_key, SUM(surviving_lines) AS lines FROM contrib_blame {where} GROUP BY author_key",
                params,
            ).fetchall():
                blame_by_author[r["author_key"]] = int(r["lines"] or 0)
        total_surviving = sum(blame_by_author.values())

        author_agg: dict[str, dict[str, Any]] = {}
        file_authors: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        file_totals: dict[str, dict[str, int]] = defaultdict(lambda: {"added": 0, "deleted": 0, "commits": 0})

        rows = conn.execute(
            f"""
            SELECT commit_id, source, project_id, timestamp, author_key, author_name,
                   author_email, message, files_changed, lines_added, lines_deleted,
                   chars_added, chars_deleted, files_json
            FROM contrib_commits
            {where}
            ORDER BY timestamp DESC
            """,
            params,
        ).fetchall()

        recent_commits: list[dict[str, Any]] = []
        for idx, r in enumerate(rows):
            akey = r["author_key"]
            entry = author_agg.get(akey)
            if entry is None:
                entry = {
                    "author_key": akey,
                    "author_name": r["author_name"],
                    "author_email": r["author_email"],
                    "commits": 0,
                    "lines_added": 0,
                    "lines_deleted": 0,
                    "chars_added": 0,
                    "chars_deleted": 0,
                    "files": set(),
                    "days": set(),
                    "first_commit": r["timestamp"],
                    "last_commit": r["timestamp"],
                    "file_churn": defaultdict(int),
                }
                author_agg[akey] = entry
            entry["commits"] += 1
            entry["lines_added"] += int(r["lines_added"] or 0)
            entry["lines_deleted"] += int(r["lines_deleted"] or 0)
            entry["chars_added"] += int(r["chars_added"] or 0)
            entry["chars_deleted"] += int(r["chars_deleted"] or 0)
            entry["days"].add(str(r["timestamp"])[:10])
            if r["timestamp"] < entry["first_commit"]:
                entry["first_commit"] = r["timestamp"]
            if r["timestamp"] > entry["last_commit"]:
                entry["last_commit"] = r["timestamp"]

            files_list = []
            if r["files_json"]:
                try:
                    files_list = json.loads(r["files_json"])
                except json.JSONDecodeError:
                    files_list = []
            for f in files_list:
                fname = f.get("file")
                if not fname:
                    continue
                add_v = int(f.get("added") or 0)
                del_v = int(f.get("deleted") or 0)
                churn = add_v + del_v or 1
                entry["files"].add(fname)
                entry["file_churn"][fname] += churn
                file_authors[fname][r["author_name"]] += churn
                file_totals[fname]["added"] += add_v
                file_totals[fname]["deleted"] += del_v
                file_totals[fname]["commits"] += 1

            if idx < 80:
                recent_commits.append(
                    {
                        "commit_id": r["commit_id"],
                        "source": r["source"],
                        "timestamp": r["timestamp"],
                        "author_name": r["author_name"],
                        "author_email": r["author_email"],
                        "message": r["message"],
                        "files_changed": r["files_changed"],
                        "lines_added": r["lines_added"],
                        "lines_deleted": r["lines_deleted"],
                        "chars_added": r["chars_added"],
                        "chars_deleted": r["chars_deleted"],
                    }
                )

        # Compute composite contribution score per author:
        # 50% line churn + 30% char churn (or line churn if git) + 20% commit frequency
        total_line_churn = sum(a["lines_added"] + a["lines_deleted"] for a in author_agg.values())
        total_char_churn = sum(a["chars_added"] + a["chars_deleted"] for a in author_agg.values())
        total_commits = sum(a["commits"] for a in author_agg.values())

        authors_out: list[dict[str, Any]] = []
        for a in author_agg.values():
            line_churn = a["lines_added"] + a["lines_deleted"]
            char_churn = a["chars_added"] + a["chars_deleted"]
            line_share = (line_churn / total_line_churn) if total_line_churn > 0 else 0.0
            char_share = (char_churn / total_char_churn) if total_char_churn > 0 else line_share
            commit_share = (a["commits"] / total_commits) if total_commits > 0 else 0.0
            score = (0.5 * line_share + 0.3 * char_share + 0.2 * commit_share) * 100.0
            top_file = max(a["file_churn"].items(), key=lambda kv: kv[1])[0] if a["file_churn"] else None
            surviving = blame_by_author.get(a["author_key"], 0)
            authors_out.append(
                {
                    "author_key": a["author_key"],
                    "author_name": a["author_name"],
                    "author_email": a["author_email"],
                    "commits": a["commits"],
                    "lines_added": a["lines_added"],
                    "lines_deleted": a["lines_deleted"],
                    "net_lines": a["lines_added"] - a["lines_deleted"],
                    "chars_added": a["chars_added"],
                    "chars_deleted": a["chars_deleted"],
                    "surviving_lines": surviving,
                    "surviving_pct": round((surviving / total_surviving) * 100.0, 1) if total_surviving > 0 else None,
                    "files_touched": len(a["files"]),
                    "active_days": len(a["days"]),
                    "top_file": top_file,
                    "first_commit": a["first_commit"],
                    "last_commit": a["last_commit"],
                    "contribution_pct": round(score, 1),
                }
            )
        authors_out.sort(key=lambda x: (x["contribution_pct"], x["lines_added"], x["commits"]), reverse=True)

        files_out: list[dict[str, Any]] = []
        for fname, tot in sorted(
            file_totals.items(), key=lambda kv: kv[1]["added"] + kv[1]["deleted"] + kv[1]["commits"], reverse=True
        )[:20]:
            owners = sorted(file_authors[fname].items(), key=lambda kv: kv[1], reverse=True)
            total_f = sum(v for _, v in owners) or 1
            files_out.append(
                {
                    "file": fname,
                    "added": tot["added"],
                    "deleted": tot["deleted"],
                    "commits": tot["commits"],
                    "owners": [
                        {"name": n, "pct": round((v / total_f) * 100.0, 1)}
                        for n, v in owners[:5]
                    ],
                }
            )

        return {
            "authors": authors_out,
            "files": files_out,
            "recent_commits": recent_commits,
            "last_run": dict(last_run_row) if last_run_row else None,
        }
    finally:
        conn.close()


def print_summary_table(summary: dict[str, Any]) -> None:
    last_run = summary.get("last_run")
    if last_run:
        print(f"\n[Sync] source={last_run['source']} project={last_run['project_id']} commits={last_run['commits_synced']}")
        print(f"       {last_run.get('note', '')}")
    authors = summary.get("authors") or []
    if not authors:
        print("No contribution records found.")
        return
    print("\nAuthor Contribution Summary:")
    print(f"{'Author':<22} {'Share':>6} {'Revs':>5} {'+Lines':>8} {'-Lines':>8} {'Net':>8} {'+Chars':>8} {'Days':>5} {'Top File'}")
    print("-" * 96)
    for a in authors:
        print(
            f"{a['author_name'][:21]:<22} {a['contribution_pct']:>5.1f}% {a['commits']:>5} "
            f"{a['lines_added']:>8} {a['lines_deleted']:>8} {a['net_lines']:>+8} "
            f"{a['chars_added']:>8} {a['active_days']:>5} {a.get('top_file') or '-'}"
        )


def load_cached_commit_ids(db_path: Path, project_id: str) -> set[str]:
    """Return commit_ids already stored with computed diff stats (to skip redundant /diff calls)."""
    if not db_path.exists():
        return set()
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True, timeout=10.0)
    try:
        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "contrib_commits" not in tables:
            return set()
        rows = conn.execute(
            """
            SELECT commit_id FROM contrib_commits
            WHERE project_id = ?
              AND source = 'overleaf_history'
              AND (lines_added > 0 OR lines_deleted > 0 OR chars_added > 0 OR chars_deleted > 0 OR files_changed = 0)
            """,
            (project_id,),
        ).fetchall()
        return {r[0] for r in rows}
    finally:
        conn.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-url", help="Overleaf project URL (e.g. https://www.overleaf.com/project/<id>)")
    parser.add_argument("--git-url", help="Git remote URL (Overleaf Git Bridge or GitHub/GitLab mirror)")
    parser.add_argument("--repo-dir", type=Path, default=None, help="Local directory to clone/read git repo")
    parser.add_argument("--db", type=Path, default=Path("overleaf_presence.db"), help="SQLite DB path")
    parser.add_argument("--source", choices=("auto", "git", "history"), default="auto",
                        help="auto: try Git first, fall back to Overleaf Web History API")
    parser.add_argument("--profile-dir", type=Path, default=Path.home() / ".cache" / "overleaf-monitor",
                        help="Playwright profile directory for Overleaf Web History fallback")
    parser.add_argument("--all", action="store_true",
                        help="Fetch ALL available Overleaf history updates and diffs (equivalent to --max-updates 0 --max-diffs 0)")
    parser.add_argument("--max-updates", type=int, default=120,
                        help="Max Overleaf history updates to fetch (0 = unlimited)")
    parser.add_argument("--max-diffs", type=int, default=60,
                        help="Max per-file diffs to fetch in history mode (0 = unlimited)")
    parser.add_argument("--force-refresh", action="store_true",
                        help="Re-fetch diffs even for revisions already cached in SQLite")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    project_id = extract_project_id(args.project_url, args.git_url, args.repo_dir)
    repo_dir = args.repo_dir or (Path("repos") / project_id)
    project_host = (urlparse(args.project_url).hostname or "").lower() if args.project_url else ""
    is_official_overleaf = project_host in ("overleaf.com", "www.overleaf.com")
    git_url = args.git_url
    if not git_url and args.project_url and args.source == "git" and is_official_overleaf:
        git_url = f"https://git.overleaf.com/{project_id}"

    used_source: str | None = None
    commits: list[dict[str, Any]] = []
    blame_rows: list[dict[str, Any]] = []
    note = ""
    repo_ref: str | None = None

    try_git = args.source == "git" or (
        args.source == "auto" and (args.git_url is not None or (repo_dir / ".git").exists())
    )
    if args.source == "auto" and not try_git and args.project_url and is_official_overleaf:
        # Also try Overleaf Git Bridge once if credentials are configured in git credential helper
        git_url = f"https://git.overleaf.com/{project_id}"
        try_git = True

    if try_git:
        ok, msg = clone_or_update_git(git_url, repo_dir)
        if ok:
            commits = parse_git_commits(repo_dir, project_id)
            blame_rows = compute_git_blame(repo_dir, project_id)
            used_source = "git"
            repo_ref = git_url or str(repo_dir)
            note = msg
        elif args.source == "git":
            raise SystemExit(f"Git sync failed: {msg}")
        else:
            print(f"[Info] Git unavailable ({msg[:120]}), falling back to Overleaf Web History API...", file=sys.stderr)

    if used_source is None:
        if not args.project_url:
            raise SystemExit("Overleaf Web History fallback requires --project-url")
        max_updates = 0 if args.all else max(0, args.max_updates)
        max_diffs = 0 if args.all else max(0, args.max_diffs)
        cached = set() if args.force_refresh else load_cached_commit_ids(args.db, project_id)
        commits, note = asyncio.run(
            fetch_overleaf_history(
                project_id=project_id,
                profile_dir=args.profile_dir,
                max_updates=max_updates,
                max_diffs=max_diffs,
                existing_with_diffs=cached,
                project_url=args.project_url,
            )
        )
        used_source = "overleaf_history"
        repo_ref = args.project_url

    save_contributions(args.db, used_source, project_id, repo_ref, commits, blame_rows, note)
    summary = summarize_contributions(args.db, project_id=project_id)
    print_summary_table(summary)


if __name__ == "__main__":
    main()
