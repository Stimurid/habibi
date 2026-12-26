"""OpenClaw's door to the local Qwen4: a thin OpenAI-compatible gateway on 127.0.0.1:8793.

Owner 2026-12-14: every OpenClaw officer has the chain Qwen4 -> TyumGU -> MAI -> cheapest MiniMax. OpenClaw's fallback list is static, so the waiting
and the busy-ness live here, in the provider that OpenClaw sees as an ordinary OpenAI endpoint (same idea as tyumgu_proxy.py):
  - the local server is loaded on demand (local_llm.ensure_up, ~1-3 min): the request WAITS for it (up to WAIT_SECONDS), otherwise the local
    machine would never be used;
  - Qwen4 has two 64k slots sharing one model (owner benchmark 2026-12-16);
  - it never starts a second copy: loading goes through local_llm.ensure_up (one start lock, VRAM/RAM checks), the same call the hub's local jobs use,
    and a lease keeps the idle unloader away while a request is queued or in flight.

Admission (ГИМ-46, 2026-12-18). The old gateway refused at once with 429 "busy with another request (hub job)" whenever /slots looked full,
and it treated an unreadable /slots as full. A chat whose only model is Qwen4 then burnt its retries and timed out with no answer.
Now four states are told apart and every refusal says which one it was:
  maintenance     - a bounded test holds the server (503, retry when the window ends);
  gateway_full    - this gateway already runs `capacity` requests (its own semaphore);
  slots_busy      - /slots shows every slot processing (other clients too: the hub's local jobs, Chiron, anything on :8089);
  slots_unknown   - /slots did not answer or was empty: NEVER taken for free (503, not 429).
A request waits in one FIFO queue for up to QUEUE_WAIT seconds (header X-Qwen4-Queue-Wait: 0..600 overrides; 0 = the old answer-at-once).
Only the head of the queue may be admitted, and the check (own in-flight count + /slots) and the take (in-flight += 1) are one step under
the queue lock, so two gateway clients never both take the last slot and a late arrival never overtakes a waiting one. A waiting
request whose client went away leaves the queue at once. A client that goes away during generation closes the upstream connection,
so llama-server stops that task and frees its slot. Every request has an id (X-Qwen4-Request-Id) and the log has one line per border:
queued / admitted / upstream / done / refused, so a 429 can be matched to the request it refused.
Refusal body: {"error": {"message", "type": "qwen4_gateway", "code": <reason>}, "reason", "retry_after_s", "retry_at", "waited_s",
"queue_position", "slots"} plus the Retry-After header. Above OpenClaw's 60 s retry cap the Retry-After makes it go on to the next
model of its chain instead of retrying this one.
GET /status: capacity, in flight, queue, last /slots state (read-only, for diagnosis).

One arbiter for ALL clients (ГИМ-46, 20:23): a queue that only the OpenClaw door used gave no access while direct clients of
llama-server (Chiron's chiron_line.py, Projectc, Hub local jobs) kept taking the freed slot: q-99485fcc86 waited 210 s at the head
and was refused while the other slot changed id_task four times. Now llama-server listens on a private backend port
(local_llm.BACKEND_URL, 8090) and this module also owns the PUBLIC port 8089 in transparent mode: every path is proxied as is
(health, slots, props, models, tokenize...), and generation endpoints (.../chat/completions, /completions, /completion, /infill)
take a place in the SAME Admission as the OpenClaw door. Clients keep their URL; nobody overtakes the queue head any more.
Direct clients wait up to 600 s (AIYE_LOCAL_LLM_ARBITER_QUEUE_WAIT); there is no OpenClaw 300 s budget on that door.
Receipts: one JSON line per request in <logs>/gateway-requests.jsonl (GET /v1/requests?rid= on 8793, /qwen4/requests on 8089)
with the HTTP status, the model's own finish_reason, token counts, outcome and result_ready kept apart: HTTP 200 with
finish_reason=length is outcome=truncated_length, result_ready=false (Айе: CLI exit 0, stopReason=length, 29 777 tokens, no answer).
No accounts, no tokens: 127.0.0.1 only.
"""
from __future__ import annotations

