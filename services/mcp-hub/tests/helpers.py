import http.client
import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

from mcphub import procinfo
from mcphub.config import ServerSpec

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
TOY = str(HERE / "toy_server.py")


def toy_spec(tmp: Path, name="toy", mode="shared", idle_ttl=1.0, version="1.0") -> ServerSpec:
    return ServerSpec(name=name, command=sys.executable, args=[TOY], mode=mode, stateless=True, idle_ttl=idle_ttl,
                      env={"TOY_PIDFILE": str(tmp / "pids.txt"), "TOY_VERSION": version, "PYTHONUTF8": "1"})


def write_config(tmp: Path, spec: ServerSpec) -> Path:
    p = tmp / "servers.json"
    p.write_text(json.dumps({"servers": {spec.name: {
        "command": spec.command, "args": spec.args, "env": spec.env, "mode": spec.mode,
        "stateless": spec.stateless, "idle_ttl": spec.idle_ttl}}}), encoding="utf-8")
    return p


def spawned_pids(tmp: Path) -> list[int]:
    try:
        return [int(x) for x in (tmp / "pids.txt").read_text().split()]
    except OSError:
        return []


def alive_pids(tmp: Path) -> list[int]:
    return [p for p in spawned_pids(tmp) if procinfo.create_time(p) is not None]


def wait_until(pred, timeout=10.0, step=0.05):
    import time
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


def rpc(port, token, name, msg, sid=None, owner=True, timeout=30):
    """One POST to the gateway. Returns (status, session id, [messages])."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    hdr = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
           "Accept": "application/json, text/event-stream"}
    if sid:
        hdr["Mcp-Session-Id"] = sid
    if owner:
        hdr["X-MCP-Owner-Pid"] = str(os.getpid())
    conn.request("POST", f"/mcp/{name}", json.dumps(msg), hdr)
    r = conn.getresponse()
    body = r.read()
    msgs = []
    if r.status == 200 and body:
        if "text/event-stream" in (r.getheader("Content-Type") or ""):
            msgs = [json.loads(l[5:]) for l in body.split(b"\n") if l.startswith(b"data:")]
        else:
            msgs = [json.loads(body)]
    conn.close()
    return r.status, r.getheader("Mcp-Session-Id") or sid, msgs


def text_of(msg):
    return msg["result"]["content"][0]["text"]


class StdioProc:
    """A shim process driven over stdio, with a reader thread so reads can time out."""

    def __init__(self, home: Path, name: str, mode="auto", config: Path | None = None):
        env = {**os.environ, "MCP_HUB_HOME": str(home), "PYTHONPATH": str(ROOT), "PYTHONUTF8": "1"}
        argv = [sys.executable, "-m", "mcphub.shim", name, "--mode", mode]
        if config:
            argv += ["--config", str(config)]
        self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self._id = 0

    def _read(self):
        for line in self.p.stdout:
            self.q.put(json.loads(line))
        self.q.put(None)

    def send(self, method, params=None, notify=False):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            self._id += 1
            msg["id"] = self._id
        self.p.stdin.write((json.dumps(msg) + "\n").encode())
        self.p.stdin.flush()
        return msg.get("id")

    def call(self, method, params=None, timeout=30):
        mid = self.send(method, params)
        while True:
            m = self.q.get(timeout=timeout)
            if m is None:
                raise EOFError("shim closed")
            if m.get("id") == mid:
                return m

    def handshake(self):
        r = self.call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "t", "version": "0"}})
        self.send("notifications/initialized", notify=True)
        return r

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(10)
        except Exception:
            self.p.kill()
