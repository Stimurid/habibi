"""Сборщики источников для тихой карты экосистемы (B6 v1). Только чтение.

Каждый сборщик возвращает {"source", "read_at", "ok", "error", "data"}; разбор вынесен в чистые parse_* (тестируются подставными данными).
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECTS = Path(os.environ.get("ECOMAP_PROJECTS", r"C:\projects"))
PROTEUS_INDEX = Path(os.environ.get("ECOMAP_PROTEUS_INDEX", r"C:\Users\<user>\.aiye\world\index\by_alias.json"))
NOFLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def envelope(source: str, fn):
    t = time.time()
    try:
        return {"source": source, "read_at": t, "ok": True, "error": None, "data": fn()}
    except Exception as e:  # noqa: BLE001 - любая ошибка источника показывается, не скрывается
        return {"source": source, "read_at": t, "ok": False, "error": f"{type(e).__name__}: {e}"[:300], "data": None}


def run(cmd, timeout=20, input_text=None):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, creationflags=NOFLAGS,
                       encoding="utf-8", errors="replace", input=input_text)
    return p.returncode, p.stdout, p.stderr


# ---------- каталог и Proteus ----------

def load_catalog():
    return json.loads((HERE / "catalog.json").read_text(encoding="utf-8"))


def parse_proteus_aliases(index: dict) -> dict:
    """alias(lower) -> entity_id"""
    out = {}
    for e in index.get("entities", []):
        for a in e.get("aliases", []) + [e.get("display_name", ""), e.get("entity_id", "")]:
            if a:
                out.setdefault(a.lower(), e["entity_id"])
    return out


def collect_proteus():
    def f():
        idx = json.loads(PROTEUS_INDEX.read_text(encoding="utf-8"))
        return {"aliases": parse_proteus_aliases(idx), "file_mtime": PROTEUS_INDEX.stat().st_mtime}
    return envelope("proteus-index", f)


# ---------- tailscale ----------

def parse_tailscale(js: dict) -> dict:
    """short hostname(lower) -> {online, last_seen, os, ip}"""
    out = {}
    peers = [js.get("Self")] + list((js.get("Peer") or {}).values())
    for p in peers:
        if not p:
            continue
        name = (p.get("HostName") or p.get("DNSName", "").split(".")[0]).lower()
        out[name] = {"online": bool(p.get("Online")), "last_seen": p.get("LastSeen"), "os": p.get("OS"),
                     "ip": (p.get("TailscaleIPs") or [None])[0]}
    return out


def collect_tailscale():
    def f():
        rc, out, err = run(["tailscale", "status", "--json"], 15)
        if rc != 0:
            raise RuntimeError(err.strip() or f"rc={rc}")
        return parse_tailscale(json.loads(out))
    return envelope("tailscale status", f)


# ---------- порты ----------

def parse_ss(text: str) -> list:
    """`ss -ltn[p]H` -> [{port, addr, proc}] без дублей по порту."""
    seen, res = set(), []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0] != "LISTEN":
            continue
        local = parts[3]
        m = re.match(r"^(.*):(\d+)$", local)
        if not m:
            continue
        addr, port = m.group(1).split("%")[0], int(m.group(2))
        pm = re.search(r'\(\("([^"]+)"', line)
        key = (port)
        if key in seen:
            continue
        seen.add(key)
        res.append({"port": port, "addr": addr, "proc": pm.group(1) if pm else None})
    return sorted(res, key=lambda r: r["port"])


def parse_win_listen(text: str) -> list:
    """JSON-массив {port, addr, proc} от PowerShell."""
    text = text.strip()
    if not text:
        return []
    d = json.loads(text)
    if isinstance(d, dict):
        d = [d]
    seen, res = set(), []
    for r in d:
        p = int(r["port"])
        if p in seen:
            continue
        seen.add(p)
        res.append({"port": p, "addr": r.get("addr"), "proc": r.get("proc")})
    return sorted(res, key=lambda r: r["port"])


WIN_LISTEN_PS = (
    "$pn=@{}; Get-Process | % { $pn[$_.Id]=$_.ProcessName }; "
    "Get-NetTCPConnection -State Listen | % { [pscustomobject]@{port=$_.LocalPort; addr=$_.LocalAddress; proc=$pn[[int]$_.OwningProcess]} } "
    "| ConvertTo-Json -Compress"
)


def collect_aorus_ports():
    def f():
        rc, out, err = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", WIN_LISTEN_PS], 30)
        if rc != 0:
            raise RuntimeError(err.strip()[:200])
        return parse_win_listen(out)
    return envelope("aorus listening ports (Get-NetTCPConnection)", f)


def parse_tasks(text: str) -> list:
    text = text.strip()
    if not text:
        return []
    d = json.loads(text)
    if isinstance(d, dict):
        d = [d]
    return [{"name": r["name"], "state": r["state"]} for r in d]


def collect_aorus_tasks():
    def f():
        ps = ("Get-ScheduledTask | ? { $_.TaskName -like 'AIYE*' -or $_.TaskName -like 'Aiye*' } | "
              "% { [pscustomobject]@{name=$_.TaskName; state=[string]$_.State} } | ConvertTo-Json -Compress")
        rc, out, err = run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], 30)
        if rc != 0:
            raise RuntimeError(err.strip()[:200])
        return parse_tasks(out)
    return envelope("aorus scheduled tasks AIYE*", f)


def tcp_alive(port: int, host: str = "127.0.0.1", timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# ---------- SSH (только чтение) ----------

def ssh_cmd(args: list, remote: str) -> list:
    fixed = []
    for a in args:
        if a.startswith("UserKnownHostsFile=~"):
            a = "UserKnownHostsFile=" + os.path.expanduser(a.split("=", 1)[1])
        fixed.append(a)
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"] + fixed + [remote]


LINUX_PROBE = ("hostname; echo '##UP'; uptime -p; echo '##PORTS'; ss -ltnpH; echo '##DOCKER'; "
               "docker ps --format '{{.Names}}|{{.Status}}' 2>/dev/null; echo '##END'")
WIN_PROBE = ("'host=' + $env:COMPUTERNAME; '##PORTS'; " + WIN_LISTEN_PS + "; '##TASKS'; "
             "(Get-ScheduledTask | ? State -eq 'Running' | % TaskName) -join ','; '##END'")


def parse_linux_probe(text: str) -> dict:
    sec, cur = {}, None
    for line in text.splitlines():
        if line.startswith("##"):
            cur = line[2:].strip()
            sec[cur] = []
        elif cur is None:
            sec.setdefault("_head", []).append(line)
        else:
            sec[cur].append(line)
    docker = []
    for l in sec.get("DOCKER", []):
        if "|" in l:
            n, s = l.split("|", 1)
            docker.append({"name": n, "status": s})
    return {"hostname": (sec.get("_head") or [""])[0].strip(), "uptime": " ".join(sec.get("UP", [])).strip(),
            "ports": parse_ss("\n".join(sec.get("PORTS", []))), "containers": docker}


def parse_win_probe(text: str) -> dict:
    sec, cur = {}, None
    for line in text.splitlines():
        if line.startswith("##"):
            cur = line[2:].strip()
            sec[cur] = []
        elif cur is None:
            sec.setdefault("_head", []).append(line)
        else:
            sec[cur].append(line)
    head = (sec.get("_head") or [""])[0].strip()
    running = [t for t in "".join(sec.get("TASKS", [])).split(",") if t]
    return {"hostname": head.replace("host=", ""), "uptime": "",
            "ports": parse_win_listen("\n".join(sec.get("PORTS", []))), "running_tasks": running}


def collect_host(h: dict):
    def f():
        if h["kind"] == "ssh-linux":
            rc, out, err = run(ssh_cmd(h["ssh"][:-1], h["ssh"][-1]) + [LINUX_PROBE], 30)
            if rc != 0:
                raise RuntimeError("ssh: " + (err.strip().splitlines() or ["rc=%s" % rc])[-1])
            return parse_linux_probe(out)
        if h["kind"] == "ssh-windows":
            rc, out, err = run(ssh_cmd(h["ssh"][:-1], h["ssh"][-1]) + [WIN_PROBE], 40)
            if rc != 0:
                raise RuntimeError("ssh: " + (err.strip().splitlines() or ["rc=%s" % rc])[-1])
            return parse_win_probe(out)
        raise ValueError(h["kind"])
    return envelope(f"ssh {h['id']} (read-only probe)", f)


# ---------- проекты ----------

def parse_git_status(text: str) -> dict:
    """вывод `git status --porcelain=v2 --branch`"""
    br, ahead, behind, dirty = None, 0, 0, 0
    for line in text.splitlines():
        if line.startswith("# branch.head "):
            br = line.split(" ", 2)[2]
        elif line.startswith("# branch.ab "):
            m = re.search(r"\+(\d+) -(\d+)", line)
            if m:
                ahead, behind = int(m.group(1)), int(m.group(2))
        elif line and not line.startswith("#"):
            dirty += 1
    return {"branch": br, "ahead": ahead, "behind": behind, "dirty": dirty}


def parse_gh_prs(text: str) -> list:
    text = text.strip()
    if not text:
        return []
    return [{"number": p["number"], "title": p["title"], "head": p.get("headRefName"), "draft": p.get("isDraft", False)}
            for p in json.loads(text)]


def git(repo: Path, *a, timeout=15):
    return run(["git", "-C", str(repo), *a], timeout)


def repo_info(repo: Path) -> dict:
    rc, out, _ = git(repo, "status", "--porcelain=v2", "--branch")
    info = parse_git_status(out) if rc == 0 else {"branch": None, "ahead": 0, "behind": 0, "dirty": 0}
    rc, out, _ = git(repo, "log", "-1", "--format=%ct|%h|%s")
    if rc == 0 and "|" in out:
        ts, h, s = out.strip().split("|", 2)
        info.update(last_commit_ts=int(ts), last_commit=h, last_subject=s[:100])
    rc, out, _ = git(repo, "remote", "get-url", "origin")
    info["origin"] = out.strip() if rc == 0 else None
    return info


def gh_slug(origin: str | None):
    if not origin:
        return None
    m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", origin.strip())
    return m.group(1) if m else None


def collect_projects(with_prs=True):
    def f():
        repos = [d for d in sorted(PROJECTS.iterdir()) if d.is_dir() and (d / ".git").exists()]
        service = [d.name for d in repos if d.name.startswith(("_", "."))]
        repos = [d for d in repos if not d.name.startswith(("_", "."))]
        with ThreadPoolExecutor(6) as ex:
            infos = list(ex.map(repo_info, repos))
        rows = []
        for d, info in zip(repos, infos):
            info["name"] = d.name
            rows.append(info)
        if with_prs:
            def prs(row):
                slug = gh_slug(row.get("origin"))
                row["gh"] = slug
                if not slug:
                    row["prs"] = None
                    return
                try:
                    rc, out, err = run(["gh", "pr", "list", "-R", slug, "--state", "open", "--json",
                                        "number,title,headRefName,isDraft", "--limit", "20"], 25)
                    row["prs"] = parse_gh_prs(out) if rc == 0 else None
                    if rc != 0:
                        row["prs_error"] = err.strip()[:120]
                except Exception as e:  # noqa: BLE001
                    row["prs"] = None
                    row["prs_error"] = str(e)[:120]
            with ThreadPoolExecutor(6) as ex:
                list(ex.map(prs, rows))
        return {"repos": rows, "service_dirs_count": len(service)}
    return envelope("git + gh pr list (read-only)", f)
