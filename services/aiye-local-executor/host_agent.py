"""Host agent (variant C). One file, Python stdlib only; runs on Windows, Linux and macOS.

It connects OUT to the hub (agent_hub_server.py) and long-polls for jobs. No inbound port, no shell: it executes only three
operations against the allowlist in its OWN config file, so a compromised hub still cannot make it run arbitrary commands.

  python host_agent.py --hub http://100.64.0.1:8780 --name lenovo --token-file C:\\path\\to\\lenovo.token --config host_agent.json

host_agent.json: {"roots": ["/var/log"], "run": {"disk": "df -h", "uptime": "uptime"}}
Every executed job is appended to <config dir>/host_agent.audit.jsonl (no file contents).
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

MAX_OUT = 20000
HARD_MAX_BYTES = 200000
RUN_TIMEOUT = 30
DENY_NAME = re.compile(
    r"(^|[\\/])(\.env[^\\/]*|id_[a-z0-9]+(\.pub)?|[^\\/]*\.(pem|key|pfx|p12|ppk|kdbx)|authorized_keys|known_hosts|"
    r"[^\\/]*(secret|credential|token|password|passwd|shadow|device\.json)[^\\/]*|\.ssh|\.aws|\.gnupg)([\\/]|$)", re.I)


def _uptime() -> str:
    if os.name == "nt":
        import ctypes
        ms = ctypes.windll.kernel32.GetTickCount64()
        return f"up {ms // 3600000} h"
    try:
        return "up %d s" % float(Path("/proc/uptime").read_text().split()[0])
    except OSError:
        return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def do_status(_cfg, _args) -> tuple[int, str]:
    root = os.path.abspath(os.sep)
    du = shutil.disk_usage(root)
    return 0, (f"{socket.gethostname()}\n{platform.platform()}\n{_uptime()}\n"
               f"disk {root} free {du.free // 2**30} GB of {du.total // 2**30} GB")


def do_read(cfg, args) -> tuple[int, str]:
    path = str(args.get("path", ""))
    if not path or "\x00" in path or len(path) > 400:
        return 2, "bad path"
    if DENY_NAME.search(path):
        return 3, "DENIED secret-like name"
    try:
        real = os.path.realpath(path)
    except OSError:
        return 4, "NOT_FOUND"
    if DENY_NAME.search(real):
        return 3, "DENIED secret-like name"
    sep = os.sep
    roots = [os.path.realpath(r) for r in cfg.get("roots", [])]
    if not any(os.path.normcase(real).startswith(os.path.normcase(r.rstrip(sep)) + sep) for r in roots):
        return 3, "DENIED_OUTSIDE_ROOTS"
    if not os.path.isfile(real):
        return 4, "NOT_FOUND"
    n = max(1, min(int(args.get("max_bytes", 20000)), HARD_MAX_BYTES))
    with open(real, "rb") as f:
        return 0, f.read(n).decode("utf-8", "replace")


def do_run(cfg, args) -> tuple[int, str]:
    cmd = cfg.get("run", {}).get(str(args.get("name", "")))
    if cmd is None:
        return 3, "DENIED not in allowlist"
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=RUN_TIMEOUT)
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    return p.returncode, ((p.stdout or "") + (("\n[stderr] " + p.stderr) if p.returncode and p.stderr else ""))[:MAX_OUT]


OPS = {"status": do_status, "read": do_read, "run": do_run}


def _post(hub: str, path: str, name: str, token: str, body: dict, timeout: float) -> dict:
    req = urllib.request.Request(hub.rstrip("/") + path, data=json.dumps(body).encode(), method="POST", headers={
        "Content-Type": "application/json", "X-Agent-Host": name, "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hub", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--config", required=True)
    a = ap.parse_args()
    token = Path(a.token_file).read_text(encoding="utf-8").strip()
    audit = Path(a.config).with_suffix(".audit.jsonl")
    backoff = 2
    while True:
        try:
            cfg = json.loads(Path(a.config).read_text(encoding="utf-8"))  # re-read: allowlist edits apply without restart
            resp = _post(a.hub, "/poll", a.name, token, {}, 40)
            backoff = 2
            job = resp.get("job")
            if not job:
                continue
            fn = OPS.get(job.get("op"))
            code, out = fn(cfg, job.get("args") or {}) if fn else (3, "DENIED unknown op")
            with audit.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "op": job.get("op"),
                                    "target": str((job.get("args") or {}).get("path") or (job.get("args") or {}).get("name") or ""),
                                    "code": code, "bytes": len(out)}) + "\n")
            _post(a.hub, "/result", a.name, token, {"id": job["id"], "code": code, "output": out[:MAX_OUT]}, 20)
        except (urllib.error.URLError, OSError, ValueError) as e:
            print(f"hub unreachable ({type(e).__name__}); retry in {backoff}s", file=sys.stderr, flush=True)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)


if __name__ == "__main__":
    main()
