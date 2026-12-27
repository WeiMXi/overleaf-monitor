"""Regression tests for the live presence cache. No network or real credentials."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from overleaf_presence_monitor import Monitor, stable_id


class PresenceRecovery(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name)
        self.url = "https://example.org/project/" + "a" * 24
        self.monitor = Monitor(self.url, None, base, "salt", db_path=base / "test.db")
        self.store = self.monitor.store
        self.addCleanup(self.store.close)
        self.db = self.store.conn

    def receive(self, event, body):
        self.monitor._process_inbound_payload("websocket", "42" + json.dumps([event, body]))

    def snapshot(self, *clients):
        self.receive("clientTracking.getConnectedUsers", [
            {"client_id": client, "user_id": user} for client, user in clients
        ])

    def counts(self):
        return dict(self.db.execute("SELECT member_id, active_clients FROM members WHERE is_online"))

    def test_late_join_preserves_another_tab_and_other_users(self):
        self.snapshot(("monitor", "alice"), ("tab", "alice"), ("editor", "bob"))
        self.receive("joinProjectResponse", {"publicId": "monitor"})
        self.assertEqual(self.counts(), {stable_id(u, "salt"): 1 for u in ("alice", "bob")})
        self.receive("clientTracking.clientDisconnected", "tab")
        self.assertEqual(self.counts(), {stable_id("bob", "salt"): 1})
        self.snapshot()
        self.assertEqual(self.counts(), {})

    def test_close_and_restart_preserve_history_and_other_projects(self):
        self.snapshot(("tab", "alice"))
        other = self.url + "b"
        self.store.record(dict(project_url=other, kind="presence", source="test",
                               member_id="bob", client_id="other", online=True))
        def history():
            return [self.db.execute(query).fetchall() for query in (
                "SELECT * FROM events ORDER BY id",
                "SELECT client_id, first_seen, last_seen FROM clients ORDER BY client_id",
                "SELECT member_id, first_seen, last_seen FROM members ORDER BY member_id",
            )]
        before = history()
        asyncio.run(self.monitor.close_context())
        self.assertEqual(self.counts(), {"bob": 1})
        self.assertEqual(history(), before)
        self.snapshot(("tab", "alice"))
        self.assertEqual(len(self.counts()), 2)

    def test_idle_reader_requires_confirmation(self):
        self.snapshot(("tab", "alice"))
        self.db.execute("UPDATE clients SET last_seen='2000-01-01T00:00:00Z'")
        now = self.monitor.last_presence_check
        self.assertFalse(self.monitor.needs_presence_snapshot(now + 1))
        self.assertTrue(self.monitor.needs_presence_snapshot(now + 301))
        self.assertFalse(self.monitor.needs_presence_snapshot(now + 302))
        self.assertEqual(self.counts(), {stable_id("alice", "salt"): 1})
        self.monitor.reset_presence()
        self.snapshot(("tab", "alice"))
        self.assertEqual(self.counts(), {stable_id("alice", "salt"): 1})

    def test_include_self_remains_opt_in(self):
        self.monitor.include_self = True
        self.snapshot(("monitor", "alice"))
        self.receive("joinProjectResponse", {"publicId": "monitor"})
        self.assertEqual(self.counts(), {stable_id("alice", "salt"): 1})


if __name__ == "__main__":
    unittest.main()
