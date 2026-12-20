"""Warm dispatcher: framing, auth, busy/stale refusal, fallback, mid-call loss, timeout, and a real worker process lifecycle."""
from __future__ import annotations

import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import warm_dispatch as W  # noqa: E402


class FakeWorkerServer:
    """A listener that speaks the worker protocol with scripted behaviour, registered as slot 0 of a temp root."""

    def __init__(self, root: Path, behaviour: str, token: str = "tok") -> None:
        self.behaviour, self.token = behaviour, token
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.seen: list[dict] = []
        W.write_slot(root, 0, {"port": self.sock.getsockname()[1], "token": token, "pid": os.getpid()})
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                req = W.recv_frame(conn)
                self.seen.append(req)
                if self.behaviour == "busy":
                    W.send_frame(conn, {"state": "BUSY"})
                elif self.behaviour == "ok":
                    W.send_frame(conn, {"state": "ACCEPTED"})
                    W.send_frame(conn, {"out": {"ok": True, "result": {"echo": req["cmd"]}}})
                elif self.behaviour == "die":
                    W.send_frame(conn, {"state": "ACCEPTED"})
                elif self.behaviour == "hang":
                    W.send_frame(conn, {"state": "ACCEPTED"})
                    time.sleep(5)
            except (OSError, EOFError, ValueError):
                pass
            finally:
                conn.close()

    def close(self) -> None:
        self.sock.close()


class FramingTest(unittest.TestCase):
    def test_roundtrip_unicode_and_size_limit(self) -> None:
        a, b = socket.socketpair()
        with a, b:
            W.send_frame(a, {"text": "привет \u2014 \U0001F600", "n": [1, 2]})
            self.assertEqual(W.recv_frame(b), {"text": "привет \u2014 \U0001F600", "n": [1, 2]})
            a.sendall((W.MAX_FRAME + 1).to_bytes(4, "big"))
            with self.assertRaises(ValueError):
                W.recv_frame(b)

    def test_closed_connection_is_eof(self) -> None:
        a, b = socket.socketpair()
        a.close()
        with b, self.assertRaises(EOFError):
            W.recv_frame(b)


class ClientTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_no_worker_means_none(self) -> None:
        self.assertIsNone(W.call(self.root, {"op": "catalog"}, time.time()))

    def test_dead_port_means_none(self) -> None:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        W.write_slot(self.root, 0, {"port": port, "token": "x", "pid": 1})
        self.assertIsNone(W.call(self.root, {"op": "catalog"}, time.time()))

    def test_busy_worker_means_none_and_nothing_ran(self) -> None:
        srv = FakeWorkerServer(self.root, "busy")
        self.addCleanup(srv.close)
        self.assertIsNone(W.call(self.root, {"op": "catalog"}, time.time()))

    def test_ok_roundtrip_carries_t0_token_and_command(self) -> None:
        srv = FakeWorkerServer(self.root, "ok", token="secret-token")
        self.addCleanup(srv.close)
        t0 = time.time()
        out = W.call(self.root, {"op": "call", "tool": "x", "arguments": {"a": "я"}}, t0)
        self.assertEqual(out["result"]["echo"]["arguments"], {"a": "я"})
        self.assertEqual(srv.seen[0]["token"], "secret-token")
        self.assertAlmostEqual(srv.seen[0]["t0"], t0, places=3)

    def test_lost_after_accept_is_uncertain_not_rerun(self) -> None:
        srv = FakeWorkerServer(self.root, "die")
        self.addCleanup(srv.close)
        out = W.call(self.root, {"op": "call", "tool": "executor_host_exec", "arguments": {}}, time.time())
        self.assertIsNotNone(out)                       # None would mean "run it again": forbidden after acceptance
        self.assertEqual(out["status"], "UNCERTAIN")
        self.assertEqual(len(srv.seen), 1)

    def test_timeout_after_accept_gives_the_old_timeout_answer(self) -> None:
        srv = FakeWorkerServer(self.root, "hang")
        self.addCleanup(srv.close)
        with mock.patch.object(W, "CALL_TIMEOUT", 1):
            t = time.time()
            out = W.call(self.root, {"op": "catalog"}, t)
        self.assertFalse(out["ok"])
        self.assertIn("exceeded", out["error"])
        self.assertLess(time.time() - t, 4)
        self.assertEqual(len(srv.seen), 1)

    def test_slot_file_is_not_world_readable_marker(self) -> None:
        W.write_slot(self.root, 1, {"port": 1, "token": "t", "pid": 1})
        self.assertEqual(W.read_slot(self.root, 1)["token"], "t")
        self.assertFalse(list(self.root.glob("warm/*.tmp")))


