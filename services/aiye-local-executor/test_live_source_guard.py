"""HUB-LIVE-SOURCE-GUARD-001: start/daemon/restart (and the takeover handover inside daemon()) refuse to run
from any checkout other than the one named in <root>/live_source.json, so a stale shared-tree supervisor can
no longer --takeover the lock from the live one and silently undo fixes that only exist in the live tree."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_executor import ExecBase  # noqa: E402  (shared fixtures: isolated budget, gates, memory)
import executor as ex  # noqa: E402
import dashboard  # noqa: E402


class LiveSourceGuardTests(ExecBase):
    def setUp(self):
        super().setUp()
        self.other = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.other, True)

    def events(self) -> list[dict]:
        path = self.root / "logs" / "events.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def write_live_source(self, path: Path, branch: str = "master") -> None:
        ex.json_write(ex.live_source_file(self.root), {"path": str(path), "branch": branch})

    def test_no_config_is_a_no_op(self):
        ex.enforce_live_source(self.root, "start", source_root=self.other)
        self.assertEqual(self.events(), [])

    def test_matching_source_is_allowed(self):
        self.write_live_source(ex.SOURCE.parents[2])
        ex.enforce_live_source(self.root, "start")   # default source_root == SOURCE.parents[2]: must match itself
        self.assertEqual(self.events(), [])

    def test_mismatched_source_is_refused_with_a_clear_message_and_recorded(self):
        self.write_live_source(ex.SOURCE.parents[2], branch="master")
        with self.assertRaises(ValueError) as cm:
            ex.enforce_live_source(self.root, "restart", source_root=self.other)
        message = str(cm.exception)
        self.assertIn("SUPERVISOR_SOURCE_REFUSED", message)
        self.assertIn(str(ex.SOURCE.parents[2]), message)   # names the live path
        self.assertIn("restart", message)                   # names the command to run
        self.assertIn("--force-source", message)
        events = self.events()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["kind"], "SUPERVISOR_SOURCE_REFUSED")
        self.assertEqual(event["action"], "restart")
        self.assertFalse(event["forced"])
        self.assertIn("argv", event)
        self.assertIn("cwd", event)
        self.assertEqual(event["source_root"], str(self.other.resolve()))
        self.assertEqual(event["live_path"], str(ex.SOURCE.parents[2].resolve()))

    def test_force_source_overrides_but_the_mismatch_is_still_recorded(self):
        self.write_live_source(ex.SOURCE.parents[2])
        ex.enforce_live_source(self.root, "start", force=True, source_root=self.other)   # no raise
        events = self.events()
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["forced"])

    def test_kill_switch_skips_the_guard_entirely(self):
        self.write_live_source(ex.SOURCE.parents[2])
        with patch.dict("os.environ", {"AIYE_LIVE_SOURCE_GUARD": "off"}):
            ex.enforce_live_source(self.root, "start", source_root=self.other)   # no raise, no event
        self.assertEqual(self.events(), [])

    def test_start_daemon_refuses_before_spawning_anything(self):
        self.write_live_source(self.other)   # the live checkout is NOT this one
        with self.assertRaises(ValueError):
            ex.start_daemon(self.root)
        self.assertFalse((self.root / "supervisor.json").exists())

    def test_daemon_refuses_before_taking_the_supervisor_lock(self):
        self.write_live_source(self.other)
        with self.assertRaises(ValueError):
            ex.daemon(self.root)
        self.assertFalse((self.root / "supervisor.lock").exists())

    def test_mcp_tool_path_goes_through_the_same_guard(self):
        """mcp_server.py's executor_submit (and every other tool that brings the supervisor up) calls
        ex.start_daemon(ROOT) directly, with no CLI and no --force-source: the guard must fire there too."""
        self.write_live_source(self.other)
        with self.assertRaises(ValueError):
            ex.start_daemon(self.root)   # the exact call mcp_server.py makes

    def test_set_live_source_cli_writes_the_hubs_own_data_file(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ex.main(["--root", str(self.root), "set-live-source", "--path", str(self.other), "--branch", "dev"])
        rec = ex.json_read(ex.live_source_file(self.root))
        self.assertEqual(rec, {"path": str(self.other.resolve()), "branch": "dev"})

    def test_cli_force_source_flag_reaches_start_daemon(self):
        with patch.object(ex, "start_daemon", return_value=4242) as mock_start:
            ex._main(["--root", str(self.root), "start", "--quiet", "--force-source"])
        mock_start.assert_called_once_with(self.root, force_source=True)

    def test_cli_force_source_flag_reaches_restart(self):
        out = io.StringIO()
        with patch.object(ex, "start_daemon", return_value=4242) as mock_start, contextlib.redirect_stdout(out):
            ex._main(["--root", str(self.root), "restart", "--force-source"])
        mock_start.assert_called_once_with(self.root, takeover=True, force_source=True)

    def test_dashboard_banner_is_data_only_and_flags_a_mismatch(self):
        ex.json_write(self.root / "supervisor.json", {
            "schema": "AIYE_LOCAL_EXEC_SUPERVISOR_v0.2", "pid": 1, "updated_at": ex.utc(),
            "status": "RUNNING", "root": str(self.root), "source_sha": "deadbeef",
            "source_root": str(self.other), "parent_pid": 0, "created_at": ex.utc(),
            "active_jobs": [], "slots_total": 1, "slots_configured": 1, "memory": {}, "gpu": {}})
        self.write_live_source(ex.SOURCE.parents[2])
        d = dashboard.data(self.root)
        self.assertEqual(d["wrong_source"], {
            "running_source_root": str(self.other.resolve()),
            "live_source_path": str(ex.SOURCE.parents[2].resolve()),
            "branch": "master"})

    def test_dashboard_banner_is_absent_when_source_matches(self):
        ex.json_write(self.root / "supervisor.json", {
            "schema": "AIYE_LOCAL_EXEC_SUPERVISOR_v0.2", "pid": 1, "updated_at": ex.utc(),
            "status": "RUNNING", "root": str(self.root), "source_sha": "deadbeef",
            "source_root": str(ex.SOURCE.parents[2]), "parent_pid": 0, "created_at": ex.utc(),
            "active_jobs": [], "slots_total": 1, "slots_configured": 1, "memory": {}, "gpu": {}})
        self.write_live_source(ex.SOURCE.parents[2])
        d = dashboard.data(self.root)
        self.assertIsNone(d["wrong_source"])


if __name__ == "__main__":
    unittest.main()
