"""Supervisor launch and lifecycle contracts; no test starts a real daemon."""
import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

import executor as ex


class SupervisorLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        ex.root_init(self.root)
        ex.HANDOVER.clear()

    def tearDown(self):
        ex.HANDOVER.clear()
        self.tmp.cleanup()

    def events(self):
        return [json.loads(line) for line in (self.root / "logs" / "events.jsonl").read_text().splitlines()]

    def test_handover_retires_qwen_doors_before_unlock(self):
        from contextlib import ExitStack
        import qwen4_gateway
        events = []
        lock = MagicMock()
        lock.__enter__.return_value.release.side_effect = lambda: events.append("unlock")
        ex.json_write(self.root / "handover.request", {"pid": os.getpid() + 1})
        with ExitStack() as stack:
            for obj, name, value in (
                    (ex, "daemon_lock", lock), (ex, "git", "testsha"),
                    (ex.tyumgu_proxy, "start_default", None), (ex.reachability, "start", None),
                    (ex.threading, "Thread", MagicMock()), (ex.dashboard, "start_thread", None),
                    (ex.dashboard, "stop", None), (ex, "recover_state", []),
                    (ex, "interrupt_orphans", None), (ex, "reap", None),
                    (ex, "slot_config", ex.DEFAULT_SLOTS), (ex, "effective_total", 6),
                    (ex, "memory_status", {}), (ex, "gpu_status", {})):
                stack.enter_context(patch.object(obj, name, return_value=value))
            stack.enter_context(patch.object(qwen4_gateway, "start_default",
                                             side_effect=lambda: events.append("start")))
            stack.enter_context(patch.object(qwen4_gateway, "stop_default",
                                             side_effect=lambda: events.append("retired")))
            ex.daemon(self.root, takeover=True)
        self.assertEqual(events, ["start", "retired", "unlock"])

    def heartbeat(self, pid):
        ex.json_write(self.root / "supervisor.json", {"pid": pid, "status": "RUNNING",
                      "created_at": ex.utc(), "updated_at": ex.utc()})

    def test_utf16_powershell_state_is_read_independent_of_python_utf8_mode(self):
        path = self.root / "supervisor.json"
        payload = {"pid": 42, "status": "RUNNING", "updated_at": ex.utc()}
        for encoding in ("utf-16", "utf-16-be"):
            with self.subTest(encoding=encoding):
                if encoding == "utf-16-be":
                    path.write_bytes(b"\xfe\xff" + json.dumps(payload).encode("utf-16-be"))
                else:
                    path.write_text(json.dumps(payload), encoding=encoding)
                with patch.dict(os.environ, {"PYTHONUTF8": "1"}):
                    self.assertEqual(ex.json_read_safe(path)["pid"], 42)

    def test_detached_launch_waits_for_fresh_heartbeat(self):
        with patch.object(ex.os, "name", "nt"), patch.object(ex, "_launch_via_wmi", return_value=4123) as launch, \
             patch.object(ex, "_pid_alive", return_value=True), patch.object(ex.time, "sleep", side_effect=lambda _: self.heartbeat(4123)):
            self.assertEqual(ex.start_daemon(self.root), 4123)
        launch.assert_called_once_with(self.root, False, False)

    def test_fallback_records_event_and_waits(self):
        child = MagicMock(pid=5423)
        hub_python = ex.supervisor_python()
        with patch.object(ex.os, "name", "nt"), patch.object(ex, "_launch_via_wmi", side_effect=RuntimeError("WMI denied")), \
             patch.object(ex.sys, "executable", "C:/bare-uv/python.exe"), \
             patch.object(ex.subprocess, "Popen", return_value=child) as popen, \
             patch.object(ex, "_pid_alive", return_value=True), \
             patch.object(ex.time, "sleep", side_effect=lambda _: self.heartbeat(5423)):
            self.assertEqual(ex.start_daemon(self.root), 5423)
        self.assertTrue(popen.called)
        self.assertEqual(popen.call_args.args[0][0], hub_python)
        self.assertEqual(self.events()[0]["kind"], "SUPERVISOR_LAUNCH_FALLBACK")

    def test_wmi_command_is_hidden_and_checks_return_value(self):
        response = MagicMock(returncode=0, stdout='{"ReturnValue":0,"ProcessId":32}')
        hub_pythonw = str(Path(ex.supervisor_python()).with_name("pythonw.exe"))
        with patch.object(ex.os, "name", "nt"), patch.object(ex.sys, "executable", "C:/bare-uv/python.exe"), \
             patch.object(Path, "is_file", return_value=True), patch.object(ex.subprocess, "run", return_value=response) as run:
            self.assertEqual(ex._launch_via_wmi(self.root, False), 32)
        self.assertEqual(run.call_args.kwargs["creationflags"], ex.NO_WINDOW)
        self.assertIn("-EncodedCommand", run.call_args.args[0])
        script = base64.b64decode(run.call_args.args[0][-1]).decode("utf-16le")
        self.assertIn(hub_pythonw, script)
        self.assertNotIn("bare-uv", script)

    def test_explicit_hub_python_is_used_for_wmi_launch(self):
        python = self.root / "runtime" / "python.exe"
        python.parent.mkdir()
        python.touch()
        response = MagicMock(returncode=0, stdout='{"ReturnValue":0,"ProcessId":32}')
        with patch.dict(os.environ, {"AIYE_HUB_PYTHON": str(python)}), \
             patch.object(ex.os, "name", "nt"), patch.object(Path, "is_file", return_value=True), \
             patch.object(ex.subprocess, "run", return_value=response) as run:
            self.assertEqual(ex.supervisor_python(), str(python))
            self.assertEqual(ex._launch_via_wmi(self.root, False), 32)
        script = base64.b64decode(run.call_args.args[0][-1]).decode("utf-16le")
        self.assertIn(str(python.with_name("pythonw.exe")), script)

    def test_missing_configured_hub_python_does_not_fall_back_to_the_caller(self):
        with patch.dict(os.environ, {"AIYE_HUB_PYTHON": str(self.root / "missing-python.exe")}), \
             patch.object(ex.os, "name", "nt"), patch.object(ex.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(RuntimeError, "Hub Python unavailable"):
                ex.start_daemon(self.root)
        popen.assert_not_called()

    def test_stop_and_previous_death_have_provenance(self):
        ex.json_write(self.root / "supervisor.json", {"pid": 99, "status": "RUNNING", "updated_at": ex.utc(),
                      "created_at": "2026-10-13T20:00:00+00:00", "parent_pid": 11, "source_sha": "oldsha"})
        (self.root / "stop.request").write_text("stop")
        lock = MagicMock()
        cm = MagicMock()
        cm.__enter__.return_value = lock
        with patch.object(ex, "daemon_lock", return_value=cm), patch.object(ex, "git", return_value="newsha"), \
             patch("qwen4_gateway.start_default"), patch.object(ex.tyumgu_proxy, "start_default", return_value=None), \
             patch.object(ex.reachability, "start"), patch.object(ex.threading, "Thread"), \
             patch.object(ex.dashboard, "start_thread"), patch.object(ex, "recover_state", return_value=[]), \
             patch.object(ex, "interrupt_orphans"), patch.object(ex, "reap"), \
             patch.object(ex, "slot_config", return_value=ex.DEFAULT_SLOTS), \
             patch.object(ex, "effective_total", return_value=6), \
             patch.object(ex, "memory_status", return_value={}), patch.object(ex, "gpu_status", return_value={}):
            ex.daemon(self.root)
        kinds = {row["kind"]: row for row in self.events()}
        self.assertEqual(kinds["SUPERVISOR_PREVIOUS_DIED"]["pid"], 99)
        self.assertEqual(kinds["SUPERVISOR_PREVIOUS_DIED"]["parent_pid"], 11)
        self.assertEqual(kinds["SUPERVISOR_PREVIOUS_DIED"]["source_sha"], "oldsha")
        self.assertEqual(kinds["SUPERVISOR_STOPPED"]["reason"], "stop_request")
        self.assertIn("uptime_s", kinds["SUPERVISOR_STOPPED"])
        hb = ex.json_read(self.root / "supervisor.json")
        self.assertEqual(hb["parent_pid"], os.getppid())
        self.assertTrue(hb["created_at"])


@unittest.skipUnless(os.name == "nt", "WMI is Windows only")
class RealWmiLaunchTests(unittest.TestCase):
    """The mocked tests above passed while the first launcher failed on every real call (WMI 0x80041005 on ProcessStartupInformation, found live
    2026-10-14). This one launches a real stand-in through the real WMI path and checks the property that matters: the parent is not us."""

    def test_the_launched_process_is_a_child_of_wmi_not_of_the_caller(self):
        import subprocess
        import tempfile
        import time
        from pathlib import Path
        d = Path(tempfile.mkdtemp())
        (d / "supervisor_launcher.pyw").write_text("import time; time.sleep(20)\n", encoding="utf-8")

        class FakeSource:
            parent = d
        pid = None
        with patch.object(ex, "SOURCE", FakeSource()):
            pid = ex._launch_via_wmi(Path(tempfile.gettempdir()), False)
        try:
            self.assertGreater(pid, 0)
            time.sleep(0.5)
            parent = subprocess.run(["powershell", "-NoProfile", "-Command",
                                     f"$p=Get-CimInstance Win32_Process -Filter 'ProcessId={pid}'; $p.ParentProcessId; "
                                     "(Get-CimInstance Win32_Process -Filter \"ProcessId=$($p.ParentProcessId)\").Name"],
                                    capture_output=True, text=True, creationflags=ex.NO_WINDOW).stdout.split()
            self.assertNotEqual(int(parent[0]), os.getpid())
            self.assertEqual(parent[1], "WmiPrvSE.exe")
        finally:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, creationflags=ex.NO_WINDOW)


