"""Discovery and readiness of explicitly configured read-only SSH workers."""
from __future__ import annotations

import concurrent.futures
import contextlib
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import threading
import time
from typing import Any

# EXAMPLE HOSTS ONLY. 'lenovo', 'aorustim', 'server1', 'linux-box' are placeholders from the original author's network.
# Replace them with your own machines (name, user, address, key, allowed roots) before use.
# EXAMPLE HOSTS ONLY: placeholders for the original author's machines.
# Add your own (ssh user, address, key, allowed CLIs) in <runtime-root>/hosts.json before use.
DEFAULT_HOSTS = {
    "lenovo": {
        "ssh_user": "Owner", "mac": "00:00:5e:00:53:01",
        "last_ip": "192.0.2.10", "clis": ["codex", "claude", "opencode"],
        "slots": 1, "min_free_gb": 1.5, "enabled": True,
        "workdir": r"D:\aiye-worker", "ssh_key": "~/.ssh/id_ed25519",
        "hostname": "laptop2", "tailnet_ip": "100.64.0.1",
    }
}
CACHE_SECONDS = 60
CONNECT_TIMEOUT = 1
RECONNECT_SECONDS = 300
_cache: dict[tuple[str, str], tuple[float, Any]] = {}
_lock = threading.Lock()


def hosts_path(root: Path) -> Path:
    return Path(root) / "hosts.json"


def load_hosts(root: Path, *, create: bool = True) -> dict[str, dict[str, Any]]:
    path = hosts_path(root)
    if not path.exists():
        if create:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(DEFAULT_HOSTS, ensure_ascii=False, indent=2), encoding="utf-8")
        return json.loads(json.dumps(DEFAULT_HOSTS))
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    return data.get("hosts", data)


def _key_path(value: str) -> str:
    return os.path.expanduser(value)


