import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import outside_hub
import executor


NOW = datetime(2026, 10, 18, 12, 0, tzinfo=timezone.utc)
OLD = "2026-10-18T11:00:00+00:00"


class OutsideHubTests(unittest.TestCase):
    def test_powershell_cim_timestamp(self):
        self.assertEqual(outside_hub._time("/Date(1792324800000)/"), NOW)
        self.assertEqual(outside_hub._agent({"name": "node.exe", "command": "node C:\\apps\\claude-code\\cli.js"}), "claude")

    def test_ancestry_marker_and_kinds(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            job = root / "jobs" / "one"
            job.mkdir(parents=True)
            (job / "status.json").write_text(json.dumps({"state": "RUNNING", "pid": 40, "started_at": OLD}))
            (job / "launch.json").write_text(json.dumps({"image_name": "python.exe", "at": OLD}))
            (root / "supervisor.json").write_text(json.dumps({"pid": 30, "created_at": OLD, "image_name": "python.exe"}))
            processes = [
                {"pid": 30, "ppid": 0, "name": "python.exe", "started": OLD},
                {"pid": 40, "ppid": 30, "name": "python.exe", "started": OLD},
                {"pid": 41, "ppid": 40, "name": "claude.exe", "command": "claude", "started": OLD},
                {"pid": 42, "ppid": 0, "name": "codex.exe", "env": {"AIYE_EXEC_JOB_ID": "x"}},
                {"pid": 50, "ppid": 0, "name": "powershell.exe"},
                {"pid": 51, "ppid": 50, "name": "opencode.exe", "started": OLD},
                {"pid": 60, "ppid": 0, "name": "python.exe"},
                {"pid": 61, "ppid": 60, "name": "cursor-agent.exe", "started": OLD},
                {"pid": 70, "ppid": 0, "name": "claude.exe", "started": OLD},
            ]
            rows = outside_hub.observe(root, processes, NOW)
            self.assertEqual({r["pid"]: r["kind"] for r in rows},
                             {51: "unknown", 61: "unknown", 70: "headless"})
            self.assertEqual(rows[0]["parent_chain"], [])

    def test_mask_summary_once_and_kill_switch(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            processes = [{"pid": 88, "ppid": 0, "name": "claude.exe", "started": OLD,
                          "console": False,
                          "command": "claude --api-key abc --token=def Bearer ghi MY_TOKEN=jkl --api-key \"quoted secret\""}]
            events = []
            emit = lambda kind, **fields: events.append((kind, fields))
            outside_hub.tick(root, processes, NOW, emit)
            rows = outside_hub.observe(root, processes, NOW)
            outside_hub.tick(root, processes, NOW, emit)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0][0], "OUTSIDE_HUB_LONG_RUN")
            self.assertNotIn("abc", rows[0]["command"])
            self.assertNotIn("def", rows[0]["command"])
            self.assertNotIn("ghi", rows[0]["command"])
            self.assertNotIn("jkl", rows[0]["command"])
            self.assertNotIn("quoted secret", rows[0]["command"])
            summary = json.loads((root / "outside_hub.json").read_text())
            self.assertEqual(summary["counts"]["claude"]["headless"], 1)
            self.assertEqual(summary["oldest_headless_age_seconds"], 3600)
            self.assertNotIn("command", str(summary))
            outside_hub.tick(root, [], NOW, emit)
            outside_hub.tick(root, processes, NOW, emit)
            self.assertEqual(len(events), 1)
            self.assertIn("88:", summary["seen"][0])
            recycled = [{**processes[0], "started": "2026-10-18T11:05:00+00:00"}]
            outside_hub.tick(root, recycled, NOW, emit)
            self.assertEqual(len(events), 2)
            with patch.dict("os.environ", {"AIYE_OUTSIDE_WATCH": "off"}):
                self.assertIsNone(outside_hub.tick(root, processes, NOW, emit))
            self.assertEqual(len(events), 2)

    def test_cli_table_and_json(self):
        with tempfile.TemporaryDirectory() as d:
            process = {"pid": 99, "ppid": 0, "name": "codex.exe", "console": True,
                       "started": OLD, "command": "codex --token SECRET " + "x" * 200}
            with patch.object(outside_hub, "process_table", return_value=[process]):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    executor._main(["--root", d, "outside"])
                self.assertIn("codex", out.getvalue())
                self.assertNotIn("SECRET", out.getvalue())
                self.assertLessEqual(len(out.getvalue().splitlines()[1]), 240)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    executor._main(["--root", d, "outside", "--json"])
                self.assertEqual(json.loads(out.getvalue())[0]["pid"], 99)
                self.assertNotIn("SECRET", out.getvalue())

    def test_reused_hub_pids_are_not_excluded(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            job = root / "jobs" / "one"
            job.mkdir(parents=True)
            (job / "status.json").write_text(json.dumps({"state": "RUNNING", "pid": 40,
                                                           "started_at": OLD, "supervisor_pid": 30}))
            (root / "supervisor.json").write_text(json.dumps({"pid": 30, "created_at": OLD, "image_name": "python.exe"}))
            later = "2026-10-18T11:30:00+00:00"
            rows = outside_hub.observe(root, [
                {"pid": 30, "ppid": 0, "name": "python.exe", "started": later},
                {"pid": 40, "ppid": 30, "name": "python.exe", "started": later},
                {"pid": 41, "ppid": 40, "name": "claude.exe", "started": later},
            ], NOW)
            self.assertEqual([r["pid"] for r in rows], [41])

    def test_reused_parent_pid_does_not_prove_hub_ancestry(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "supervisor.json").write_text(json.dumps({"pid": 30, "created_at": OLD, "image_name": "python.exe"}))
            child = {"pid": 41, "ppid": 30, "name": "claude.exe", "started": OLD}
            for parent_started in ("2026-10-18T11:30:00+00:00", None):
                parent = {"pid": 30, "ppid": 0, "name": "python.exe", "started": parent_started}
                rows = outside_hub.observe(root, [parent, child], NOW)
                self.assertEqual([r["pid"] for r in rows], [41])
                self.assertEqual(rows[0]["parent_chain"], [])
            # Missing child creation time also cannot establish the edge.
            rows = outside_hub.observe(root, [{"pid": 30, "ppid": 0, "name": "python.exe",
                                               "started": OLD}, {**child, "started": None}], NOW)
            self.assertEqual([r["pid"] for r in rows], [41])
            self.assertEqual(rows[0]["parent_chain"], [])

    def test_reused_intermediate_pid_breaks_ancestry(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "supervisor.json").write_text(json.dumps({"pid": 30, "created_at": OLD, "image_name": "python.exe"}))
            rows = outside_hub.observe(root, [
                {"pid": 30, "ppid": 0, "name": "python.exe", "started": OLD},
                {"pid": 40, "ppid": 30, "name": "python.exe", "started": "2026-10-18T11:30:00+00:00"},
                {"pid": 41, "ppid": 40, "name": "codex.exe", "started": OLD},
            ], NOW)
            self.assertEqual([r["pid"] for r in rows], [41])
            self.assertEqual(rows[0]["parent_chain"], [])

    def test_command_never_discloses_arguments(self):
        with tempfile.TemporaryDirectory() as d:
            command = 'claude --password hunter2 https://alice:secret@example.com -p "private prompt" Bearer abc'
            rows = outside_hub.observe(Path(d), [{"pid": 7, "ppid": 0, "name": "claude.exe",
                                                       "command": command, "started": OLD}], NOW)
            self.assertEqual(rows[0]["command"], "claude.exe <7 args hidden>")
            self.assertNotIn("hunter2", outside_hub.table(rows))
            self.assertNotIn("secret", json.dumps(rows))

    def test_node_entrypoint_only(self):
        self.assertIsNone(outside_hub._agent({"name": "node.exe", "command": "node other.js claude"}))
        self.assertIsNone(outside_hub._agent({"name": "node.exe", "command": "node other.js -p codex.js"}))
        self.assertEqual(outside_hub._agent({"name": "node.exe", "command":
                                             "node C:\\apps\\@anthropic-ai\\claude-code\\cli.js --token x"}), "claude")
        for runtime in ("node.exe", "bun.exe"):
            for option in ("--require", "-r", "--import", "--loader"):
                self.assertIsNone(outside_hub._agent({"name": runtime, "command":
                    f"{runtime} {option} codex.js other.js"}))
                self.assertEqual(outside_hub._agent({"name": runtime, "command":
                    f"{runtime} {option} x.js C:\\apps\\claude-code\\cli.js"}), "claude")
            for option in ("-e", "-p", "--eval", "--print"):
                self.assertIsNone(outside_hub._agent({"name": runtime, "command":
                    f"{runtime} {option} 0 codex.js"}))
                joined = f"{option}=0" if option.startswith("--") else f"{option}0"
                self.assertIsNone(outside_hub._agent({"name": runtime, "command":
                    f"{runtime} {joined} codex.js"}))
            self.assertIsNone(outside_hub._agent({"name": runtime,
                "command": f"{runtime} --require=codex.js other.js"}))
            self.assertEqual(outside_hub._agent({"name": runtime,
                "command": f"{runtime} -- C:\\apps\\claude-code\\cli.js"}), "claude")
            self.assertIsNone(outside_hub._agent({"name": runtime,
                "command": f"{runtime} C:\\apps\\claude-code\\other.js"}))
            self.assertEqual(outside_hub._display({"name": runtime,
                "command": f"{runtime} --require codex.js other.js"}),
                f"{runtime} other.js <3 args hidden>")

    def test_real_terminal_evidence_only(self):
        with tempfile.TemporaryDirectory() as d:
            rows = outside_hub.observe(Path(d), [
                {"pid": 1, "ppid": 0, "name": "powershell.exe"},
                {"pid": 2, "ppid": 1, "name": "claude.exe", "started": OLD},
                {"pid": 3, "ppid": 0, "name": "python.exe"},
                {"pid": 4, "ppid": 3, "name": "codex.exe", "started": OLD},
                {"pid": 5, "ppid": 0, "name": "WindowsTerminal.exe", "started": OLD},
                {"pid": 6, "ppid": 5, "name": "opencode.exe", "started": OLD},
            ], NOW)
            self.assertEqual({r["pid"]: r["kind"] for r in rows}, {2: "unknown", 4: "unknown", 6: "interactive"})

    def test_cim_headless_chain_emits_once(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            rows = [
                {"pid": 10, "ppid": 0, "name": "services.exe", "command": "", "started": OLD},
                {"pid": 11, "ppid": 10, "name": "svchost.exe", "command": "", "started": OLD},
                {"pid": 12, "ppid": 11, "name": "python.exe", "command": "", "started": OLD},
                {"pid": 13, "ppid": 12, "name": "codex.exe", "command": "codex exec", "started": OLD},
            ]
            events = []
            outside_hub.tick(root, rows, NOW, lambda kind, **fields: events.append((kind, fields)))
            outside_hub.tick(root, rows, NOW, lambda kind, **fields: events.append((kind, fields)))
            self.assertEqual([event[0] for event in events], ["OUTSIDE_HUB_LONG_RUN"])
            self.assertEqual(json.loads((root / "outside_hub.json").read_text())["counts"]["codex"]["headless"], 1)

    def test_agent_cli_parent_is_not_terminal_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            processes = [
                {"pid": 10, "ppid": 0, "name": "services.exe", "started": OLD},
                {"pid": 11, "ppid": 10, "name": "claude.exe", "started": OLD},
                {"pid": 12, "ppid": 11, "name": "codex.exe", "started": OLD},
            ]
            observed = {row["pid"]: row for row in outside_hub.observe(root, processes, NOW)}
            self.assertEqual(observed[12]["parent_chain"], [11, 10])
            self.assertEqual(observed[12]["kind"], "headless")
            events = []
            outside_hub.tick(root, processes, NOW, lambda kind, **fields: events.append((kind, fields)))
            self.assertEqual({fields["pid"] for kind, fields in events
                              if kind == "OUTSIDE_HUB_LONG_RUN"}, {11, 12})

            # Traversal still finds a real terminal above the agent CLI.
            processes[0]["name"] = "WindowsTerminal.exe"
            observed = {row["pid"]: row for row in outside_hub.observe(root, processes, NOW)}
            self.assertEqual(observed[12]["kind"], "interactive")

            # Codex is likewise ancestry, not terminal evidence for Claude.
            processes[0]["name"] = "services.exe"
            processes[1]["name"] = "codex.exe"
            processes[2]["name"] = "claude.exe"
            observed = {row["pid"]: row for row in outside_hub.observe(root, processes, NOW)}
            self.assertEqual(observed[12]["kind"], "headless")

    def test_cim_terminal_chain_and_missing_parent(self):
        with tempfile.TemporaryDirectory() as d:
            rows = outside_hub.observe(Path(d), [
                {"pid": 1, "ppid": 0, "name": "explorer.exe", "started": OLD},
                {"pid": 2, "ppid": 1, "name": "powershell.exe", "started": OLD},
                {"pid": 3, "ppid": 2, "name": "claude.exe", "started": OLD},
                {"pid": 4, "ppid": 99, "name": "codex.exe", "started": OLD},
            ], NOW)
            self.assertEqual({r["pid"]: r["kind"] for r in rows}, {3: "interactive", 4: "unknown"})

    def test_pid_reuse_requires_image_and_two_second_window(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "supervisor.json").write_text(json.dumps({"pid": 30, "created_at": OLD,
                                                               "image_name": "python.exe"}))
            child = {"pid": 31, "ppid": 30, "name": "codex.exe", "started": OLD}
            for name, started in (("node.exe", OLD), ("python.exe", "2026-10-18T11:00:03+00:00")):
                rows = outside_hub.observe(root, [
                    {"pid": 30, "ppid": 0, "name": name, "started": started}, child], NOW)
                self.assertEqual([r["pid"] for r in rows], [31])
            rows = outside_hub.observe(root, [
                {"pid": 30, "ppid": 0, "name": "python.exe", "started": "2026-10-18T11:00:02+00:00"},
                {**child, "started": "2026-10-18T11:00:02+00:00"}], NOW)
            self.assertEqual(rows, [])

    def test_job_image_identity_and_legacy_record(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            job = root / "jobs" / "one"
            job.mkdir(parents=True)
            (job / "status.json").write_text(json.dumps({"state": "RUNNING", "pid": 40, "started_at": OLD}))
            (job / "launch.json").write_text(json.dumps({"at": OLD, "image_name": "node.exe"}))
            child = {"pid": 41, "ppid": 40, "name": "claude.exe", "started": OLD}
            parent = {"pid": 40, "ppid": 0, "name": "node.exe", "started": OLD}
            self.assertEqual(outside_hub.observe(root, [parent, child], NOW), [])
            self.assertEqual([r["pid"] for r in outside_hub.observe(root, [
                {**parent, "name": "python.exe"}, child], NOW)], [41])
            (job / "launch.json").write_text(json.dumps({"at": OLD}))
            self.assertEqual([r["pid"] for r in outside_hub.observe(root, [parent, child], NOW)], [41])


if __name__ == "__main__":
    unittest.main()