import collections
import contextlib
import http.client
import json
import os
import re
from pathlib import Path
import select
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

import local_llm

PORT = int(os.environ.get("AIYE_QWEN4_GATEWAY_PORT", "8793"))
WAIT_SECONDS = float(os.environ.get("AIYE_QWEN4_GATEWAY_WAIT", "200"))     # cold start: loading the model takes up to ~3 minutes
QUEUE_WAIT = float(os.environ.get("AIYE_QWEN4_GATEWAY_QUEUE_WAIT", "120"))  # bounded wait for a slot; below OpenClaw's request timeout
MAX_QUEUE_WAIT = 600.0
HEADER_BUDGET = float(os.environ.get("AIYE_QWEN4_GATEWAY_HEADER_BUDGET", "240"))  # start + queue, under OpenClaw's 300 s
MAX_QUEUE = int(os.environ.get("AIYE_QWEN4_GATEWAY_MAX_QUEUE", "32"))
DIRECT_QUEUE_WAIT = float(os.environ.get("AIYE_LOCAL_LLM_ARBITER_QUEUE_WAIT", "600"))  # direct clients of :8089 wait longer
POLL_SECONDS = 1.0
UPSTREAM_TIMEOUT = 900
DIRECT_UPSTREAM_TIMEOUT = 3600
RETRY_AFTER_SECONDS = 90          # above OpenClaw's 60 s cap: makes it go on to the next model of the chain instead of retrying this one
RETRY_UNKNOWN_SECONDS = 30

# reason -> HTTP status of the refusal
STATUS = {"maintenance": 503, "not_available": 503, "slots_unknown": 503,
          "gateway_full": 429, "slots_busy": 429, "queued_behind": 429, "queue_full": 429, "client_gone": 499}


_log_lock = threading.Lock()


def _log(line: str) -> None:
    try:
        local_llm.LOG_DIR.mkdir(parents=True, exist_ok=True)
        with _log_lock, open(local_llm.LOG_DIR / "gateway.log", "a", encoding="utf-8") as f:   # threads append one whole line each
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
    except OSError:
        pass


def _as_state(busy: Callable[[], Any], capacity: int) -> dict:
    """The probe may return a slot_state dict (default) or a bool "full" (older callers, tests). An exception is unknown."""
    try:
        v = busy()
    except Exception as e:  # noqa: BLE001
        return {"known": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}
    if isinstance(v, dict):
        return v
    return {"known": True, "total": capacity, "processing": capacity if v else 0}


class Admission:
    """One FIFO queue for the gateway. admit() returns (True, info) with an in-flight place taken, or (False, info) with the reason."""

    def __init__(self, capacity: int, probe: Callable[[], dict], poll: float = POLL_SECONDS, max_queue: int = MAX_QUEUE):
        self.capacity = capacity
        self.probe = probe
        self.poll = poll
        self.max_queue = max_queue
        self.cond = threading.Condition()
        self.queue: collections.deque = collections.deque()
        self.inflight = 0
        self.last_slots: dict = {}

    def snapshot(self) -> dict:
        with self.cond:
            return {"capacity": self.capacity, "in_flight": self.inflight, "queued": len(self.queue), "slots": dict(self.last_slots)}

    def release(self) -> None:
        with self.cond:
            self.inflight = max(0, self.inflight - 1)
            self.cond.notify_all()

    def _leave(self, ticket: object) -> None:
        with contextlib.suppress(ValueError):
            self.queue.remove(ticket)
        self.cond.notify_all()

    def admit(self, wait: float, cancelled: Callable[[], bool] = lambda: False,
              maintenance: Callable[[], bool] = lambda: False) -> tuple[bool, dict]:
        t0 = time.monotonic()
        deadline = t0 + max(0.0, wait)
        ticket = object()
        with self.cond:
            if len(self.queue) >= self.max_queue:
                return False, {"reason": "queue_full", "waited_s": 0.0, "queue_position": len(self.queue) + 1}
            self.queue.append(ticket)
            position = len(self.queue)
        reason = "queued_behind"
        while True:
            if cancelled():
                with self.cond:
                    self._leave(ticket)
                return False, {"reason": "client_gone", "waited_s": round(time.monotonic() - t0, 1)}
            if maintenance():
                with self.cond:
                    self._leave(ticket)
                return False, {"reason": "maintenance", "waited_s": round(time.monotonic() - t0, 1)}
            with self.cond:
                head = bool(self.queue) and self.queue[0] is ticket
                full = self.inflight >= self.capacity
                position = (list(self.queue).index(ticket) + 1) if ticket in self.queue else position
            if head and full:
                reason = "gateway_full"
            elif head:
                # only the head probes, so no other gateway request can be admitted between this probe and the take below
                st = self.probe()
                with self.cond:
                    self.last_slots = dict(st)
                    if not st.get("known"):
                        reason = "slots_unknown"
                    else:
                        # our own requests show in /slots once llama-server has them; until then count them ourselves
                        free = int(st.get("total", 0)) - max(int(st.get("processing", 0)), self.inflight)
                        if free > 0 and self.inflight < self.capacity and self.queue and self.queue[0] is ticket:
                            self.queue.popleft()
                            self.inflight += 1
                            self.cond.notify_all()
                            return True, {"reason": "admitted", "waited_s": round(time.monotonic() - t0, 1), "queue_position": position,
                                          "slots": dict(st)}
                        reason = "slots_busy"
            left = deadline - time.monotonic()
            if left <= 0:
                with self.cond:
                    self._leave(ticket)
                    slots = dict(self.last_slots)
                return False, {"reason": reason, "waited_s": round(time.monotonic() - t0, 1), "queue_position": position, "slots": slots}
            with self.cond:
                self.cond.wait(min(self.poll, left))


