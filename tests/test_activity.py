"""Dashboard aggregates must ignore reconnects without mutating raw events."""
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dashboard import project_counts, query_dashboard_data
from notifier import build_report
from overleaf_presence_monitor import SQLiteStore


class ActivityTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.db"
        self.store = SQLiteStore(self.path)
        self.addCleanup(self.store.close)

    def record(self, event="clientupdated", client="c", line=None, day=2):
        self.store.record(dict(
            timestamp=f"2026-01-{day:02}T00:30:50Z", project_url="https://example.org/p",
            source="websocket", member_id="u", client_id=client, member_name="Test",
            kind="cursor" if line is not None else "presence",
            online=None if line is not None else event != "clientdisconnected",
            event="clienttracking." + event,
            file="a.tex" if line is not None else None,
            cursor={"line": line, "column": 0} if line is not None else None,
        ))

    def raw(self):
        with closing(sqlite3.connect(self.path)) as conn:
            return conn.execute("SELECT * FROM events ORDER BY id").fetchall()

    def test_monitor_reloads_are_not_activity(self):
        for _ in range(3):
            self.record("getconnectedusers")
            self.record("getconnectedusers", line=0)
            self.record()
            self.record(line=0)
        before = self.raw()
        self.assertEqual(len(before), 12)
        data = query_dashboard_data(self.path, "all")
        self.assertEqual(data["meta"]["total_events"], 12)
        self.assertEqual(data["members"][0]["active_minutes"], 0)
        self.assertIsNone(data["members"][0]["last_activity"])
        for key in ("events", "files", "activity_timestamps"):
            self.assertEqual(data[key], [])
        self.assertEqual(project_counts(self.path, "all"), {"online": 1, "activity": 0})
        self.assertEqual(build_report([("test", self.path)], "all")["total_events"], 0)
        self.assertEqual(self.raw(), before)

    def test_real_transitions_and_independent_tabs(self):
        self.record()
        self.record()
        self.record(client="other")
        self.record(line=1)
        self.record(line=1)
        self.record(line=2)
        self.record(line=1)
        self.record("clientdisconnected")
        self.record()
        self.record(line=1)
        data = query_dashboard_data(self.path, "all", member_filter="u")
        self.assertEqual(data["kpis"]["presence_events"], 4)
        self.assertEqual(data["kpis"]["cursor_events"], 4)
        self.assertEqual(data["files"][0]["count"], 4)
        self.assertEqual(len(data["activity_timestamps"]), 8)
        self.assertEqual(data["members"][0]["event_count"], 8)
        self.assertEqual(project_counts(self.path, "all")["activity"], 8)

    def test_prior_snapshot_across_range_boundary(self):
        self.record("getconnectedusers", day=1)
        self.record()
        with patch("dashboard.cutoff_for_range", return_value="2026-01-02"):
            self.assertEqual(project_counts(self.path, "24h")["activity"], 0)
            self.assertEqual(query_dashboard_data(self.path, search_query="clientupdated")["events"], [])


if __name__ == "__main__":
    unittest.main()
