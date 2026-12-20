"""Read-only observation of agent CLIs outside the executor process tree."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
from datetime import datetime, timezone

AGENTS = ("claude", "codex", "cursor-agent", "opencode")
# True: terminal/desktop host on its own; False: shell needs a terminal parent.
TERMINAL_HOSTS = {name: True for name in (
    "windowsterminal.exe", "wt.exe", "terminal.exe", "conhost.exe", "explorer.exe",
    "cursor.exe", "code.exe")}
TERMINAL_HOSTS.update({name: False for name in (
    "cmd.exe", "powershell.exe", "pwsh.exe")})
SUBCOMMANDS = {"exec", "review", "login", "logout", "resume", "run", "agent", "models", "help"}


def _time(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    # Windows PowerShell 5.1 ConvertTo-Json serializes CIM dates as /Date(ms)/.
    match = re.fullmatch(r"/Date\((-?\d+)(?:[+-]\d{4})?\)/", str(value))
    if match:
        return datetime.fromtimestamp(int(match.group(1)) / 1000, timezone.utc)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def process_table():
    """CIM exposes PID, parent, creation time and command line without extra dependencies."""
    if os.name != "nt":
        # Linux fallback is read-only; cmdline and parent are from procfs.
        rows = []
        for folder in Path("/proc").glob("[0-9]*"):
            try:
                stat = (folder / "stat").read_text().split()
                cmd = (folder / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
                name = (folder / "comm").read_text().strip()
                rows.append({"pid": int(folder.name), "ppid": int(stat[3]), "name": name, "command": cmd,
                             "started": None})
            except (OSError, ValueError, IndexError):
                continue
        return rows
    script = ("Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,CommandLine,CreationDate "
              "| ConvertTo-Json -Compress -Depth 3")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True, encoding="utf-8-sig", errors="replace", timeout=30,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise RuntimeError("CIM process query failed: " + result.stderr[-300:])
    data = json.loads(result.stdout)
    return [{"pid": p.get("ProcessId"), "ppid": p.get("ParentProcessId"), "name": p.get("Name") or "",
             "command": p.get("CommandLine") or "", "started": p.get("CreationDate")}
            for p in (data if isinstance(data, list) else [data]) if p]


def hub_pids(root: Path):
    pids = {}
    paths = [root / "supervisor.json", *(root / "jobs").glob("*/status.json")]
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if path.name == "status.json" and data.get("state") != "RUNNING":
            continue
        try:
            pid = int(data.get("pid") or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0:
            continue
        if path.name == "status.json":
            try:
                launch_at = json.loads(path.with_name("launch.json").read_text(encoding="utf-8-sig")).get("at")
            except (OSError, ValueError):
                launch_at = None
            recorded = _time(launch_at or data.get("started_at"))
        else:
            recorded = _time(data.get("created_at"))
        if path.name == "status.json":
            try:
                launch = json.loads(path.with_name("launch.json").read_text(encoding="utf-8-sig"))
                image = launch.get("image_name")
            except (OSError, ValueError):
                image = None
        else:
            image = data.get("image_name")
        if recorded and image:
            pids.setdefault(pid, []).append((recorded, Path(str(image).replace("\\", "/")).name.lower()))
    return pids


def _owned(process, recorded):
    started = _time(process.get("started"))
    image = Path(str(process.get("name") or "").replace("\\", "/")).name.lower()
    return bool(started and image and any(
        image == expected and abs((started - when).total_seconds()) <= 2
        for when, expected in recorded.get(int(process["pid"]), ())))


def _tokens(command):
    return [s.strip('"\'') for s in re.findall(r'"[^"]*"|\'[^\']*\'|\S+', command)]


def _display(process):
    name = Path(str(process.get("name") or "").replace("\\", "/")).name
    tokens = _tokens(str(process.get("command") or ""))
    args = tokens[1:]
    detail = ""
    node_runtime = name.lower() in {"node", "node.exe", "bun", "bun.exe"}
    candidates = [_node_entrypoint(tokens)] if node_runtime else args
    for token in candidates:
        if token.startswith("-"):
            continue
        base = token.replace("\\", "/").rsplit("/", 1)[-1]
        if node_runtime and base.lower().endswith(
                (".js", ".mjs", ".cjs")) and re.fullmatch(r"[\w. -]+", base):
            detail = base
        elif token.lower() in SUBCOMMANDS:
            detail = token.lower()
        break
    return " ".join(x for x in (name, detail, f"<{len(args)} args hidden>") if x)


def _node_entrypoint(tokens):
    """Return the script operand, excluding values of runtime options."""
    program_options = {"--eval", "-e", "--print", "-p"}
    value_options = {"--require", "-r", "--import", "--loader", "--experimental-loader"}
    index = 1  # executable image
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return tokens[index + 1] if index + 1 < len(tokens) else ""
        if token in program_options or any(
                token.startswith(option + "=") for option in program_options if option.startswith("--")):
            return ""
        if token.startswith(("-e", "-p")) and len(token) > 2:
            return ""
        if token in value_options:
            index += 2
            continue
        if any(token.startswith(option + "=") for option in value_options if option.startswith("--")):
            index += 1
            continue
        if token.startswith("-r") and len(token) > 2:
            index += 1
            continue
        if token.startswith("-"):
            index += 1
            continue
        return token
    return ""


def _agent(process):
    name = Path(str(process.get("name") or "")).name.lower()
    stem = name.removesuffix(".exe").removesuffix(".cmd")
    if stem in AGENTS:
        return stem
    # Node shims on Windows commonly have node.exe as the image name.
    if stem in {"node", "bun"}:
        tokens = _tokens(str(process.get("command") or ""))
        script = _node_entrypoint(tokens).replace("\\", "/").lower()
        parts = script.split("/")
        base = parts[-1]
        if "claude-code" in parts and base in {"cli.js", "cli.mjs", "bin.js"}:
            return "claude"
        for agent, scripts in {"codex": {"codex.js", "codex.mjs"},
                               "cursor-agent": {"cursor-agent.js", "cursor-agent.mjs"},
                               "opencode": {"opencode.js", "opencode.mjs"}}.items():
            if base in scripts or agent in parts and base in {"cli.js", "bin.js"}:
                return agent
    return None


def observe(root: Path, processes=None, now=None):
    now = now or datetime.now(timezone.utc)
    rows = list(process_table() if processes is None else processes)
    by_pid = {int(p["pid"]): p for p in rows if p.get("pid") is not None}
    inside = hub_pids(root)
    result = []
    for p in rows:
        agent = _agent(p)
        if not agent:
            continue
        pid = int(p["pid"])
        chain, seen = [], set()
        current = p
        hub = bool((p.get("env") or {}).get("AIYE_EXEC_JOB_ID"))
        complete = False
        while current and int(current["pid"]) not in seen:
            seen.add(int(current["pid"]))
            if _owned(current, inside) or (current.get("env") or {}).get("AIYE_EXEC_JOB_ID"):
                hub = True
            parent_pid = int(current.get("ppid") or 0)
            if parent_pid == 0:
                complete = True
                break
            parent = by_pid.get(parent_pid)
            if parent is None:
                break
            child_started = _time(current.get("started"))
            parent_started = _time(parent.get("started"))
            # A reused PID, or an unknown creation time, cannot prove ancestry.
            if not (parent_started and child_started and parent_started <= child_started):
                break
            chain.append(int(parent["pid"]))
            current = parent
        if hub:
            continue
        ancestors = [by_pid[x] for x in chain]
        names = [Path(str(x.get("name") or "")).name.lower() for x in ancestors]
        terminal = any(TERMINAL_HOSTS.get(name) is True for name in names)
        if p.get("tty") is True or p.get("console") is True or terminal:
            kind = "interactive"
        elif complete:
            kind = "headless"
        else:
            kind = "unknown"
        started = _time(p.get("started"))
        result.append({"agent": agent, "pid": pid, "kind": kind,
                       "started": started.isoformat() if started else None,
                       "age_seconds": max(0, int((now - started).total_seconds())) if started else None,
                       "parent_chain": chain, "command": _display(p)})
    return sorted(result, key=lambda x: (x["agent"], x["pid"]))


def summary(rows, now=None):
    now = now or datetime.now(timezone.utc)
    counts = {agent: {kind: 0 for kind in ("interactive", "headless", "unknown")} for agent in AGENTS}
    for row in rows:
        counts[row["agent"]][row["kind"]] += 1
    ages = [r["age_seconds"] for r in rows if r["kind"] == "headless" and r["age_seconds"] is not None]
    return {"observed_at": now.isoformat(), "counts": counts,
            "oldest_headless_age_seconds": max(ages, default=None)}


def tick(root: Path, processes=None, now=None, emit=None):
    if os.environ.get("AIYE_OUTSIDE_WATCH", "").lower() == "off":
        return None
    now = now or datetime.now(timezone.utc)
    rows = observe(root, processes, now)
    result = summary(rows, now)
    root.mkdir(parents=True, exist_ok=True)
    path = root / "outside_hub.json"
    temp = path.with_suffix(".tmp")
    try:
        seen = set(json.loads(path.read_text(encoding="utf-8")).get("seen", []))
    except (OSError, ValueError):
        seen = set()
    for row in rows:
        if row["kind"] != "headless" or row["age_seconds"] is None:
            continue
        key = f'{row["pid"]}:{row["started"]}'
        if row["age_seconds"] > 1800 and row["started"] and key not in seen and emit:
            emit("OUTSIDE_HUB_LONG_RUN", pid=row["pid"], agent=row["agent"],
                 age_seconds=row["age_seconds"])
            seen.add(key)
    result["seen"] = sorted(seen)
    temp.write_text(json.dumps(result, indent=2), encoding="utf-8")
    os.replace(temp, path)
    return result


def table(rows):
    header = f"{'agent':<13} {'pid':>7} {'kind':<11} {'started':<25} {'age':>10} command"
    lines = [header]
    for row in rows:
        age = "?" if row["age_seconds"] is None else str(row["age_seconds"] // 60) + "m"
        lines.append(f"{row['agent']:<13} {row['pid']:>7} {row['kind']:<11} {(row['started'] or '?'):<25} {age:>10} {row['command'][:160]}")
    return "\n".join(lines)