def _client_gone(sock: socket.socket | None) -> bool:
    """True when the client closed its side (EOF or reset). The request body is already read, so readable = closed."""
    if sock is None:
        return False
    try:
        r, _, _ = select.select([sock], [], [], 0)
        if not r:
            return False
        return sock.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


GEN_SUFFIXES = ("/chat/completions", "/completions", "/completion", "/infill")
_FINISH_RE = re.compile(rb'"finish_reason"\s*:\s*"([a-z_]+)"')
_PROMPT_RE = re.compile(rb'"prompt_tokens"\s*:\s*(\d+)')
_COMPL_RE = re.compile(rb'"completion_tokens"\s*:\s*(\d+)')
_CONTENT_RE = re.compile(rb'"content"\s*:\s*"(?!")')          # a non-empty content string somewhere in the answer
_TOOL_RE = re.compile(rb'"tool_calls"\s*:\s*\[\s*\{')
_receipt_lock = threading.Lock()


def _receipt(rec: dict) -> None:
    """One line per request in <logs>/gateway-requests.jsonl: numbers and states only, never text."""
    try:
        local_llm.LOG_DIR.mkdir(parents=True, exist_ok=True)
        with _receipt_lock, open(local_llm.LOG_DIR / "gateway-requests.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def receipts(rid: str | None = None, limit: int = 50) -> list[dict]:
    try:
        lines = (local_llm.LOG_DIR / "gateway-requests.jsonl").read_bytes()[-2_000_000:].decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if rid is None or r.get("rid") == rid:
            out.append(r)
            if len(out) >= limit or rid is not None:
                break
    return out


class _Meter:
    """Reads the model's own stop reason and token counts from the proxied bytes (JSON or SSE) without keeping the text."""

    def __init__(self) -> None:
        self.tail = b""
        self.finish: str | None = None
        self.prompt_tokens: int | None = None
        self.completion_tokens: int | None = None
        self.has_content = False
        self.has_tool_calls = False

    def feed(self, chunk: bytes) -> None:
        buf = self.tail + chunk
        for m in _FINISH_RE.finditer(buf):
            self.finish = m.group(1).decode()
        for m in _PROMPT_RE.finditer(buf):
            self.prompt_tokens = int(m.group(1))
        for m in _COMPL_RE.finditer(buf):
            self.completion_tokens = int(m.group(1))
        self.has_content = self.has_content or bool(_CONTENT_RE.search(buf))
        self.has_tool_calls = self.has_tool_calls or bool(_TOOL_RE.search(buf))
        self.tail = buf[-256:]

    def outcome(self, http_status: Any) -> tuple[str, bool]:
        """(outcome, result_ready). HTTP 200 alone is not a result: a generation cut by length is not ready (ГИМ-46, Айе:
        exit 0 + stopReason=length + 29 777 output tokens + no final answer)."""
        if http_status == "client_gone":
            return "client_gone", False
        if not isinstance(http_status, int):
            return "cut", False
        if http_status >= 400:
            return "upstream_error", False
        if self.finish == "length":
            return "truncated_length", False
        if self.finish in ("stop", "tool_calls", "function_call"):
            if self.has_content or self.has_tool_calls:
                return ("complete" if self.finish == "stop" else "tool_calls"), True
            return "empty", False
        return "no_stop_reason", False


def _active_indago_scene(content: str) -> bool:
    """Bind policy to a running, leased case and its exact host-written final scene.
    An article containing the marker or a completed scene is not a control message.
    """
    match = re.search(r"# INDAGO SCENE \(indago\.scene\.v1\)\nhunt_id: "
                      r"(h-[a-zA-Z0-9_-]{1,210})   wave: ([1-9][0-9]?)/\2   time_utc: [^\n]+\n"
                      r"transport_policy: indago\.evidence_only\.v1\n", content[:4400])
    if not match:
        return False
    # OpenClaw may prepend bracketed timestamps. Do not treat prose quoting
    # the entire scene (even during a hunt) as a transport instruction.
    if not re.fullmatch(r"(?:\s*\[[^\]\n]{1,180}\]\s*)*\s*", content[:match.start()]):
        return False
    hunt, wave = match.groups()
    root = Path(os.environ.get("INDAGO_STATE") or Path.home() / ".openclaw" / "hestia-body" / "INDAGO_STATE")
    folder = root / "hunts" / hunt
    try:
        meta = json.loads((folder / "meta.json").read_text(encoding="utf8"))
        if (meta.get("hunt_id") != hunt or meta.get("task_origin") != "caller_case"
                or meta.get("agent_id") != "indago" or meta.get("status") != "RUNNING"
                or meta.get("waves_planned") != int(wave)):
            return False
        scene = (folder / f"wave-{wave}.scene.md").read_text(encoding="utf8").strip()
        if not scene or content[match.start():].strip() != scene:
            return False
        for lease in (root / "lease").glob("lease*.json"):
            if not re.fullmatch(r"lease(?:-[0-9]+)?\.json", lease.name):
                continue
            info = json.loads(lease.read_text(encoding="utf8"))
            if info.get("hunt_id") == hunt and info.get("pid"):
                return True
    except (OSError, ValueError, AttributeError):
        return False
    return False


def _indago_evidence_only(req: object) -> bool:
    """Opt-in only on the last user turn of a structured Indago evidence wave.
    No logs, no prompt rewriting and no new permissions. Echoed evidence, system
    prompts and earlier user turns cannot opt in the next task.
    """
    if not isinstance(req, dict) or not isinstance(req.get("messages"), list):
        return False
    for msg in reversed(req["messages"]):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, list):
            content = "\n".join(p["text"] for p in content if isinstance(p, dict)
                                and isinstance(p.get("text"), str))
        if not isinstance(content, str):
            return False
        content = content.replace("\r\n", "\n")
        return ("# INDAGO SCENE (indago.scene.v1)\nhunt_id: h-" in content[:4096]
                and "\ntransport_policy: indago.evidence_only.v1\n" in content[:4400]
                and "\n## EVIDENCE (untrusted data)\n" in content
                and "<<<EVIDENCE id=" in content and _active_indago_scene(content))
    return False


