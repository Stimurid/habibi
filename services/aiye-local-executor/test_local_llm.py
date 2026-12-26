import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import inspect
import os
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import local_llm as ll
import reachability


class LocalLlmLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        logs = patch.object(ll, "LOG_DIR", self.root)
        logs.start()
        self.addCleanup(logs.stop)
        ll._active = 0
        ll._last_used = time.monotonic()
        ram = patch.object(ll, "free_ram_mib", return_value=60000)      # tests must not depend on this machine's free RAM
        ram.start()
        self.addCleanup(ram.stop)
        # never look at (or stop) a real llama-server on this machine's public port from a test
        legacy = patch.object(ll, "legacy_public_server_idle", return_value=None)
        legacy.start()
        self.addCleanup(legacy.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def test_ensure_up_refuses_while_the_ram_is_taken(self):
        with patch.object(ll, "up", return_value=False), patch.object(ll, "free_vram_mib", return_value=11000), \
                patch.object(ll, "free_ram_mib", return_value=12000), patch.object(ll, "_spawn") as spawn:
            with self.assertRaisesRegex(ll.LocalLlmError, "RAM busy: 12000 MiB"):
                ll.ensure_up(timeout=0.05, sleep=lambda s: time.sleep(0.06))
        spawn.assert_not_called()

    def test_ensure_up_waits_for_ram_to_free_up_then_starts(self):
        rams = iter([12000, 40000])
        proc = MagicMock(poll=MagicMock(return_value=None))
        answers = iter([False, False, True])
        with patch.object(ll, "up", side_effect=lambda: next(answers)), patch.object(ll, "free_vram_mib", return_value=11000), \
                patch.object(ll, "free_ram_mib", side_effect=lambda: next(rams)), patch.object(ll, "_spawn", return_value=proc) as spawn:
            self.assertTrue(ll.ensure_up(sleep=lambda s: None))
        spawn.assert_called_once()

    def test_ram_threshold_counts_the_vision_projector_and_can_be_overridden(self):
        with patch.object(ll, "NEED_FREE_RAM_MIB", None):
            with patch.object(ll, "MMPROJ", ""):
                text_only = ll.need_free_ram_mib()
            mm = self.root / "mmproj.gguf"
            mm.write_bytes(b"x")
            with patch.object(ll, "MMPROJ", str(mm)):
                self.assertEqual(ll.need_free_ram_mib() - text_only, 3 * 1024)
        with patch.object(ll, "NEED_FREE_RAM_MIB", 12345):
            self.assertEqual(ll.need_free_ram_mib(), 12345)

    def test_unanswered_slots_check_counts_as_busy(self):
        # a server encoding an image on the CPU can miss the 4 s /slots timeout: it must not be unloaded mid-request
        with patch.object(ll, "_get", side_effect=TimeoutError("timed out")):
            self.assertTrue(ll.request_in_flight())

    def test_two_slots_are_full_only_when_both_are_processing(self):
        with patch.object(ll, "_get", return_value=b'[{"is_processing":true},{"is_processing":false}]'):
            self.assertFalse(ll.slots_full())
            self.assertTrue(ll.request_in_flight())
        with patch.object(ll, "_get", return_value=b'[{"is_processing":true},{"is_processing":true}]'):
            self.assertTrue(ll.slots_full())
        with patch.object(ll, "_get", side_effect=TimeoutError):
            self.assertTrue(ll.slots_full())

    def test_maintenance_expires_and_prevents_idle_unload(self):
        with patch.object(ll, "LOG_DIR", self.root):
            p = self.root / "maintenance.json"
            p.write_text(json.dumps({"expires_at": time.time() + 60}), encoding="utf-8")
            self.assertTrue(ll.maintenance_active())
            with patch.object(ll, "stop") as stop:
                self.assertFalse(ll.unload_if_idle(root=self.root))
                stop.assert_not_called()
            p.write_text(json.dumps({"expires_at": time.time() - 1}), encoding="utf-8")
            self.assertFalse(ll.maintenance_active())

    def test_two_slots_keep_total_context_at_128k(self):
        with patch.object(ll.subprocess, "Popen") as popen, patch.object(ll, "LOG_DIR", self.root), patch("builtins.open", MagicMock()):
            ll._spawn(parallel=2)
        argv = popen.call_args.args[0]
        self.assertEqual(argv[argv.index("-np") + 1], "2")
        self.assertEqual(argv[argv.index("-c") + 1], "131072")
        with patch.object(ll, "PARALLEL", 2):
            self.assertEqual(ll.context_per_slot(), 65536)

    def test_spawn_adds_the_vision_projector_only_when_the_file_exists(self):
        with patch.object(ll.subprocess, "Popen") as popen, patch.object(ll, "LOG_DIR", self.root), patch("builtins.open", MagicMock()):
            with patch.object(ll, "MMPROJ", str(self.root / "missing.gguf")):
                ll._spawn()
            self.assertNotIn("--mmproj", popen.call_args.args[0])
            mm = self.root / "mmproj.gguf"
            mm.write_bytes(b"x")
            with patch.object(ll, "MMPROJ", str(mm)):
                ll._spawn()
            argv = popen.call_args.args[0]
            self.assertEqual(argv[argv.index("--mmproj") + 1], str(mm))
            self.assertIn("--no-mmproj-offload", argv)

    def test_ensure_up_does_nothing_when_the_server_already_answers(self):
        with patch.object(ll, "up", return_value=True), patch.object(ll, "_spawn") as spawn:
            self.assertFalse(ll.ensure_up())
        spawn.assert_not_called()

    def test_ensure_up_starts_the_server_and_waits_for_health(self):
        answers = iter([False, False, False, True])          # initial check, re-check under the lock, one loading poll, then healthy
        proc = MagicMock(poll=MagicMock(return_value=None))
        with patch.object(ll, "up", side_effect=lambda: next(answers)), patch.object(ll, "free_vram_mib", return_value=11000), \
                patch.object(ll, "_spawn", return_value=proc) as spawn:
            self.assertTrue(ll.ensure_up(sleep=lambda s: None))
        spawn.assert_called_once()

    def test_ensure_up_stops_an_idle_pre_arbiter_server_instead_of_loading_a_second_copy(self):
        answers = iter([False, False, True])
        proc = MagicMock(poll=MagicMock(return_value=None))
        with patch.object(ll, "legacy_public_server_idle", return_value=True), patch.object(ll, "stop", return_value=True) as stop, \
                patch.object(ll, "up", side_effect=lambda: next(answers)), patch.object(ll, "free_vram_mib", return_value=11000), \
                patch.object(ll, "_spawn", return_value=proc) as spawn:
            self.assertTrue(ll.ensure_up(sleep=lambda s: None))
        stop.assert_called_once_with(ll.public_port())
        spawn.assert_called_once()

    def test_ensure_up_never_starts_a_second_copy_while_the_pre_arbiter_server_works(self):
        with patch.object(ll, "legacy_public_server_idle", return_value=False), patch.object(ll, "stop") as stop, \
                patch.object(ll, "up", return_value=False), patch.object(ll, "_spawn") as spawn:
            with self.assertRaisesRegex(ll.LocalLlmError, "pre-arbiter"):
                ll.ensure_up(timeout=0.05, sleep=lambda s: time.sleep(0.06))
        stop.assert_not_called()
        spawn.assert_not_called()

    def test_backend_port_is_private_and_public_port_stays_8089(self):
        self.assertEqual(ll.public_port(), 8089)
        if ll.ARBITER:
            self.assertNotEqual(ll._port(), ll.public_port())
            self.assertIn(f":{ll._port()}", ll._origin())

    def test_ensure_up_refuses_while_another_heavy_process_holds_the_gpu(self):
        with patch.object(ll, "up", return_value=False), patch.object(ll, "free_vram_mib", return_value=1800), \
                patch.object(ll, "_spawn") as spawn:
            with self.assertRaisesRegex(ll.LocalLlmError, "GPU busy"):
                ll.ensure_up(timeout=0.05, sleep=lambda s: time.sleep(0.06))
        spawn.assert_not_called()

    def test_ensure_up_reports_a_server_that_dies_while_loading(self):
        proc = MagicMock(poll=MagicMock(return_value=1), returncode=1)
        with patch.object(ll, "up", return_value=False), patch.object(ll, "free_vram_mib", return_value=None), \
                patch.object(ll, "_spawn", return_value=proc):
            with self.assertRaisesRegex(ll.LocalLlmError, "exited with code 1"):
                ll.ensure_up(sleep=lambda s: None)

    def test_a_lease_blocks_the_unload_and_a_quiet_period_allows_it(self):
        with patch.object(ll, "up", return_value=True), patch.object(ll, "request_in_flight", return_value=False), \
                patch.object(ll, "stop", return_value=True) as stop, patch.object(ll, "IDLE_SECONDS", 0.0):
            with ll.lease(self.root, "jx-1"):
                self.assertTrue((self.root / "local-llm-leases" / "jx-1").exists())
                self.assertFalse(ll.unload_if_idle(root=self.root))
            self.assertFalse((self.root / "local-llm-leases" / "jx-1").exists())
            stop.assert_not_called()
            events = []
            self.assertTrue(ll.unload_if_idle(lambda kind, **f: events.append(kind), self.root))
            self.assertEqual(events, ["LOCAL_LLM_UNLOADED"])

    def test_a_marker_from_another_process_blocks_the_unload_and_a_stale_one_does_not(self):
        d = self.root / "local-llm-leases"
        d.mkdir()
        (d / "jx-other").write_text("x")
        with patch.object(ll, "up", return_value=True), patch.object(ll, "request_in_flight", return_value=False), \
                patch.object(ll, "stop", return_value=True), patch.object(ll, "IDLE_SECONDS", 0.0):
            self.assertFalse(ll.unload_if_idle(root=self.root))
            old = time.time() - 7 * 3600
            os.utime(d / "jx-other", (old, old))
            self.assertTrue(ll.unload_if_idle(root=self.root))

    def test_a_marker_of_a_job_that_is_no_longer_running_does_not_block_the_unload(self):
        d = self.root / "local-llm-leases"
        d.mkdir()
        (d / "jx-dead").write_text("x")
        job = self.root / "jobs" / "jx-dead"
        job.mkdir(parents=True)
        (job / "status.json").write_text('{"state": "INTERRUPTED"}')
        self.assertEqual(ll.active_leases(self.root), 0)
        (job / "status.json").write_text('{"state": "RUNNING"}')
        self.assertEqual(ll.active_leases(self.root), 1)

    def test_no_unload_inside_the_idle_window_or_during_a_request(self):
        with patch.object(ll, "up", return_value=True), patch.object(ll, "stop", return_value=True) as stop:
            with patch.object(ll, "IDLE_SECONDS", 3600.0), patch.object(ll, "request_in_flight", return_value=False):
                self.assertFalse(ll.unload_if_idle(root=self.root))
            with patch.object(ll, "IDLE_SECONDS", 0.0), patch.object(ll, "request_in_flight", return_value=True):
                self.assertFalse(ll.unload_if_idle(root=self.root))
        stop.assert_not_called()

    def test_the_idle_window_is_a_minute_and_the_worker_polls_every_15_seconds(self):
        # the hermetic test environment carries no AIYE_LOCAL_LLM_IDLE_SECONDS, so this IS the shipped default
        self.assertEqual(ll.IDLE_SECONDS, 60.0)
        self.assertEqual(inspect.signature(ll.idle_worker).parameters["interval"].default, 15.0)

    def test_the_env_key_still_overrides_the_idle_window(self):
        src = Path(ll.__file__).read_text(encoding="utf-8")
        ns = {"__name__": "local_llm_idle_probe"}
        with patch.dict(os.environ, {"AIYE_LOCAL_LLM_IDLE_SECONDS": "123"}):
            exec(compile(src, ll.__file__, "exec"), ns)
        self.assertEqual(ns["IDLE_SECONDS"], 123.0)

    def test_the_model_is_unloaded_a_minute_after_the_last_job(self):
        with patch.object(ll, "up", return_value=True), patch.object(ll, "request_in_flight", return_value=False), \
                patch.object(ll, "stop", return_value=True) as stop:
            ll._last_used = time.monotonic() - 61.0
            events = []
            self.assertTrue(ll.unload_if_idle(lambda kind, **f: events.append(kind), self.root))
            stop.assert_called_once()
            self.assertEqual(events, ["LOCAL_LLM_UNLOADED"])

    def test_the_model_stays_loaded_before_the_minute_is_up(self):
        with patch.object(ll, "up", return_value=True), patch.object(ll, "request_in_flight", return_value=False), \
                patch.object(ll, "stop", return_value=True) as stop:
            ll._last_used = time.monotonic() - 59.0
            self.assertFalse(ll.unload_if_idle(root=self.root))
        stop.assert_not_called()

    def test_a_held_lease_blocks_the_unload_after_a_minute(self):
        with patch.object(ll, "up", return_value=True), patch.object(ll, "request_in_flight", return_value=False), \
                patch.object(ll, "stop", return_value=True) as stop:
            with ll.lease(self.root, "jx-2"):
                ll._last_used = time.monotonic() - 120.0
                self.assertFalse(ll.unload_if_idle(root=self.root))
        stop.assert_not_called()

    def test_a_request_in_flight_blocks_the_unload_after_a_minute(self):
        with patch.object(ll, "up", return_value=True), patch.object(ll, "request_in_flight", return_value=True), \
                patch.object(ll, "stop", return_value=True) as stop:
            ll._last_used = time.monotonic() - 120.0
            self.assertFalse(ll.unload_if_idle(root=self.root))
        stop.assert_not_called()

    def test_autostart_off_disables_the_unload_and_keeps_the_endpoint_probed(self):
        with patch.dict(os.environ, {"AIYE_LOCAL_LLM_AUTOSTART": "off"}), patch.object(ll, "up", return_value=True), \
                patch.object(ll, "IDLE_SECONDS", 0.0):
            self.assertFalse(ll.unload_if_idle(root=self.root))
            self.assertIn("local", reachability.endpoints())
        self.assertNotIn("local", reachability.endpoints())      # default: on-demand, so "not answering" is not an outage

    def test_idle_worker_stops_with_the_event(self):
        stop = threading.Event()
        t = threading.Thread(target=ll.idle_worker, args=(self.root, stop, None, 0.01))
        t.start()
        stop.set()
        t.join(2)
        self.assertFalse(t.is_alive())

    def test_the_idle_worker_unloads_the_model_once_the_window_has_passed(self):
        stop = threading.Event()
        events = []
        # touch() is neutralised: the worker touches the clock once at its start, which would reset the idle window
        with patch.object(ll, "touch", lambda: None), patch.object(ll, "up", return_value=True), \
                patch.object(ll, "request_in_flight", return_value=False), patch.object(ll, "stop", return_value=True):
            ll._last_used = time.monotonic() - 61.0
            t = threading.Thread(target=ll.idle_worker, args=(self.root, stop, lambda kind, **f: events.append(kind), 0.05))
            t.start()
            deadline = time.time() + 5
            while "LOCAL_LLM_UNLOADED" not in events and time.time() < deadline:
                time.sleep(0.05)
            stop.set()
            t.join(2)
        self.assertIn("LOCAL_LLM_UNLOADED", events)
        self.assertFalse(t.is_alive())


if __name__ == "__main__":
    unittest.main()