@unittest.skipUnless(os.name == "nt", "console windows are Windows only")
class HiddenConsoleTests(unittest.TestCase):
    """The window storm of 2026-10-14: a console-less supervisor makes every unflagged child open its own console window. Measured live with titled
    children: 9 of 12 visible without a hidden console, 0 of 12 with it. Only the hidden variant runs here (the plain one would flash windows)."""

    def test_the_supervisor_starts_its_children_with_python_exe_not_pythonw(self):
        import hidden_console
        d = Path(tempfile.mkdtemp())
        (d / "pythonw.exe").write_text("", encoding="utf-8")
        self.assertEqual(hidden_console.console_python(str(d / "pythonw.exe")), str(d / "pYthonw.exe".replace("Y", "y")))   # no python.exe beside it: unchanged
        (d / "python.exe").write_text("", encoding="utf-8")
        self.assertEqual(hidden_console.console_python(str(d / "pythonw.exe")), str(d / "python.exe"))
        self.assertEqual(hidden_console.console_python(str(d / "python.exe")), str(d / "python.exe"))
        src = (Path(ex.__file__).with_name("supervisor_launcher.pyw")).read_text(encoding="utf-8")
        self.assertLess(src.index("console_python(sys.executable)"), src.index("import executor"))

    def test_the_launcher_hides_the_console_before_it_imports_the_supervisor(self):
        src = (Path(ex.__file__).with_name("supervisor_launcher.pyw")).read_text(encoding="utf-8")
        self.assertLess(src.index("hide_console()"), src.index("import executor"))

    def test_children_of_a_console_less_process_with_a_hidden_console_open_no_window(self):
        import ctypes
        import subprocess
        import time
        from ctypes import wintypes
        d = Path(tempfile.mkdtemp())
        marker = f"WTEST_{os.getpid()}"
        here = str(Path(ex.__file__).parent).replace("\\", "/")
        script = "\n".join([
            "import sys, subprocess, time",
            f"sys.path.insert(0, r'{here}')",
            "import hidden_console",
            "hidden_console.hide_console()",
            "time.sleep(1.5)",
            "for i in range(6):",
            f"    subprocess.run(['cmd', '/c', 'title {marker}_' + str(i) + '& ping -n 2 127.0.0.1 >nul'], capture_output=True)",
            f"open(r'{d}/done.txt', 'w').write('6')",
            ""])
        (d / "child.pyw").write_text(script, encoding="utf-8")
        user32 = ctypes.windll.user32
        proc_t = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        seen = {}

        def visit(h, _l):
            if user32.IsWindowVisible(h):
                n = user32.GetWindowTextLengthW(h) + 1
                b = ctypes.create_unicode_buffer(n)
                user32.GetWindowTextW(h, b, n)
                if marker in b.value:
                    seen[h] = b.value
            return True
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        self.assertTrue(pythonw.is_file())
        subprocess.Popen([str(pythonw), str(d / "child.pyw")], creationflags=subprocess.DETACHED_PROCESS)
        end = time.time() + 14
        while time.time() < end and not (d / "done.txt").exists():
            user32.EnumWindows(proc_t(visit), 0)
            time.sleep(0.03)
        # Negative control (hide_console stubbed out): this test fails on the NEXT assertion, not this one - without the hidden console the child cannot
        # finish its spawns in time and no titled window is sampled. So the pair discriminates, but the live A/B (9 of 12 visible vs 0 of 12) is what
        # proved the window half.
        self.assertEqual(seen, {}, "children of a console-less process opened visible console windows")
        self.assertTrue((d / "done.txt").exists(), "the child never ran its six spawns: the test would pass vacuously")


if __name__ == "__main__":
    unittest.main()