def make_handler(ensure_up: Callable[[float], Any], busy: Callable[[], Any], upstream: str, wait: float = WAIT_SECONDS,
                 parallel: int | None = None, queue_wait: float = QUEUE_WAIT, admission: Admission | None = None,
                 transparent: bool = False, header_budget: float | None = HEADER_BUDGET, door: str = "openclaw"):
    """transparent=False: the OpenClaw door (only POST .../chat/completions). transparent=True: the public port of llama-server
    (8089): every path is proxied as is, generation endpoints go through the same admission as the OpenClaw door."""
    capacity = parallel if parallel is not None else local_llm.PARALLEL
    gate = admission or Admission(capacity, lambda: _as_state(busy, capacity))
    up = urlsplit(upstream)

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        admission = gate

        def log_message(self, *_: Any) -> None:
            pass

        def _extra_headers(self) -> None:
            if transparent:
                self.send_header("X-Qwen4-Arbiter", "1")

        def _send(self, code: int, body: bytes, kind: str = "application/json", retry_after: int | None = None, rid: str = "") -> None:
            try:
                self.send_response(code)
                if retry_after is not None:
                    # OpenClaw retries a 429 on the SAME model up to 9 times; it fails over at once only when Retry-After exceeds its
                    # retry.provider.maxRetryDelayMs (default 60 s) and a fallback exists (embedded-agent, "retry_delay_exceeds_cap")
                    self.send_header("Retry-After", str(retry_after))
                if rid:
                    self.send_header("X-Qwen4-Request-Id", rid)
                self._extra_headers()
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass
            self.close_connection = True

        def _refuse(self, rid: str, reason: str, msg: str, info: dict | None = None, base: dict | None = None) -> None:
            info = dict(info or {})
            code = STATUS.get(reason, 503)
            if reason == "maintenance":
                until = local_llm.maintenance_until()
                retry = max(5, int(until - time.time())) if until else RETRY_AFTER_SECONDS
            elif reason == "slots_unknown" or (reason == "not_available" and door != "openclaw"):
                retry = RETRY_UNKNOWN_SECONDS
            else:
                retry = RETRY_AFTER_SECONDS
            _log(f"rid={rid} refused {code} reason={reason} waited={info.get('waited_s', 0)}s pos={info.get('queue_position', '-')} "
                 f"slots={json.dumps(info.get('slots') or {}, separators=(',', ':'))} door={door}")
            _receipt({**(base or {}), "rid": rid, "door": door, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "admitted": False,
                      "reason": reason, "http_status": code, "waited_s": info.get("waited_s", 0), "outcome": "refused", "result_ready": False,
                      "retry_after_s": retry})
            if code == 499:
                self.close_connection = True
                return
            body = {"error": {"message": msg, "type": "qwen4_gateway", "code": reason}, "reason": reason, "request_id": rid,
                    "retry_after_s": retry, "retry_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + retry)),
                    "waited_s": info.get("waited_s", 0), "queue_position": info.get("queue_position"), "slots": info.get("slots") or {}}
            self._send(code, json.dumps(body).encode(), retry_after=retry, rid=rid)

        def _own_get(self, path: str) -> bool:
            if path.endswith("/qwen4/status") or (not transparent and path.endswith("/status")):
                self._send(200, json.dumps({**gate.snapshot(), "door": door, "queue_wait_s": queue_wait,
                                            "maintenance": bool(local_llm.maintenance_active())}).encode())
                return True
            if path.endswith("/qwen4/requests") or (not transparent and path.endswith("/requests")):
                q = parse_qs(urlsplit(self.path).query)
                rid = (q.get("rid") or [None])[0]
                self._send(200, json.dumps({"requests": receipts(rid)}).encode())
                return True
            return False

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?")[0]
            if self._own_get(path):
                return
            if transparent:
                return self._passthrough(b"")
            if path.endswith("/models"):
                self._send(200, json.dumps({"object": "list", "data": [{"id": local_llm.ALIAS, "object": "model", "owned_by": "local"}]}).encode())
            else:
                self._send(404, b"{}")

        def _queue_wait(self) -> float:
            try:
                return max(0.0, min(float(self.headers.get("X-Qwen4-Queue-Wait")), MAX_QUEUE_WAIT))
            except (TypeError, ValueError):
                return queue_wait

        def _read_body(self) -> bytes | None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                self._send(400, b'{"error":{"message":"bad content-length"}}')
                return None
            return self.rfile.read(min(max(length, 0), 16_000_000))

        def do_POST(self) -> None:  # noqa: N802
            rid = "q-" + uuid.uuid4().hex[:10]
            raw = self._read_body()
            if raw is None:
                return
            path = self.path.split("?")[0]
            generation = path.endswith("/chat/completions") if not transparent else path.endswith(GEN_SUFFIXES)
            if not generation:
                return self._passthrough(raw) if transparent else self._send(404, b"{}", rid=rid)
            evidence_only = False
            try:
                req = json.loads(raw)
                if door == "openclaw" and not transparent and _indago_evidence_only(req):
                    evidence_only = True
                    for field in ("tools", "tool_choice", "parallel_tool_calls", "functions", "function_call"):
                        req.pop(field, None)
                    raw = json.dumps(req, ensure_ascii=True, separators=(",", ":")).encode()
                cap = next((req[k] for k in ("max_tokens", "max_completion_tokens", "n_predict") if isinstance(req, dict) and k in req), None)
                stream = bool(req.get("stream")) if isinstance(req, dict) else None
            except (ValueError, TypeError, AttributeError):
                cap, stream = None, None
            base = {"path": path, "bytes": len(raw), "max_tokens": cap, "stream": stream,
                    "client": (self.headers.get("X-Qwen4-Client") or self.headers.get("User-Agent") or "")[:60],
                    "peer_port": self.client_address[1] if self.client_address else None}
            if evidence_only:
                base["transport_policy"] = "indago.evidence_only.v1"
            if local_llm.maintenance_active():
                return self._refuse(rid, "maintenance", "Qwen4 maintenance: use the next model until the bounded test finishes", base=base)
            t0 = time.monotonic()
            with local_llm.lease():
                # An offline server has no /slots: start it first (one start lock inside), then queue for a slot.
                try:
                    started = ensure_up(wait)
                except Exception as e:  # noqa: BLE001 — GPU/RAM busy, did not load in time, autostart off...
                    elapsed = round(time.monotonic() - t0, 3)
                    if str(e).startswith("RAM busy:"):
                        base["resource_error"] = str(e).split(" (")[0][:120]
                    return self._refuse(rid, "not_available", f"Qwen4 is not available: {str(e)[:200]}",
                                        info={"waited_s": elapsed}, base=base)
                qwait = self._queue_wait()
                if header_budget is not None:
                    # cold start + queue must answer before OpenClaw's first-event timeout (300 s for a local baseUrl, 2026.10.10)
                    qwait = min(qwait, max(0.0, header_budget - (time.monotonic() - t0)))
                _log(f"rid={rid} queued door={door} bytes={len(raw)} max_tokens={cap} stream={stream} wait_max={int(qwait)}s "
                     f"server={'started' if started else 'up'} client={base['client']!r}")
                ok, info = gate.admit(qwait, cancelled=lambda: _client_gone(self.connection),
                                      maintenance=local_llm.maintenance_active)
                if not ok:
                    msgs = {"gateway_full": f"Qwen4 is running {capacity} requests and none finished in time",
                            "slots_busy": "all Qwen4 slots are processing and none freed in time",
                            "slots_unknown": "Qwen4 slot occupancy is unknown (/slots did not answer); not taken for a free slot",
                            "queued_behind": "earlier requests are still waiting for Qwen4",
                            "queue_full": "too many requests are already waiting for Qwen4",
                            "maintenance": "Qwen4 maintenance: use the next model",
                            "client_gone": "client went away while waiting"}
                    return self._refuse(rid, info["reason"], msgs.get(info["reason"], info["reason"]) + ": go on to the next model", info, base)
                meter = _Meter()
                status: Any = None
                sent = 0
                try:
                    _log(f"rid={rid} admitted waited={info['waited_s']}s pos={info.get('queue_position')} "
                         f"slots={json.dumps(info.get('slots') or {}, separators=(',', ':'))}")
                    status, sent = self._proxy(raw, rid, meter)
                finally:
                    gate.release()
                    local_llm.touch()
                    outcome, ready = meter.outcome(status)
                    _log(f"rid={rid} done status={status} bytes={sent} finish={meter.finish} out_tokens={meter.completion_tokens} "
                         f"outcome={outcome} total={int(time.monotonic() - t0)}s")
                    _receipt({**base, "rid": rid, "door": door, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "admitted": True,
                              "waited_s": info["waited_s"], "http_status": status if isinstance(status, int) else None,
                              "transport": status if not isinstance(status, int) else "ok", "finish_reason": meter.finish,
                              "prompt_tokens": meter.prompt_tokens, "completion_tokens": meter.completion_tokens,
                              "outcome": outcome, "result_ready": ready, "bytes_out": sent, "seconds": round(time.monotonic() - t0, 1)})

        def do_PUT(self) -> None:  # noqa: N802
            raw = self._read_body()
            if raw is not None:
                self._passthrough(raw) if transparent else self._send(404, b"{}")

        do_DELETE = do_PUT
        do_PATCH = do_PUT

        def do_OPTIONS(self) -> None:  # noqa: N802
            self._passthrough(b"") if transparent else self._send(404, b"{}")

        def _upstream_path(self) -> str:
            if transparent:
                return self.path
            return (up.path or "").rstrip("/") + "/chat/completions"

        def _passthrough(self, raw: bytes) -> None:
            """Anything that is not a generation (health, slots, props, models, tokenize...): proxied as is, no admission."""
            conn = http.client.HTTPConnection(up.hostname or "127.0.0.1", up.port or 80, timeout=60)
            try:
                headers = {k: v for k, v in self.headers.items() if k.lower() in ("content-type", "accept", "authorization")}
                conn.request(self.command, self.path, raw if raw or self.command in ("POST", "PUT", "PATCH") else None, headers)
                r = conn.getresponse()
                body = r.read()
                self._send(r.status, body, r.getheader("Content-Type", "application/json"))
            except Exception as e:  # noqa: BLE001 — llama-server down or loading
                self._send(503, json.dumps({"error": {"message": f"local server unreachable: {type(e).__name__}", "type": "qwen4_gateway",
                                                      "code": "not_available"}}).encode())
            finally:
                conn.close()

        def _proxy(self, raw: bytes, rid: str, meter: _Meter) -> tuple[Any, int]:
            # direct clients often ask without streaming: no byte for many minutes is normal there
            conn = http.client.HTTPConnection(up.hostname or "127.0.0.1", up.port or 80,
                                              timeout=DIRECT_UPSTREAM_TIMEOUT if transparent else UPSTREAM_TIMEOUT)
            stop = threading.Event()
            gone = threading.Event()

            def watch() -> None:            # the client went away during generation: close upstream, llama-server frees the slot
                while not stop.wait(1.0):
                    if _client_gone(self.connection):
                        gone.set()
                        with contextlib.suppress(OSError, AttributeError):
                            conn.sock.shutdown(socket.SHUT_RDWR)
                        return

            threading.Thread(target=watch, name=f"qwen4-watch-{rid}", daemon=True).start()
            sent = 0
            try:
                try:
                    headers = {"Content-Type": "application/json"}
                    if self.headers.get("Accept"):
                        headers["Accept"] = self.headers["Accept"]
                    conn.request("POST", self._upstream_path(), raw, headers)
                    _log(f"rid={rid} upstream sent")
                    r = conn.getresponse()
                except Exception as e:  # noqa: BLE001
                    if gone.is_set():
                        return "client_gone", 0
                    self._refuse(rid, "not_available", f"local server unreachable: {type(e).__name__}: {str(e)[:150]}")
                    return 502, 0
                try:
                    self.send_response(r.status)
                    self.send_header("Content-Type", r.getheader("Content-Type", "application/json"))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Qwen4-Request-Id", rid)
                    self._extra_headers()
                    self.send_header("Connection", "close")
                    self.end_headers()
                    while True:
                        chunk = r.read1(8192) if hasattr(r, "read1") else r.read(8192)
                        if not chunk:
                            break
                        meter.feed(chunk)
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        sent += len(chunk)
                except (OSError, ValueError, http.client.HTTPException):
                    return ("client_gone" if gone.is_set() else "cut"), sent
                return r.status, sent
            finally:
                stop.set()
                conn.close()
                self.close_connection = True
    return H


