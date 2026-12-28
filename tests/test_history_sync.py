import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from git_contributions import HistoryError, summarize_contributions
from history_sync import HistorySync, failure_message


PID = "a" * 24
URL = "https://example.invalid/overleaf/project/" + PID


def revision(n):
    return dict(fromV=n, toV=n+1, pathnames=["main article.tex"], meta={"users": [{"name": "Writer"}]})


class Page:
    url = URL

    def __init__(self, pages):
        self.pages = pages
        self.cursors = []
        self.diffs = []
        self.fail = None

    async def evaluate(self, script, path):
        parsed = urlsplit(path)
        assert parsed.path.startswith("/overleaf/project/" + PID + "/")
        args = parse_qs(parsed.query)
        if parsed.path.endswith("/updates"):
            cursor = int(args.get("before", ["0"])[0])
            self.cursors.append(cursor)
            body = self.pages[cursor]
        else:
            assert args["pathname"] == ["main article.tex"]
            n = int(args["from"][0])
            self.diffs.append(n)
            if n == self.fail:
                return dict(status=429, body="private response")
            body = dict(diff=[{"i": "abc"}] if n % 2 else [])
        return dict(status=200, body=body)


class SyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "test.db"
        self.sync = HistorySync(self.db)

    async def run_sync(self, page):
        await self.sync.sync(page, URL, "测试", lambda _: None)

    async def test_full_incremental_and_restart(self):
        page = Page({0: dict(updates=[revision(n) for n in range(130, 60, -1)], nextBeforeTimestamp=7),
                     7: dict(updates=[revision(n) for n in range(61, 0, -1)])})
        await self.run_sync(page)
        self.assertEqual(len(page.diffs), 130)
        self.assertEqual(summarize_contributions(self.db)["last_run"]["commits_synced"], 130)
        self.sync = HistorySync(self.db)
        self.assertIn("全量同步完成", self.sync.entries[0]["message"])
        page = Page({0: dict(updates=[revision(132)], nextBeforeTimestamp=10),
                     10: dict(updates=[revision(131), revision(130)], nextBeforeTimestamp=7)})
        await self.run_sync(page)
        self.assertEqual(page.cursors, [0, 10])
        self.assertEqual(page.diffs, [132, 131])
        await self.run_sync(page)
        self.assertEqual(page.diffs, [132, 131])
        self.assertEqual(summarize_contributions(self.db)["authors"][0]["commits"], 132)

    async def test_retry_and_no_false_success(self):
        page = Page({0: dict(updates=[revision(n) for n in range(12, 0, -1)])})
        page.fail = 2
        with self.assertRaisesRegex(HistoryError, "429") as caught:
            await self.run_sync(page)
        self.assertNotIn("private", failure_message(caught.exception))
        self.assertIsNone(summarize_contributions(self.db)["last_run"])
        self.sync = HistorySync(self.db)
        page.fail = None
        page.diffs.clear()
        await self.run_sync(page)
        self.assertEqual(page.diffs, [2, 1])
        self.assertEqual(summarize_contributions(self.db)["authors"][0]["commits"], 12)

    async def test_bad_pagination_and_empty_project(self):
        await self.run_sync(Page({0: dict(updates=[])}))
        self.assertEqual(summarize_contributions(self.db)["last_run"]["commits_synced"], 0)
        page = Page({0: dict(updates=[revision(1)], nextBeforeTimestamp=2),
                     2: dict(updates=[], nextBeforeTimestamp=2)})
        with self.assertRaisesRegex(HistoryError, "分页"):
            await self.run_sync(page)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT revision FROM history_heads").fetchone()[0], "")
            self.assertEqual(conn.execute("SELECT count(*) FROM contrib_runs").fetchone()[0], 1)

    def test_log_retention_and_redaction(self):
        for n in range(40):
            self.sync.record(str(n))
        entries = HistorySync(self.db).entries
        self.assertEqual(len(entries), 30)
        self.assertEqual(entries[0]["message"], "39")
        self.assertNotIn("secret", failure_message(RuntimeError("secret")))