class Ssh:
    """Small replaceable subprocess boundary. No shell and no inherited secrets."""

    def _base(self, cfg: dict[str, Any], ip: str, program: str = "ssh") -> list[str]:
        target = f'{cfg["ssh_user"]}@{ip}'
        common = ["-o", "BatchMode=yes", "-o", f"ConnectTimeout={CONNECT_TIMEOUT}",
                  "-o", "IdentitiesOnly=yes", "-i", _key_path(cfg["ssh_key"])]
        return [program, *common, target]

    def run(self, cfg: dict[str, Any], ip: str, command: str, timeout: float = 5) -> subprocess.CompletedProcess[str]:
        prefix = "chcp 65001 >$null; [Console]::OutputEncoding=[Text.UTF8Encoding]::new(); "
        return subprocess.run([*self._base(cfg, ip), prefix + command], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=timeout,
                              shell=False, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)

    def copy_to(self, cfg: dict[str, Any], ip: str, local: Path, remote: str, timeout: float = 15) -> None:
        args = self._base(cfg, ip, "scp")
        # scp target is one argv item; a space in the Windows account name is not split.
        target = args.pop()
        cp = subprocess.run([*args, str(local), f"{target}:{remote}"], capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=timeout,
                            shell=False, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        if cp.returncode:
            raise ConnectionError(cp.stderr[-300:] or f"scp exited {cp.returncode}")

    def copy_from(self, cfg: dict[str, Any], ip: str, remote: str, local: Path, timeout: float = 15) -> None:
        args = self._base(cfg, ip, "scp")
        target = args.pop()
        cp = subprocess.run([*args, f"{target}:{remote}", str(local)], capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=timeout,
                            shell=False, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        if cp.returncode:
            raise ConnectionError(cp.stderr[-300:] or f"scp exited {cp.returncode}")


def tcp_open(ip: str, port: int = 22, timeout: float = 0.55) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def _hostname_ok(cfg: dict[str, Any], ip: str, ssh: Ssh) -> bool:
    if not tcp_open(ip):
        return False
    try:
        got = ssh.run(cfg, ip, "hostname", timeout=2).stdout.strip().lower()
        return got == str(cfg.get("hostname") or "laptop2").lower()
    except (OSError, subprocess.SubprocessError, ConnectionError):
        return False


def neighbor_ips(mac: str) -> list[str]:
    normalized = mac.lower().replace("-", ":")
    commands = [
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "Get-NetNeighbor -AddressFamily IPv4 | Select-Object IPAddress,LinkLayerAddress | ConvertTo-Json -Compress"],
        ["arp", "-a"],
    ]
    for command in commands:
        with contextlib.suppress(OSError, subprocess.SubprocessError, ValueError):
            p = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=3, shell=False, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            found = []
            for ip, seen in re.findall(r"(\d+\.\d+\.\d+\.\d+).*?([0-9a-fA-F]{2}(?:[:-][0-9a-fA-F]{2}){5})", p.stdout):
                if seen.lower().replace("-", ":") == normalized:
                    found.append(ip)
            if found:
                return found
    return []


def local_subnets() -> list[ipaddress.IPv4Network]:
    out: set[ipaddress.IPv4Network] = set()
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        p = subprocess.run(["ipconfig"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=3, shell=False, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        for ip in re.findall(r"IPv4[^:]*:\s*(\d+\.\d+\.\d+\.\d+)", p.stdout):
            addr = ipaddress.ip_address(ip)
            if not (addr.is_loopback or addr.is_link_local):
                out.add(ipaddress.ip_network(f"{ip}/24", strict=False))
    return sorted(out, key=str)


def sweep_candidates(networks: list[ipaddress.IPv4Network], timeout: float = 2.0) -> list[str]:
    addresses = [str(ip) for net in networks for ip in net.hosts()]
    if not addresses:
        return []
    deadline = time.monotonic() + timeout
    found: list[str] = []
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(128, len(addresses)))
    futures = {pool.submit(tcp_open, ip, 22, min(.45, timeout)): ip for ip in addresses}
    try:
        for future in concurrent.futures.as_completed(futures, timeout=max(.01, timeout)):
            if time.monotonic() >= deadline:
                break
            with contextlib.suppress(Exception):
                if future.result():
                    found.append(futures[future])
    except TimeoutError:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return found


def _save_last_ip(root: Path, name: str, ip: str) -> None:
    with _lock:
        data = load_hosts(root)
        data[name]["last_ip"] = ip
        tmp = hosts_path(root).with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, hosts_path(root))


def resolve(root: Path, host: str, *, ssh: Ssh | None = None,
            neighbor_fn=neighbor_ips, subnet_fn=local_subnets, sweep_fn=sweep_candidates,
            now: float | None = None) -> dict[str, Any]:
    now = time.monotonic() if now is None else now
    key = (str(Path(root)), host)
    cached = _cache.get(key)
    if cached and now - cached[0] < CACHE_SECONDS:
        return dict(cached[1])
    cfg = load_hosts(root).get(host)
    if not cfg:
        raise ValueError(f"unknown remote host: {host}")
    if not cfg.get("enabled", False):
        result = {"host": host, "ready": False, "ip": None, "found_by": None, "reason": "disabled"}
        _cache[key] = (now, result)
        return result
    ssh = ssh or Ssh()
    # The LAN address changes at every wake-up (DHCP). The tailnet address (Tailscale, config `tailnet_ip`) does not, so it is tried before the slow
    # subnet sweep (owner 2026-12-03: "a dynamic IP is a normal situation, not a reason to stop"); its host key must be in known_hosts.
    stages = [("last_ip", [cfg.get("last_ip")]), ("neighbor", neighbor_fn(cfg["mac"])), ("tailnet", [cfg.get("tailnet_ip")])]
    for found_by, candidates in stages:
        for ip in [x for x in candidates if x]:
            if _hostname_ok(cfg, ip, ssh):
                result = {"host": host, "ready": True, "ip": ip, "found_by": found_by, "reason": "hostname verified"}
                if ip != cfg.get("last_ip") and found_by != "tailnet":        # last_ip stays the LAN address (fast path when the machine is next door)
                    _save_last_ip(root, host, ip)
                _cache[key] = (now, result)
                return dict(result)
    for ip in sweep_fn(subnet_fn(), 2.0):
        if _hostname_ok(cfg, ip, ssh):
            result = {"host": host, "ready": True, "ip": ip, "found_by": "sweep", "reason": "hostname verified"}
            _save_last_ip(root, host, ip)
            _cache[key] = (now, result)
            return dict(result)
    result = {"host": host, "ready": False, "ip": None, "found_by": None, "reason": "not reachable or hostname mismatch"}
    _cache[key] = (now, result)
    return dict(result)


def free_gb(root: Path, host: str, *, ssh: Ssh | None = None, resolved: dict[str, Any] | None = None,
            now: float | None = None) -> float | None:
    now = time.monotonic() if now is None else now
    key = (str(Path(root)), host + ":ram")
    cached = _cache.get(key)
    if cached and now - cached[0] < CACHE_SECONDS:
        return cached[1]
    cfg = load_hosts(root).get(host)
    resolved = resolved or resolve(root, host, ssh=ssh, now=now)
    if not cfg or not resolved.get("ready"):
        return None
    try:
        p = (ssh or Ssh()).run(cfg, resolved["ip"],
            "(Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory", timeout=4)
        value = round(float(re.findall(r"\d+(?:\.\d+)?", p.stdout)[-1]) / 1024 / 1024, 2)
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        value = None
    _cache[key] = (now, value)
    return value


def status(root: Path, host: str, *, ssh: Ssh | None = None) -> dict[str, Any]:
    cfg = load_hosts(root).get(host)
    if not cfg:
        raise ValueError(f"unknown remote host: {host}")
    resolved = resolve(root, host, ssh=ssh)
    ram = free_gb(root, host, ssh=ssh, resolved=resolved) if resolved["ready"] else None
    ready = bool(resolved["ready"] and ram is not None and ram >= float(cfg.get("min_free_gb", 0)))
    reason = resolved["reason"] if not resolved["ready"] else ("free RAM unavailable" if ram is None else
             ("ready" if ready else "low free RAM"))
    return {**resolved, "ready": ready, "free_gb": ram, "clis": cfg.get("clis", []),
            "slots": int(cfg.get("slots", 1)), "min_free_gb": float(cfg.get("min_free_gb", 0)),
            "reason": reason}


def statuses(root: Path, *, ssh: Ssh | None = None) -> list[dict[str, Any]]:
    return [status(root, name, ssh=ssh) for name in load_hosts(root)]