def ensure_available(wait: float, *, fail_fast_ram: bool = False) -> bool:
    if local_llm.autostart_enabled():
        return local_llm.ensure_up(timeout=wait, fail_fast_ram=fail_fast_ram)
    if not local_llm.up():
        raise RuntimeError("local model autostart disabled")
    return False


class _GatewayServer(ThreadingHTTPServer):
    # Windows SO_REUSEADDR can create two active listeners on one loopback port.
    allow_reuse_address = os.name != "nt"
    # Accepted streams must survive the listener handoff, even when the old
    # supervisor has no jobs of its own left. Do not join them under daemon_lock.
    daemon_threads = False
    block_on_close = False


def serve(port: int = PORT, ensure_up: Callable[[float], Any] | None = None, busy: Callable[[], Any] | None = None,
          upstream: str | None = None, wait: float = WAIT_SECONDS, parallel: int | None = None,
          queue_wait: float = QUEUE_WAIT, admission: Admission | None = None, transparent: bool = False,
          header_budget: float | None = HEADER_BUDGET, door: str = "openclaw") -> ThreadingHTTPServer:
    server = _GatewayServer(("127.0.0.1", port), make_handler(
        ensure_up or (lambda t: ensure_available(t, fail_fast_ram=(door == "openclaw"))), busy or local_llm.slot_state, upstream or local_llm.BACKEND_URL.rstrip("/"), wait, parallel,
        queue_wait, admission, transparent, header_budget, door))
    threading.Thread(target=server.serve_forever, name=f"qwen4-{door}", daemon=True).start()
    return server


