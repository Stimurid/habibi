"""Toy stdio MCP server for tests: echo / pid / slow (progress + cancellation) / stats.

Appends its pid to $TOY_PIDFILE at start so tests can count how many server processes ever existed.
Requests are handled in threads, so a slow call does not block others.
"""
import json
import os
import sys
import threading
import time

lock = threading.Lock()
cancelled: dict = {}          # request id (as the server saw it) -> reason
completed_slow = []
TOOLS = [
    {"name": "echo", "description": "echo text", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}},
    {"name": "pid", "description": "server pid", "inputSchema": {"type": "object"}},
    {"name": "slow", "description": "sleep with progress", "inputSchema": {"type": "object"}},
    {"name": "stats", "description": "cancel stats", "inputSchema": {"type": "object"}},
]


def out(msg):
    with lock:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


def call(mid, params):
    name, args = params.get("name"), params.get("arguments") or {}
    token = (params.get("_meta") or {}).get("progressToken")
    if name == "echo":
        text = args.get("text", "")
    elif name == "pid":
        text = str(os.getpid())
    elif name == "slow":
        total = float(args.get("seconds", 5))
        end = time.time() + total
        step = 0
        while time.time() < end:
            if mid in cancelled:
                return  # cancelled: per spec, no response
            step += 1
            if token is not None:
                out({"jsonrpc": "2.0", "method": "notifications/progress",
                     "params": {"progressToken": token, "progress": step, "total": 100}})
            time.sleep(0.05)
        text = "slow-done"
        completed_slow.append(mid)
    elif name == "stats":
        text = json.dumps({"cancelled": sorted(map(str, cancelled)), "completed": len(completed_slow)})
    else:
        out({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool"}})
        return
    out({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}]}})


def main():
    pidfile = os.environ.get("TOY_PIDFILE")
    if pidfile:
        with open(pidfile, "a") as f:
            f.write(f"{os.getpid()}\n")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        m, mid = msg.get("method"), msg.get("id")
        if m == "initialize":
            out({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": msg["params"]["protocolVersion"], "capabilities": {"tools": {}},
                "serverInfo": {"name": "toy", "version": os.environ.get("TOY_VERSION", "1.0")}}})
        elif m == "tools/list":
            out({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif m == "tools/call":
            threading.Thread(target=call, args=(mid, msg["params"]), daemon=True).start()
        elif m == "notifications/cancelled":
            cancelled[msg["params"]["requestId"]] = msg["params"].get("reason")
        elif m == "ping":
            out({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif mid is not None:
            out({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "no such method"}})


if __name__ == "__main__":
    main()
