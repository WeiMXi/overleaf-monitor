"""Durable, per-project history checkpoints and a redacted activity log."""
import asyncio
from contextlib import closing
import sqlite3

from git_contributions import (
    HistoryError, history_commits, history_pages, init_contrib_schema, save_contributions, utc_now,
)


def failure_message(exc):
    if isinstance(exc, HistoryError):
        return str(exc)
    if isinstance(exc, sqlite3.Error):
        return "数据库读写失败，请检查磁盘空间、目录权限和锁状态"
    if isinstance(exc, (TypeError, ValueError, KeyError)):
        return "无法解析修订数据，请检查历史接口版本"
    return "历史处理异常（" + type(exc).__name__ + "）"


class HistorySync:
    def __init__(self, db):
        self.db = db
        self.entries = []
        self.count = 0
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS history_log (
                id INTEGER PRIMARY KEY, at TEXT NOT NULL, message TEXT NOT NULL
            )""")
            self.entries = [dict(at=ts, message=msg) for ts, msg in conn.execute(
                "SELECT at, message FROM history_log ORDER BY id DESC LIMIT 30")]
            if self.entries and self.entries[0]["message"].startswith("开始"):
                self.record("上次同步中断，重新连接后将复用已完成的批次")

    def record(self, message):
        at = utc_now()
        self.entries = [dict(at=at, message=message), *self.entries[:29]]
        try:
            with closing(sqlite3.connect(self.db, timeout=1)) as conn, conn:
                conn.execute("INSERT INTO history_log(at,message) VALUES (?,?)", (at, message))
                conn.execute("DELETE FROM history_log WHERE id <= (SELECT MAX(id)-30 FROM history_log)")
        except sqlite3.Error:
            # Keep the failure visible even if the database itself is unavailable.
            pass

    async def sync(self, page, url, trigger, progress):
        pid = url.rsplit("/", 1)[1]
        self.count = 0
        with closing(sqlite3.connect(self.db)) as conn:
            init_contrib_schema(conn)
            row = conn.execute("SELECT revision FROM history_heads WHERE project_id=?", (pid,)).fetchone()
        # Only a fully completed scan advances the boundary. Legacy CLI/imported
        # revisions may have incomplete diffs, so their presence alone is insufficient.
        boundary = row[0] if row else None
        boundary_to_v = None
        if boundary:
            parts = boundary.rsplit(":", 1)[-1].split("-")
            if len(parts) == 2 and parts[1].isdigit():
                boundary_to_v = int(parts[1])
        mode = "增量" if row else "全量"
        self.record(f"开始{mode}同步 · {trigger}")
        head = None
        reached = False
        scanned = 0
        progress(f"{mode}同步中 · 正在读取修订列表")
        async for batch in history_pages(page, pid):
            todo = {}
            for update in batch:
                if not isinstance(update, dict) or any(
                    not str(update.get(k)).isdigit() for k in ("fromV", "toV")
                ):
                    raise HistoryError("修订版本号缺失或无效")
                revision = f"ol:{pid}:{update['fromV']}-{update['toV']}"
                head = head or revision
                if revision == boundary or (boundary_to_v is not None and int(update["toV"]) <= boundary_to_v):
                    reached = True
                    break
                todo[revision] = update
            scanned += len(todo)
            with closing(sqlite3.connect(self.db)) as conn:
                pending = [upd for rev, upd in todo.items() if not conn.execute(
                    "SELECT 1 FROM history_done WHERE project_id=? AND revision=?", (pid, rev)
                ).fetchone()]
            for i in range(0, len(pending), 10):
                commits, _ = await history_commits(page, pid, pending[i:i+10], set())
                save_contributions(self.db, "overleaf_history", pid, url, commits, [], "", checkpoint=True)
                self.count += len(commits)
                progress(f"{mode}同步中 · 已扫描 {scanned} 条，本轮写入 {self.count} 条")
                await asyncio.sleep(.1)
            if reached:
                break
        note = f"{mode}同步完成 · 扫描 {scanned} 条，写入 {self.count} 条"
        save_contributions(self.db, "overleaf_history", pid, url, [], [], note,
                           completed=(head or boundary or "", self.count))
        self.record(note)