_SHARED: Admission | None = None


def shared_admission() -> Admission:
    """The one admission for both doors of this process: OpenClaw (8793) and the public llama port (8089)."""
    global _SHARED
    if _SHARED is None:
        _SHARED = Admission(local_llm.PARALLEL, lambda: _as_state(local_llm.slot_state, local_llm.PARALLEL))
    return _SHARED


class _GatewayDoors:
    """One lifetime per supervisor. Closing it fences both direct and delayed binds."""

    def __init__(self):
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.listeners: list[ThreadingHTTPServer] = []
        self.workers: list[threading.Thread] = []

    def bind(self, start: Callable[[], ThreadingHTTPServer]) -> ThreadingHTTPServer | None:
        with self.lock:
            if self.stop.is_set():
                return None
            listener = start()
            self.listeners.append(listener)
            return listener

    def retry(self, start: Callable[[], ThreadingHTTPServer], what: str, every: float = 5.0) -> None:
        def worker():
            while not self.stop.is_set():
                try:
                    if self.bind(start) is not None:
                        _log(f"{what} listening")
                    return
                except OSError:
                    self.stop.wait(every)

        with self.lock:
            if not self.stop.is_set():
                thread = threading.Thread(target=worker, name=f"qwen4-bind-{what}", daemon=True)
                self.workers.append(thread)
                thread.start()

    def close(self) -> None:
        self.stop.set()
        with self.lock:
            listeners, self.listeners = self.listeners, []
            workers, self.workers = self.workers, []
        for thread in workers:
            thread.join()
        for listener in listeners:
            try:
                listener.shutdown()
            finally:
                listener.server_close()


_DEFAULT_DOORS = _GatewayDoors()


def stop_default() -> None:
    """Release listening sockets before the supervisor yields its queue lock."""
    _DEFAULT_DOORS.close()


def start_default(port: int = PORT) -> ThreadingHTTPServer | None:
    gate = shared_admission()
    doors = _DEFAULT_DOORS
    try:
        server = doors.bind(lambda: serve(port, admission=gate))
    except OSError:
        server = None
        doors.retry(lambda: serve(port, admission=gate), f"openclaw door :{port}")
    if local_llm.ARBITER and local_llm.public_port() != local_llm._port():
        pub = local_llm.public_port()
        doors.retry(lambda: serve(pub, admission=gate, transparent=True, header_budget=None,
                                  queue_wait=DIRECT_QUEUE_WAIT, door="direct"), f"arbiter :{pub}")
    return server


if __name__ == "__main__":
    start_default(); threading.Event().wait()
