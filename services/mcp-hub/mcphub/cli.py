"""mcp-hub CLI: serve | warm | status | ps | clean | install | uninstall | shim."""
from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
from pathlib import Path

from . import procinfo
from .child import ChildRegistry
from .config import load_servers, state_dir
from .hub import Hub
from .manifest import ManifestStore
from .mux import ServerRuntime
from .shim import read_hub_info

TASK_NAME = "mcp-hub"


async def _serve(a) -> None:
    hub = Hub(load_servers(a.config), port=a.port, exit_when_idle=a.exit_when_idle)
    port = await hub.start()
    print(f"mcp-hub listening on 127.0.0.1:{port}, servers: {', '.join(hub.runtimes) or '-'}", flush=True)
    try:
        await hub.stopped.wait()
    finally:
        await hub.close()


async def _warm(a) -> None:
    specs = load_servers(a.config)
    home = state_dir()
    rt = ServerRuntime(specs[a.name], ManifestStore(home / "manifests"), log_dir=home / "logs",
                       registry=ChildRegistry(home / "children"))
    try:
        await rt.ensure_child()
        m = rt.manifest or {}
        print(f"{a.name}: manifest cached, tools={[t['name'] for t in m.get('tools', [])]}")
    finally:
        await rt.stop("warm_done")


def _ps(a) -> int:
    for r in ChildRegistry(state_dir() / "children").records():
        alive = procinfo.is_same_process(r["pid"], r["ctime"])
        by = procinfo.is_same_process(r["by_pid"], r["by_ctime"])
        print(f"{r['server']:14} pid={r['pid']:<7} alive={alive!s:5} recorded_by_alive={by}")
    return 0


def _clean(a) -> int:
    """Only children THIS tool recorded, whose recorder is gone. Dry-run unless --apply. Foreign PIDs never touched."""
    reg = ChildRegistry(state_dir() / "children")
    found = 0
    for r in reg.records():
        child_alive = procinfo.is_same_process(r["pid"], r["ctime"])
        owner_alive = procinfo.is_same_process(r["by_pid"], r["by_ctime"])
        if not child_alive:
            if a.apply:
                reg.remove(r["pid"])
            continue
        if owner_alive:
            continue
        found += 1
        if a.apply:
            ok = procinfo.kill_verified(r["pid"], r["ctime"])
            reg.remove(r["pid"]) if ok else None
            print(f"killed={ok} {r['server']} pid={r['pid']}")
        else:
            print(f"[dry-run] would kill orphan {r['server']} pid={r['pid']} (its recorder pid={r['by_pid']} is gone)")
    if not found:
        print("no orphans of mcp-hub found")
    return 0


def _install_plan(py: str, root: Path) -> list[list[str]]:
    cmd = f'"{py}" -m mcphub serve --exit-when-idle 900'
    return [["schtasks", "/Create", "/TN", TASK_NAME, "/SC", "ONLOGON", "/RL", "LIMITED", "/F",
             "/TR", f'cmd /c "set PYTHONPATH={root}&& {cmd}"']]


def _install(a, uninstall: bool = False) -> int:
    root = Path(__file__).resolve().parent.parent
    plan = ([["schtasks", "/Delete", "/TN", TASK_NAME, "/F"]] if uninstall
            else _install_plan(sys.executable, root))
    for step in plan:
        print(("[dry-run] " if not a.apply else "[run] ") + " ".join(step))
    if not a.apply:
        print("Nothing was changed. Re-run with --apply ONLY after the owner has approved (Scheduled Task).")
        return 0
    return max(subprocess.run(s).returncode for s in plan)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="mcp-hub")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("serve"); p.add_argument("--config"); p.add_argument("--port", type=int, default=0)
    p.add_argument("--exit-when-idle", type=float, default=None)
    p = sub.add_parser("warm"); p.add_argument("name"); p.add_argument("--config")
    sub.add_parser("status"); sub.add_parser("ps")
    p = sub.add_parser("clean"); p.add_argument("--apply", action="store_true")
    for n in ("install", "uninstall"):
        p = sub.add_parser(n); p.add_argument("--dry-run", action="store_true"); p.add_argument("--apply", action="store_true")
    sub.add_parser("shim").add_argument("rest", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    if a.cmd == "serve":
        asyncio.run(_serve(a))
    elif a.cmd == "warm":
        asyncio.run(_warm(a))
    elif a.cmd == "status":
        info = read_hub_info(state_dir())
        print(json.dumps(info and {k: v for k, v in info.items() if k != "token"}) if info else "hub is not running")
    elif a.cmd == "ps":
        return _ps(a)
    elif a.cmd == "clean":
        return _clean(a)
    elif a.cmd in ("install", "uninstall"):
        return _install(a, a.cmd == "uninstall")
    elif a.cmd == "shim":
        from .shim import main as shim_main
        return shim_main(a.rest)
    return 0


if __name__ == "__main__":
    sys.exit(main())
