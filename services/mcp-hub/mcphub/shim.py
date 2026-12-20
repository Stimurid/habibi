"""mcp-hub-shim <name>: the stdio MCP server an agent launches instead of the real one.

direct mode: runs a lazy ServerRuntime in-process (own child, started on first real call, killed when idle).
hub mode:    bridges stdio to the hub gateway (one shared child for all sessions); lease owner = the agent process.
auto:        hub if the server is `shared` in servers.json and the hub answers, else direct.
"""
from __future__ import annotations

import argparse
import asyncio
import http.client
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import procinfo
from .child import ChildRegistry
from .config import ServerSpec, load_servers, state_dir
from .manifest import ManifestStore
from .mux import Client, ServerRuntime


class StdioClient(Client):
    id = "stdio"

    def __init__(self, out):
        self.out, self._lock = out, threading.Lock()

    async def send(self, msg: dict) -> None:
        data = (json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8")
        with self._lock:
            self.out.write(data)
            self.out.flush()


async def _stdin_lines(inp):
    loop = asyncio.get_running_loop()
    while True:
        line = await loop.run_in_executor(None, inp.readline)
        if not line:
            return
        yield line


async def run_direct(spec: ServerSpec, home, inp=None, out=None, tick: float = 1.0) -> None:
    inp = inp or sys.stdin.buffer
    out = out or sys.stdout.buffer
    rt = ServerRuntime(spec, ManifestStore(home / "manifests"), log_dir=home / "logs",
                       registry=ChildRegistry(home / "children"))
    client = StdioClient(out)
    rt.attach(client)

    async def idler():
        while True:
            await asyncio.sleep(tick)
            await rt.tick()

    idle_task = asyncio.create_task(idler())
    tasks: set[asyncio.Task] = set()
    try:
        async for line in _stdin_lines(inp):
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            t = asyncio.create_task(rt.handle(client, msg))  # concurrent: a slow call must not block pings/cancels
            tasks.add(t)
            t.add_done_callback(tasks.discard)
    finally:
        idle_task.cancel()
        await rt.detach(client)
        await rt.stop("stdin_closed")


# ---- hub bridge --------------------------------------------------------------------------------------------
def read_hub_info(home) -> dict | None:
    try:
        info = json.loads((home / "hub.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return info if procinfo.is_same_process(info.get("pid", 0), info.get("ctime")) else None


class HubBridge:
    def __init__(self, name: str, info: dict, out):
        self.name, self.info, self.out = name, info, out
        self.sid: str | None = None
        self.init_msg: dict | None = None
        self.lock, self.out_lock = threading.Lock(), threading.Lock()
        owner = procinfo.find_owner()
        self.owner = {"X-MCP-Owner-Pid": str(owner[0]), "X-MCP-Owner-Ctime": str(owner[1])} if owner else {}

    def _post(self, msg: dict, timeout: float | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.info["port"], timeout=timeout)
        hdr = {"Authorization": f"Bearer {self.info['token']}", "Content-Type": "application/json",
               "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18", **self.owner}
        if self.sid:
            hdr["Mcp-Session-Id"] = self.sid
        conn.request("POST", f"/mcp/{self.name}", json.dumps(msg), hdr)
        return conn, conn.getresponse()

    def emit(self, msg: dict) -> None:
        with self.out_lock:
            self.out.write((json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8"))
            self.out.flush()

    def handle(self, msg: dict) -> None:
        mid, method = msg.get("id"), msg.get("method")
        if method == "initialize":
            self.init_msg, self.sid = msg, None
        try:
            self._send(msg, retry=True)
        except Exception as e:
            if mid is not None:
                self.emit({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": f"hub unreachable: {e}"}})

    def _send(self, msg: dict, retry: bool) -> None:
        conn, resp = self._post(msg)
        try:
            if resp.status == 404 and retry and self.init_msg and msg.get("method") != "initialize":
                resp.read()
                with self.lock:  # hub restarted / lease expired: transparently open a new session
                    c2, r2 = self._post({**self.init_msg, "id": "re-init"})
                    self.sid = r2.getheader("Mcp-Session-Id") or self.sid
                    r2.read()
                    c2.close()
                    c3, r3 = self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
                    r3.read()
                    c3.close()
                return self._send(msg, retry=False)
            if resp.status == 202:
                return
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            if msg.get("method") == "initialize":
                self.sid = resp.getheader("Mcp-Session-Id")
            if "text/event-stream" in (resp.getheader("Content-Type") or ""):
                for raw in resp:
                    if raw.startswith(b"data:"):
                        self.emit(json.loads(raw[5:]))
            else:
                self.emit(json.loads(resp.read()))
        finally:
            conn.close()

    def heartbeat_loop(self, every: float = 30.0) -> None:
        while True:
            time.sleep(every)
            if self.sid:
                try:
                    c, r = self._post({"jsonrpc": "2.0", "id": "hb", "method": "ping"}, timeout=10)
                    r.read()
                    c.close()
                except Exception:
                    pass

    def close(self) -> None:
        if self.sid:
            try:
                conn = http.client.HTTPConnection("127.0.0.1", self.info["port"], timeout=5)
                conn.request("DELETE", f"/mcp/{self.name}", headers={
                    "Authorization": f"Bearer {self.info['token']}", "Mcp-Session-Id": self.sid})
                conn.getresponse().read()
                conn.close()
            except Exception:
                pass


def run_hub_bridge(name: str, info: dict, inp=None, out=None) -> None:
    inp, out = inp or sys.stdin.buffer, out or sys.stdout.buffer
    bridge = HubBridge(name, info, out)
    threading.Thread(target=bridge.heartbeat_loop, daemon=True).start()
    pool = ThreadPoolExecutor(max_workers=16)
    try:
        for line in inp:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            pool.submit(bridge.handle, msg)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
        bridge.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="mcp-hub-shim")
    ap.add_argument("name")
    ap.add_argument("--config")
    ap.add_argument("--mode", choices=["auto", "direct", "hub"], default="auto")
    a = ap.parse_args(argv)
    home = state_dir()
    spec = load_servers(a.config)[a.name]
    info = read_hub_info(home) if a.mode in ("auto", "hub") else None
    if a.mode == "hub" or (a.mode == "auto" and spec.mode == "shared" and info):
        if not info:
            sys.stderr.write("mcp-hub-shim: hub is not running\n")
            return 2
        run_hub_bridge(a.name, info)
    else:
        asyncio.run(run_direct(spec, home))
    return 0


if __name__ == "__main__":
    sys.exit(main())