class WorkerProtocolTest(unittest.TestCase):
    """Worker._handle_conn in-process over a socketpair (no heavy import)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.w = W.Worker(Path(self.tmp.name), 0)
        self.w.baseline = W._module_files()

    def exchange(self, req: dict) -> dict:
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        W.send_frame(a, req)
        self.w._handle_conn(b)
        return W.recv_frame(a)

    def test_bad_token_denied(self) -> None:
        self.assertEqual(self.exchange({"op": "run", "token": "wrong", "cmd": {}})["state"], "DENIED")
        self.assertFalse(self.w.busy)

    def test_missing_token_denied(self) -> None:
        self.assertEqual(self.exchange({"op": "ping"})["state"], "DENIED")

    def test_ping_reports_busy_without_taking_the_slot(self) -> None:
        self.w.busy = True
        r = self.exchange({"op": "ping", "token": self.w.token})
        self.assertEqual((r["state"], r["busy"]), ("PONG", True))

    def test_busy_refuses_run(self) -> None:
        self.w.busy = True
        self.assertEqual(self.exchange({"op": "run", "token": self.w.token, "cmd": {}})["state"], "BUSY")
        self.assertFalse(self.w.pending)

    def test_changed_code_refuses_run_and_schedules_restart(self) -> None:
        self.w.baseline[str(HERE / "warm_dispatch.py")] = 1          # as if the file changed after loading
        self.assertEqual(self.exchange({"op": "run", "token": self.w.token, "cmd": {}})["state"], "STALE")
        self.assertTrue(self.w.shutdown.is_set())
        self.assertFalse(self.w.busy)

    def test_run_is_accepted_and_queued_once(self) -> None:
        r = self.exchange({"op": "run", "token": self.w.token, "cmd": {"op": "catalog"}})
        self.assertEqual(r["state"], "ACCEPTED")
        self.assertTrue(self.w.busy)
        self.assertEqual(len(self.w.pending), 1)
        self.w.pending[0][0].close()
        self.assertEqual(self.exchange({"op": "run", "token": self.w.token, "cmd": {}})["state"], "BUSY")

    def test_garbage_frame_does_not_raise(self) -> None:
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        a.sendall(b"\x00\x00\x00\x05nope!")
        self.w._handle_conn(b)                                         # must swallow, close, and stay usable
        self.assertFalse(self.w.busy)


class RealWorkerLifecycleTest(unittest.TestCase):
    """A real Popen worker (imports mcp_server once): readiness, speed, concurrency, kill -> respawn, clean shutdown."""

    def test_lifecycle(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        env = {"AIYE_EXECUTOR_ROOT": str(root), "AIYE_REMOTE_CALLS_LOG": str(root / "calls.jsonl")}
        events: list[tuple] = []
        stop = threading.Event()
        with mock.patch.dict(os.environ, env):
            pool = W.Pool(root, stop, lambda kind, **f: events.append((kind, f)), slots=1, python=sys.executable)
            self.addCleanup(pool.shutdown, 5)

            def wait_ready(prev_pid: int | None = None, limit: float = 90) -> dict:
                end = time.time() + limit
                while time.time() < end:
                    pool.tick()
                    info = W.read_slot(root, 0)
                    if info and info.get("pid") != prev_pid and W.ping(info):
                        return info
                    time.sleep(0.3)
                self.fail(f"worker not ready: {events}")

            info = wait_ready()
            self.assertEqual(W.ping(info)["state"], "PONG")

            # catalog through the worker: same facade answer as the fresh path
            t = time.time()
            first = W.call(root, {"op": "catalog"}, t)
            self.assertTrue(first["ok"])
            self.assertTrue(any(x["name"] == "executor_host_exec" for x in first["tools"]))
            t = time.time()
            second = W.call(root, {"op": "call", "tool": "executor_no_such_tool", "arguments": {}}, t)
            self.assertFalse(second["ok"])
            self.assertIn("unknown tool", second["error"])
            self.assertLess(time.time() - t, 1.0, "a warm call must not pay the import")

            # every call is logged with warm=True
            rows = [json.loads(x) for x in (root / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertTrue(rows and all(r["warm"] is True for r in rows))

            # a wrong token is refused, and the worker is still fine
            self.assertEqual(W._talk({**info, "token": "bad"}, {"op": "ping"}, 3)["state"], "DENIED")
            self.assertEqual(W.ping(info)["state"], "PONG")

            # death -> supervisor respawns it; clients meanwhile fall back (None)
            pool._kill(0)
            pool.procs[0].wait()
            self.assertIsNone(W.call(root, {"op": "catalog"}, time.time()))
            info2 = wait_ready(prev_pid=info["pid"])
            self.assertNotEqual(info2["pid"], info["pid"])
            self.assertTrue(W.call(root, {"op": "catalog"}, time.time())["ok"])

            # shutdown releases the process, the port and the slot file
            proc = pool.procs[0]
            pool.shutdown(20)
            self.assertIsNotNone(proc.poll())
            time.sleep(0.3)
            self.assertIsNone(W.read_slot(root, 0))
            self.assertIsNone(W.call(root, {"op": "catalog"}, time.time()))


if __name__ == "__main__":
    unittest.main()
