"""The dashboard's pin endpoint: works from the page, refuses everything that is not the page."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import socket
import sys
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_executor import ExecBase  # noqa: E402  (puts aorus_llm on the path)
import dashboard
import pin


class DashboardPinTests(ExecBase):
    def setUp(self):
        super().setUp()
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self._reset_snapshot()
        dashboard.start_thread(self.root, self.port)
        time.sleep(0.5)

    def tearDown(self):
        # The page's data is computed by a background "dashboard-snapshot" thread (dashboard.data_cached). It may still be
        # reading this test's temporary root (budget/events.jsonl) when the root is deleted: WinError 32 in cleanup, and a
        # snapshot of one test's root served to the next. Wait for it (bounded) and drop the module-level snapshot.
        deadline = time.monotonic() + 30
        while dashboard._snap.get("busy") and time.monotonic() < deadline:
            time.sleep(0.1)
        self._reset_snapshot()
        super().tearDown()

    @staticmethod
    def _reset_snapshot():
        with dashboard._snap_lock:
            dashboard._snap.update(at=0.0, data=None, busy=False, busy_since=0.0, forced_at=0.0)

    def post(self, body, headers=None, path="/api/pin"):
        h = {"Content-Type": "application/json", "X-AIYE-Dashboard": "1", **(headers or {})}
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", json.dumps(body).encode(), h, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, None

    def test_checkbox_and_slider_round_trip(self):
        self.assertEqual(self.post({"agent": "opencode"})[0], 200)
        self.assertEqual(pin.get(self.root)["agent"], "opencode")
        self.assertEqual(pin.get(self.root)["mode"], "all")                             # strict by default
        self.assertEqual(self.post({"agent": "opencode", "mode": "not_top"})[0], 200)
        self.assertEqual(pin.get(self.root)["mode"], "not_top")
        self.assertEqual(self.post({"agent": None})[0], 200)                            # checkbox off
        self.assertIsNone(pin.get(self.root)["agent"])

    def test_two_executors_can_be_ticked_and_a_third_is_refused(self):
        self.assertEqual(self.post({"agents": ["opencode", "codex2"]})[0], 200)
        self.assertEqual(pin.get(self.root)["agents"], ["opencode", "codex2"])
        self.assertEqual(self.post({"agents": ["opencode", "codex2", "cursor"]})[0], 400)
        self.assertEqual(self.post({"agents": ["codex2"], "mode": "not_top"})[0], 200)
        self.assertEqual((pin.get(self.root)["agents"], pin.get(self.root)["mode"]), (["codex2"], "not_top"))

    def test_requests_that_are_not_the_page_are_refused(self):
        self.assertEqual(self.post({"agent": "opencode"}, {"X-AIYE-Dashboard": "0"})[0], 403)   # no custom header
        self.assertEqual(self.post({"agent": "opencode"}, {"Content-Type": "text/plain"})[0], 403)
        self.assertEqual(self.post({"agent": "opencode"}, {"Host": "evil.example"})[0], 403)    # DNS rebinding
        self.assertEqual(self.post({"agent": "opencode"}, path="/other")[0], 403)
        self.assertIsNone(pin.get(self.root)["agent"])
        self.assertEqual(self.post({"agent": "grok"})[0], 400)

    def test_the_repair_endpoint_rejects_a_candidate_and_refuses_what_it_cannot_do(self):
        import evolution_cycle as ec
        cid = "ev-" + "a" * 20
        ec.write(ec.case_path(self.root, cid), {"schema": ec.SCHEMA, "case_id": cid, "phase": "NEEDS_REVIEW", "failure_class": "agent_error",
                                                "history": [{"phase": "NEEDS_REVIEW"}], "updated_at": ec.utc()})
        self.assertEqual(dashboard.data(self.root)["repairs"]["attention_total"], 1)
        self.assertEqual(self.post({"action": "merge", "case": cid}, path="/api/repair")[0], 400)      # not a candidate
        self.assertEqual(self.post({"action": "reject", "case": cid}, {"X-AIYE-Dashboard": "0"}, path="/api/repair")[0], 403)
        self.assertEqual(self.post({"action": "reject", "case": cid}, path="/api/repair")[0], 200)
        self.assertEqual(ec.read(ec.case_path(self.root, cid))["phase"], "OWNER_REJECTED")
        self.assertEqual(self.post({"action": "launch", "case": cid}, path="/api/repair")[0], 400)

    def test_data_carries_the_pin(self):
        pin.set_pin(self.root, "opencode", "not_top", dashboard.AGENTS)
        d = dashboard.data(self.root)
        self.assertEqual((d["pin"]["agent"], d["pin"]["mode"]), ("opencode", "not_top"))
        self.assertIn("opencode", d["pinnable"])

    def test_control_sheet_can_release_mai_via_the_http_endpoint(self):
        from aorus_llm import gates
        self.assertFalse(gates.is_open("mai"))
        code, state = self.post({"agent": "mai", "blocked": False}, path="/api/block")
        self.assertEqual(code, 200)
        self.assertNotIn("mai", state["gated_closed"])
        self.assertTrue(gates.is_open("mai"))

    def test_data_shows_reserved_claude_slot(self):
        import executor as ex
        ex.json_write(self.root / "slots.json", {"reserved": [{
            "label": "metaxi", "agent": "claude", "extra": 1,
            "match": {"ticket_prefixes": ["METAXI-", "METAXY-"], "repo_name_prefixes": ["metaxi", "metaxy"]},
        }]})
        run = ex.submit(self.root, self.spec(agent="claude", ticket="METAXI-RUN"))
        other = ex.submit(self.root, self.spec(agent="claude", ticket="HUB-PLAIN"))
        ex.set_status(self.root, run, "RUNNING", pid=1, started_at=ex.utc())
        ex.set_status(self.root, other, "RUNNING", pid=2, started_at=ex.utc())
        d = dashboard.data(self.root)
        self.assertEqual(d["agent_load"]["claude"]["reserved"],
                         [{"label": "metaxi", "extra": 1, "running": 1, "queued": 0}])
        self.assertIn("claude 2/2 +1 metaxi 1/1", d["agent_slots"])
        self.assertIn("agent_slots", dashboard.page(d))

    def test_data_slots_total_includes_reserved_extras(self):
        import executor as ex
        ex.json_write(self.root / "slots.json", {"reserved": [{
            "label": "metaxi", "agent": "claude", "extra": 1,
            "match": {"ticket_prefixes": ["METAXI-"], "repo_name_prefixes": ["metaxi"]},
        }]})
        ex.json_write(self.root / "supervisor.json", {
            "status": "RUNNING", "active_jobs": ["jx-1"], "slots_total": 6, "slots_configured": 6,
        })
        d = dashboard.data(self.root)
        self.assertEqual(d["supervisor"]["slots_total"], 7)
        self.assertEqual(d["supervisor"]["slots_configured"], 6)


if __name__ == "__main__":
    unittest.main()
