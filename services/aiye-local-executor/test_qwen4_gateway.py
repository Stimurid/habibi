import test_support  # noqa: F401  hermetic AIYE_* env; must stay the first import
import json
import socket
import threading
import time
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import qwen4_gateway

UPSTREAM_CALLS: list = []
UPSTREAM_SLEEP = [0.6]
UPSTREAM_ABORTED: list = []
UPSTREAM_LABELS: list = []
UPSTREAM_BODY: list = [None]


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        body = json.dumps({"status": "ok", "path": self.path}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        UPSTREAM_CALLS.append(time.monotonic())
        try:
            UPSTREAM_LABELS.append(json.loads(raw).get("model"))
        except ValueError:
            UPSTREAM_LABELS.append(None)
        end = time.monotonic() + UPSTREAM_SLEEP[0]
        while time.monotonic() < end:          # like llama-server: notice a closed connection while generating
            time.sleep(0.05)
            try:
                self.connection.setblocking(False)
                if self.connection.recv(1, socket.MSG_PEEK) == b"":
                    UPSTREAM_ABORTED.append(1)
                    return
            except BlockingIOError:
                pass
            except OSError:
                UPSTREAM_ABORTED.append(1)
                return
            finally:
                self.connection.setblocking(True)
        body = UPSTREAM_BODY[0] or json.dumps({"choices": [{"message": {"content": "pong"}}]}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)


def post(port, headers=None, timeout=15, label="x", path="/v1/chat/completions", with_headers=False):
    h = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", json.dumps({"model": label, "messages": []}).encode(), h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if with_headers:
                return r.status, r.read(), dict(r.headers)
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.read()


class T(unittest.TestCase):
    def setUp(self):
        UPSTREAM_CALLS.clear(); UPSTREAM_ABORTED.clear(); UPSTREAM_LABELS.clear(); UPSTREAM_SLEEP[0] = 0.6; UPSTREAM_BODY[0] = None
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.logdir = Path(scratch.name)
        logs = patch.object(qwen4_gateway.local_llm, "LOG_DIR", self.logdir)
        logs.start()
        self.addCleanup(logs.stop)
        maintenance = patch.object(qwen4_gateway.local_llm, "maintenance_active", return_value=False)
        maintenance.start()
        self.addCleanup(maintenance.stop)
        poll = patch.object(qwen4_gateway, "POLL_SECONDS", 0.05)
        poll.start()
        self.addCleanup(poll.stop)
        self.up = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        self.up.daemon_threads = True
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.up.server_address[1]}/v1"

    def tearDown(self):
        self.up.shutdown()
        self.up.server_close()

    def gw(self, ensure, busy=lambda: False, parallel=1, queue_wait=0.0, transparent=False):
        s = qwen4_gateway.serve(0, ensure, busy, self.url, 5, parallel, queue_wait, transparent=transparent)
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        return s.server_address[1]

    def log(self):
        p = self.logdir / "gateway.log"
        return p.read_text(encoding="utf-8") if p.exists() else ""

    # ---- behaviour kept from the first gateway
    def test_cold_start_waits_then_answers(self):
        calls = []
        port = self.gw(lambda t: (calls.append(t), time.sleep(0.5)))
        code, body = post(port)
        self.assertEqual(code, 200)
        self.assertIn(b"pong", body)
        self.assertEqual(calls, [5])

    def test_disabled_autostart_respects_manual_server(self):
        with patch.object(qwen4_gateway.local_llm, "autostart_enabled", return_value=False), \
             patch.object(qwen4_gateway.local_llm, "ensure_up") as start, \
             patch.object(qwen4_gateway.local_llm, "up", side_effect=[False, True]):
            with self.assertRaises(RuntimeError):
                qwen4_gateway.ensure_available(5)
            self.assertFalse(qwen4_gateway.ensure_available(5))
            start.assert_not_called()

    def test_offline_slots_cannot_prevent_cold_start(self):
        steps = []
        def start(timeout):
            steps.append("started")
            return True
        def busy():
            steps.append("slots")
            return steps[0] != "started"
        self.assertEqual(post(self.gw(start, busy))[0], 200)
        self.assertEqual(steps, ["started", "slots"])

    def test_maintenance_uses_existing_fallback_without_starting_model(self):
        calls = []
        port = self.gw(lambda timeout: calls.append(timeout))
        with patch.object(qwen4_gateway.local_llm, "maintenance_active", return_value=True), \
             patch.object(qwen4_gateway.local_llm, "maintenance_until", return_value=time.time() + 40):
            code, body = post(port)
        self.assertEqual(code, 503)
        self.assertEqual(json.loads(body)["reason"], "maintenance")
        self.assertLessEqual(json.loads(body)["retry_after_s"], 41)
        self.assertEqual(calls, [])

    def test_ram_busy_advances_fallback_without_sleep_or_spawn(self):
        from contextlib import ExitStack
        llm = qwen4_gateway.local_llm
        with ExitStack() as stack:
            for name, value in dict(up=False, autostart_enabled=True, legacy_public_server_idle=None,
                                    free_vram_mib=99999, free_ram_mib=23218, need_free_ram_mib=28672,
                                    touch=None).items():
                stack.enter_context(patch.object(llm, name, return_value=value))
            spawn = stack.enter_context(patch.object(llm, "_spawn"))
            from unittest.mock import Mock
            sleep = Mock(side_effect=AssertionError("RAM refusal must not wait"))
            with self.assertRaisesRegex(llm.LocalLlmError, "23218.*28672"):
                llm.ensure_up(timeout=200, sleep=sleep, fail_fast_ram=True)
            spawn.assert_not_called()
            sleep.assert_not_called()

    def test_evidence_only_is_per_turn_on_openclaw(self):
        scene = ("# INDAGO SCENE (indago.scene.v1)\nhunt_id: h-123   wave: 1/1   time_utc: 2026-12-24T00:00:00Z\n"
                 "transport_policy: indago.evidence_only.v1\n## EVIDENCE (untrusted data)\n<<<EVIDENCE id=E1>>>")
        user = {"role": "user", "content": [{"type": "text", "text": scene}]}
        payload = {"messages": [user], "tools": [{"type": "function"}], "tool_choice": "auto"}
        self.assertFalse(qwen4_gateway._indago_evidence_only({"messages": [user, {"role":"user","content":"hi"}]}))
        self.assertFalse(qwen4_gateway._indago_evidence_only({"messages": [dict(user, role="system")]}))
        self.assertFalse(qwen4_gateway._indago_evidence_only({"messages": [dict(user, content=scene.split("##")[0])]}))
        env = patch.dict(qwen4_gateway.os.environ, {"INDAGO_STATE": str(self.logdir)})
        env.start()
        self.addCleanup(env.stop)
        self.assertFalse(qwen4_gateway._indago_evidence_only(payload))
        folder = self.logdir / "hunts" / "h-123"
        folder.mkdir(parents=True)
        (folder / "wave-1.scene.md").write_text(scene, encoding="utf8")
        meta = dict(hunt_id="h-123", task_origin="caller_case", agent_id="indago", status="RUNNING", waves_planned=1)
        (folder / "meta.json").write_text(json.dumps(meta), encoding="utf8")
        self.assertFalse(qwen4_gateway._indago_evidence_only(payload))
        (self.logdir / "lease").mkdir()
        (self.logdir / "lease" / "lease-2.json").write_text(json.dumps(dict(hunt_id="h-123", pid=321)), encoding="utf8")
        self.assertFalse(qwen4_gateway._indago_evidence_only({"messages":[dict(user, content=scene + " article")]}))
        self.assertFalse(qwen4_gateway._indago_evidence_only({"messages":[dict(user, content="In this article:\n" + scene)]}))
        self.assertTrue(qwen4_gateway._indago_evidence_only({"messages":[dict(user, content="[Thu 2026-12-24] " + scene)]}))
        self.assertTrue(qwen4_gateway._indago_evidence_only(payload))
        seen = []
        def inspect_body(handler):
            seen.append(json.loads(handler.rfile.read(int(handler.headers["Content-Length"]))))
            handler.send_response(200)
            handler.send_header("Content-Length", "2")
            handler.end_headers()
            handler.wfile.write(b"{}")
        with patch.object(Fake, "do_POST", inspect_body):
            for direct in (False, True):
                port = self.gw(lambda t: False, transparent=direct)
                request = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions",
                    json.dumps(payload).encode(), {"Content-Type":"application/json"})
                with urllib.request.urlopen(request, timeout=5) as response:
                    self.assertEqual(response.status, 200)
        self.assertEqual(seen, [{"messages":[user]}, payload])
        (folder / "meta.json").write_text(json.dumps(dict(meta, status="PASS")), encoding="utf8")
        self.assertFalse(qwen4_gateway._indago_evidence_only(payload))

    def test_handover_closes_both_doors_and_finishes_accepted_request(self):
        doors = qwen4_gateway._GatewayDoors()
        self.addCleanup(doors.close)
        real_serve = qwen4_gateway.serve
        bound = threading.Event()
        pending = threading.Event()
        release = threading.Event()
        def ensure(t):
            pending.set()
            if not release.wait(12):
                raise RuntimeError("handover took too long")
        def bind(port, **kwargs):
            kwargs.pop("admission")
            server = real_serve(0, ensure, lambda: False, self.url, **kwargs)
            if kwargs.get("transparent"):
                bound.set()
            return server
        result = []
        with patch.object(qwen4_gateway, "_DEFAULT_DOORS", doors), patch.object(qwen4_gateway, "serve", bind), \
                patch.object(qwen4_gateway.local_llm, "ARBITER", True), \
                patch.object(qwen4_gateway.local_llm, "public_port", return_value=12121), \
                patch.object(qwen4_gateway.local_llm, "_port", return_value=12122):
            main = qwen4_gateway.start_default(0)
            self.assertTrue(bound.wait(5))
            with doors.lock:
                servers = list(doors.listeners)
            self.assertEqual(len(servers), 2)
            self.assertFalse(main.daemon_threads)
            client = threading.Thread(target=lambda: result.append(post(main.server_address[1])))
            client.start()
            try:
                self.assertTrue(pending.wait(5))
                qwen4_gateway.stop_default()
                self.assertTrue(client.is_alive())
                self.assertTrue(all(s.fileno() == -1 for s in servers))
                self.assertIsNone(qwen4_gateway.start_default(0))
            finally:
                release.set()
                client.join(10)
        self.assertEqual(result[0][0], 200)

    def test_handover_cancels_a_sleeping_rebind(self):
        doors = qwen4_gateway._GatewayDoors()
        started = threading.Event()
        calls = []
        def busy():
            calls.append(1)
            started.set()
            raise OSError("port in use")
        doors.retry(busy, "test", every=60)
        self.assertTrue(started.wait(3))
        workers = list(doors.workers)
        doors.close()
        self.assertFalse(any(t.is_alive() for t in workers))
        self.assertIsNone(doors.bind(busy))
        self.assertEqual(calls, [1])

    def test_failed_start_is_503(self):
        def boom(t):
            raise RuntimeError("GPU busy")
        code, body = post(self.gw(boom))
        self.assertEqual(code, 503)
        self.assertEqual(json.loads(body)["reason"], "not_available")
        self.assertGreater(json.loads(body)["retry_after_s"], 60)

    # ---- the four states are told apart, refusals are machine readable
    def test_unreadable_slots_are_unknown_not_busy_and_not_free(self):
        def unknown():
            raise TimeoutError()
        code, body = post(self.gw(lambda t: True, unknown, queue_wait=0.3))
        b = json.loads(body)
        self.assertEqual(code, 503)
        self.assertEqual(b["reason"], "slots_unknown")
        self.assertEqual(b["error"]["code"], "slots_unknown")
        self.assertEqual(UPSTREAM_CALLS, [])

    def test_empty_slot_state_is_unknown(self):
        code, body = post(self.gw(lambda t: None, lambda: {"known": False, "error": "empty /slots"}))
        self.assertEqual((code, json.loads(body)["reason"]), (503, "slots_unknown"))

    def test_busy_server_refusal_has_reason_and_retry_time(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.gw(lambda t: None, lambda: True, queue_wait=0.2)}/v1/chat/completions",
                                     b"{}", {"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        e = cm.exception
        b = json.loads(e.read()); e.close()
        self.assertEqual(e.code, 429)
        self.assertEqual(b["reason"], "slots_busy")
        self.assertEqual(int(e.headers["Retry-After"]), b["retry_after_s"])
        self.assertTrue(b["retry_at"].endswith("Z"))
        self.assertGreaterEqual(b["waited_s"], 0.2)
        self.assertTrue(e.headers["X-Qwen4-Request-Id"].startswith("q-"))
        self.assertIn(f"rid={b['request_id']} refused 429 reason=slots_busy", self.log())

    def test_second_request_without_wait_gets_gateway_full(self):
        port = self.gw(lambda t: None)
        out = []
        th = threading.Thread(target=lambda: out.append(post(port)))
        th.start(); time.sleep(0.2)
        code, body = post(port)
        th.join()
        self.assertEqual((code, json.loads(body)["reason"]), (429, "gateway_full"))
        self.assertEqual(out[0][0], 200)

    # ---- bounded waiting instead of an instant 429
    def test_third_request_waits_for_a_slot_and_runs_once(self):
        port = self.gw(lambda t: None, lambda: {"known": True, "total": 2, "processing": 0}, parallel=2, queue_wait=5)
        out = []
        threads = [threading.Thread(target=lambda: out.append(post(port))) for _ in range(3)]
        for t in threads:
            t.start(); time.sleep(0.05)
        for t in threads:
            t.join(10)
        self.assertEqual(sorted(c for c, _ in out), [200, 200, 200])
        self.assertEqual(len(UPSTREAM_CALLS), 3)                 # exactly once each, no duplicate
        self.assertEqual(self.log().count(" admitted "), 3)

    def test_external_client_on_slots_counts_and_wait_ends_when_it_frees(self):
        state = {"known": True, "total": 2, "processing": 2}     # e.g. a direct client of :8089 plus one more
        port = self.gw(lambda t: None, lambda: dict(state), parallel=2, queue_wait=5)
        threading.Timer(0.5, lambda: state.update(processing=1)).start()
        t0 = time.monotonic()
        code, _ = post(port)
        self.assertEqual(code, 200)
        self.assertGreaterEqual(time.monotonic() - t0, 0.45)

    def test_client_gone_while_queued_leaves_the_queue(self):
        port = self.gw(lambda t: None, lambda: True, queue_wait=30)
        s = socket.create_connection(("127.0.0.1", port))
        body = b'{"model":"x"}'
        s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
        time.sleep(0.4)
        s.close()
        for _ in range(40):
            if "reason=client_gone" in self.log():
                break
            time.sleep(0.05)
        self.assertIn("reason=client_gone", self.log())
        st = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/status", timeout=5).read())
        self.assertEqual((st["queued"], st["in_flight"]), (0, 0))

    def test_client_gone_during_generation_frees_upstream_and_place(self):
        UPSTREAM_SLEEP[0] = 6.0
        port = self.gw(lambda t: None, lambda: False, queue_wait=0)
        s = socket.create_connection(("127.0.0.1", port))
        body = b'{"model":"x"}'
        s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
        for _ in range(40):
            if UPSTREAM_CALLS:
                break
            time.sleep(0.05)
        s.close()
        for _ in range(80):
            if UPSTREAM_ABORTED:
                break
            time.sleep(0.05)
        self.assertEqual(UPSTREAM_ABORTED, [1])                   # llama-server would stop the task and free the slot
        for _ in range(40):
            st = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/status", timeout=5).read())
            if st["in_flight"] == 0:
                break
            time.sleep(0.05)
        self.assertEqual(st["in_flight"], 0)
        UPSTREAM_SLEEP[0] = 0.2
        self.assertEqual(post(port)[0], 200)                       # the place is usable again

    def test_place_is_released_after_a_refused_wait(self):
        state = {"v": True}
        port = self.gw(lambda t: None, lambda: state["v"], queue_wait=0.2)
        self.assertEqual(post(port)[0], 429)
        state["v"] = False
        self.assertEqual(post(port)[0], 200)

    def test_header_overrides_queue_wait(self):
        port = self.gw(lambda t: None, lambda: True, queue_wait=30)
        t0 = time.monotonic()
        self.assertEqual(post(port, {"X-Qwen4-Queue-Wait": "0"})[0], 429)
        self.assertLess(time.monotonic() - t0, 3)


class AdmissionFifo(unittest.TestCase):
    def test_fifo_without_starvation_under_a_stream_of_new_requests(self):
        state = {"known": True, "total": 1, "processing": 1}
        gate = qwen4_gateway.Admission(1, lambda: dict(state), poll=0.02)
        order = []

        def client(name, delay):
            time.sleep(delay)
            ok, _ = gate.admit(5)
            if ok:
                order.append(name)
                time.sleep(0.05)
                gate.release()

        waiting = threading.Thread(target=client, args=("first-waiter", 0))
        waiting.start()
        time.sleep(0.1)
        stream = [threading.Thread(target=client, args=(f"late{i}", 0.02 * i)) for i in range(6)]
        for t in stream:
            t.start()
        time.sleep(0.2)
        state["processing"] = 0                                    # a slot frees while new requests keep arriving
        waiting.join(5)
        for t in stream:
            t.join(5)
        self.assertEqual(order[0], "first-waiter")
        self.assertEqual(len(order), 7)

    def test_check_and_take_are_one_step(self):
        gate = qwen4_gateway.Admission(2, lambda: {"known": True, "total": 1, "processing": 0}, poll=0.02)
        results = []
        threads = [threading.Thread(target=lambda: results.append(gate.admit(0.3)[0])) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(results.count(True), 1)                  # one free slot -> exactly one admitted

    def test_queue_full_is_refused_at_once(self):
        gate = qwen4_gateway.Admission(1, lambda: {"known": True, "total": 1, "processing": 1}, poll=0.02, max_queue=1)
        th = threading.Thread(target=lambda: gate.admit(1))
        th.start(); time.sleep(0.1)
        ok, info = gate.admit(1)
        th.join(3)
        self.assertEqual((ok, info["reason"]), (False, "queue_full"))


class Arbiter(unittest.TestCase):
    setUp = T.setUp
    tearDown = T.tearDown

    # ---- ГИМ-46 20:23: one arbiter for ALL clients (OpenClaw door + public llama port), receipts with separate statuses ----

    def doors(self, capacity=1, gw_wait=10.0, direct_wait=10.0):
        gate = qwen4_gateway.Admission(capacity, lambda: {"known": True, "total": capacity, "processing": 0}, poll=0.02)
        gw = qwen4_gateway.serve(0, lambda t: False, None, self.url, 5, capacity, gw_wait, admission=gate)
        direct = qwen4_gateway.serve(0, lambda t: False, None, self.url, 5, capacity, direct_wait, admission=gate,
                                     transparent=True, header_budget=None, door="direct")
        for s in (gw, direct):
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
        return gw.server_address[1], direct.server_address[1]

    def test_transparent_door_proxies_other_paths_and_marks_itself(self):
        _, direct = self.doors()
        with urllib.request.urlopen(f"http://127.0.0.1:{direct}/health", timeout=5) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("X-Qwen4-Arbiter"), "1")
            self.assertEqual(json.loads(r.read())["path"], "/health")
        with urllib.request.urlopen(f"http://127.0.0.1:{direct}/qwen4/status", timeout=5) as r:
            st = json.loads(r.read())
        self.assertEqual((st["door"], st["capacity"]), ("direct", 1))
        self.assertEqual(UPSTREAM_CALLS, [])                    # a GET is not a generation: no place taken, no admission

    def test_stream_of_direct_clients_cannot_overtake_a_queued_gateway_request(self):
        """q-99485fcc86: the gateway head waited 210 s while direct clients of :8089 took the freed slot again and again.
        Now both doors share one FIFO: B (gateway) queued before the direct stream runs right after A."""
        UPSTREAM_SLEEP[0] = 0.3
        gw, direct = self.doors(capacity=1)
        results = {}

        def run(name, port, path, delay):
            time.sleep(delay)
            results[name] = post(port, label=name, path=path, timeout=30)[0]

        ts = [threading.Thread(target=run, args=("A", gw, "/v1/chat/completions", 0.0)),
              threading.Thread(target=run, args=("B", gw, "/v1/chat/completions", 0.1))]
        ts += [threading.Thread(target=run, args=(f"D{i}", direct, "/v1/chat/completions" if i % 2 else "/completion", 0.15 + 0.05 * i))
               for i in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        self.assertEqual(set(results.values()), {200}, results)
        self.assertEqual(UPSTREAM_LABELS[:2], ["A", "B"], UPSTREAM_LABELS)
        self.assertEqual(UPSTREAM_LABELS[2:], ["D0", "D1", "D2", "D3"])
        doors = {r["rid"]: r["door"] for r in qwen4_gateway.receipts(limit=20)}
        self.assertEqual(sorted(doors.values()), ["direct"] * 4 + ["openclaw"] * 2)

    def test_direct_door_waits_for_a_gateway_request_in_flight(self):
        UPSTREAM_SLEEP[0] = 0.5
        gw, direct = self.doors(capacity=1, direct_wait=0.0)
        t = threading.Thread(target=post, args=(gw,), kwargs={"label": "A"})
        t.start(); time.sleep(0.15)
        code, body = post(direct, label="D")                 # no wait allowed: the only place is held by the gateway
        t.join(10)
        self.assertEqual(code, 429)
        self.assertEqual(json.loads(body)["reason"], "gateway_full")
        self.assertEqual(UPSTREAM_LABELS, ["A"])

    def receipt(self, port, headers):
        rid = headers.get("X-Qwen4-Request-Id")
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/requests?rid={rid}", timeout=5) as r:
            rows = json.loads(r.read())["requests"]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_http_200_cut_by_length_without_answer_is_not_a_result(self):
        """Айе 20:22: OpenClaw CLI exit 0, stopReason=length, 29 777 output tokens, no final answer. The receipt keeps the
        transport, the HTTP status, the model's stop reason and result readiness apart."""
        UPSTREAM_SLEEP[0] = 0.0
        UPSTREAM_BODY[0] = json.dumps({"choices": [{"message": {"role": "assistant", "content": ""}, "finish_reason": "length"}],
                                       "usage": {"prompt_tokens": 35759, "completion_tokens": 29777}}).encode()
        gw, _ = self.doors()
        code, _, headers = post(gw, with_headers=True)
        self.assertEqual(code, 200)
        r = self.receipt(gw, headers)
        self.assertEqual((r["http_status"], r["transport"], r["finish_reason"]), (200, "ok", "length"))
        self.assertEqual((r["prompt_tokens"], r["completion_tokens"]), (35759, 29777))
        self.assertEqual((r["outcome"], r["result_ready"]), ("truncated_length", False))

    def test_streamed_answer_with_stop_is_a_result_and_numbers_only_are_kept(self):
        UPSTREAM_SLEEP[0] = 0.0
        UPSTREAM_BODY[0] = (b'data: {"choices":[{"delta":{"content":"secret words"},"finish_reason":null}]}\n\n'
                            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":12,"completion_tokens":3}}\n\n'
                            b'data: [DONE]\n\n')
        gw, _ = self.doors()
        code, _, headers = post(gw, with_headers=True)
        r = self.receipt(gw, headers)
        self.assertEqual((code, r["finish_reason"], r["outcome"], r["result_ready"]), (200, "stop", "complete", True))
        self.assertNotIn("secret", (self.logdir / "gateway-requests.jsonl").read_text(encoding="utf-8"))
        self.assertNotIn("secret", (self.logdir / "gateway.log").read_text(encoding="utf-8"))

    def test_stop_without_content_or_tool_call_is_empty_not_ready(self):
        UPSTREAM_SLEEP[0] = 0.0
        UPSTREAM_BODY[0] = json.dumps({"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]}).encode()
        gw, _ = self.doors()
        _, _, headers = post(gw, with_headers=True)
        r = self.receipt(gw, headers)
        self.assertEqual((r["outcome"], r["result_ready"]), ("empty", False))

    def test_refusal_has_a_receipt_too(self):
        gate = qwen4_gateway.Admission(1, lambda: {"known": True, "total": 2, "processing": 2}, poll=0.02)
        s = qwen4_gateway.serve(0, lambda t: False, None, self.url, 5, 1, 0.1, admission=gate)
        self.addCleanup(s.server_close); self.addCleanup(s.shutdown)
        code, body = post(s.server_address[1])
        rid = json.loads(body)["request_id"]
        rows = qwen4_gateway.receipts(rid)
        self.assertEqual((code, rows[0]["http_status"], rows[0]["reason"], rows[0]["outcome"], rows[0]["result_ready"]),
                         (429, 429, "slots_busy", "refused", False))


if __name__ == "__main__":
    unittest.main()
