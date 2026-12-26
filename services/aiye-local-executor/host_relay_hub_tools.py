"""Hub route "Host relay": the hub as the single access point to the owner's other machines (variant A, 2026-11-22).

ChatGPT reaches only the hub (hub_catalog / hub_call); the hub reaches hosts over SSH from AORUS (or locally for AORUS).
It is deliberately NOT a shell: only three operations exist, each bounded by an allowlist in host_relay.json
(or DEFAULT_CONFIG below if the file is absent):

  executor_host_list    hosts and what is allowed on each
  executor_host_status  fixed status command per OS
  executor_host_find    bounded read-only file search under allowed roots
  executor_host_read    read a file (<= max_bytes) under allowed roots, secret-looking names refused
  executor_host_run     run a NAMED command from the host's allowlist (no free text, no arguments)

Every call is appended to host-relay-audit.jsonl (time, host, op, target, exit code, sizes; never file contents).
No secrets in this file: SSH uses the keys already present for the <user> account (BatchMode, host keys must be known).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "host_relay.json"
# AIYE_HOST_RELAY_AUDIT moves the audit (and the host-exec-spool next to it) for a test stand; the hub never sets it
AUDIT_PATH = Path(os.environ.get("AIYE_HOST_RELAY_AUDIT") or r"C:\AI\llm\aiye-executor\host-relay-audit.jsonl")
RECEIPT_TAIL = 3000
LATE_TAIL = 20000
SOFT_WAIT_S = 35  # chats cut a tool call at ~45 s: a longer command keeps running, the caller gets RUNNING + call_id
TIMEOUT = 30
MAX_OUT = 20000
DEFAULT_MAX_BYTES = 20000
HARD_MAX_BYTES = 200000
FIND_TIMEOUT = 15   # 2026-12-20: a 30 s find ended in a client timeout; 15 s leaves room to answer (partial + advice) inside the chat budget
FIND_MAX_RESULTS = 200
FIND_MAX_DEPTH = 20
DENY_NAME = re.compile(
    r"(^|[\\/])(\.env[^\\/]*|id_[a-z0-9]+(\.pub)?|[^\\/]*\.(pem|key|pfx|p12|ppk|kdbx)|authorized_keys|known_hosts|"
    r"[^\\/]*(secret|credential|token|password|passwd|shadow|device\.json)[^\\/]*|\.ssh|\.aws|\.gnupg)([\\/]|$)", re.I)

DEFAULT_CONFIG: dict[str, Any] = {
    # EXAMPLE HOSTS ONLY: aorustim / aorus-agent / lenovo / server1 / linux-box are the original author's machines.
    # Replace with your own hosts (or set them in host_relay.json) before use.
    # EXAMPLE HOSTS ONLY: replace with your own hosts (name, transport, roots, allowed commands) before use.
    "aorustim": {"transport": "local", "os": "windows",
                 "roots": ["C:\\projects", "C:\\AI\\llm\\logs", "D:\\AI"],
                 "run": {"services": "Get-Service tailscale,sshd | Format-Table -Auto | Out-String",
                         "disk": "Get-PSDrive -PSProvider FileSystem | Select Name,@{n='FreeGB';e={[int]($_.Free/1GB)}} | Out-String",
                         "dc_remote_procs": "(Get-CimInstance Win32_Process | ? { $_.CommandLine -match 'desktop-commander' -and $_.CommandLine -match ' remote' } | Measure-Object).Count"}},
    # Variant C canary: the AORUS agent (outbound long-poll to the tailnet job server). Allowlist lives on the agent too.
    "aorus-agent": {"transport": "agent", "os": "windows", "roots": ["C:\\projects", "C:\\AI\\llm\\logs"],
                    "run": {"services": "", "disk": ""}},
    "lenovo": {"transport": "ssh", "target": "lenovo", "os": "windows",
               "roots": ["C:\\projects", "C:\\AI", "C:\\Users\\Owner\\Downloads\\Downloads"],
               "run": {"telegram_downloads": "Get-ChildItem -LiteralPath 'C:\\Users\\Owner\\Downloads\\Downloads' -File "
                                             "| Sort LastWriteTime -Desc | Select -First 60 | % { '{0} | {1} | {2}' -f $_.Name,$_.Length,$_.LastWriteTime.ToString('s') }",
                       "disk": "Get-PSDrive -PSProvider FileSystem | Select Name,@{n='FreeGB';e={[int]($_.Free/1GB)}} | Out-String",
                       "top_mem": "Get-Process | Sort WS -Desc | Select -First 8 Name,@{n='MB';e={[int]($_.WS/1MB)}} | Out-String"}},
    "server1": {"transport": "ssh", "target": "server1", "os": "linux",
                   "roots": ["/var/log", "/opt"],
                   "run": {"disk": "df -h", "failed_units": "systemctl --failed --no-legend",
                           "tailscale": "tailscale status | head -20", "uptime": "uptime"}},
    "linux-box": {"transport": "ssh", "target": "user@192.0.2.11", "os": "linux",
                   "roots": ["/var/log"],
                   "label": "Минт",  # Linux boot of laptop-linux; host id stays linux-box
                   "run": {"disk": "df -h", "uptime": "uptime",
                        "failed_units": "systemctl --failed --no-legend --plain; echo failed_count=$(systemctl --failed --no-legend | wc -l)",
                        "srv_mount": "mountpoint /srv; cat /var/lib/srv-guard/status 2>/dev/null || echo srv-guard-status-missing",
                        "srv_guard": "echo timer=$(systemctl is-active srv-mount-guard.timer) last_result=$(systemctl show srv-mount-guard.service -p Result --value)"}},
}

HOST_ALIASES = {
    "aorus": "aorustim",
    "аорус": "aorustim",
    "аорустим": "aorustim",
    "local": "aorustim",
    "localhost": "aorustim",
}

STATUS_CMD = {
    "linux": "hostname; uname -sr; uptime; df -h / | tail -1; free -m | sed -n 2p",
    "windows": "hostname; (Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToString('s'); "
               "Get-PSDrive C | Select @{n='FreeGB';e={[int]($_.Free/1GB)}} | Format-Table -HideTableHeaders | Out-String",
}


def _config() -> dict[str, Any]:
    try:
        if CONFIG_PATH.exists():
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return DEFAULT_CONFIG


def _audit(rec: dict[str, Any]) -> None:
    try:
        AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **rec}
        with AUDIT_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _ps_encoded(script: str) -> list[str]:
    b64 = base64.b64encode(("[Console]::OutputEncoding=[Text.Encoding]::UTF8;$ProgressPreference='SilentlyContinue';" + script).encode("utf-16-le")).decode("ascii")
    return ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", b64]


def _exec(h: dict[str, Any], script: str, timeout: int = TIMEOUT, max_out: int = MAX_OUT) -> tuple[int, str]:
    """Run `script` on host h: PowerShell for windows hosts, bash (script on stdin) for linux. Returns (code, output)."""
    stdin_data = None
    if h["transport"] == "local":
        argv = _ps_encoded(script)
    else:
        ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "LogLevel=ERROR", h["target"]]
        if h["os"] == "windows":
            argv = ssh + [" ".join(_ps_encoded(script))]
        else:
            argv, stdin_data = ssh + ["bash -s"], script.encode("utf-8")
    return _run_capture(argv, stdin_data, timeout, max_out)


def _kill_tree(proc: "subprocess.Popen[bytes]") -> None:
    """Kill the process AND its descendants. subprocess.run(timeout=) kills only the top process; on Windows a grandchild
    (python started by the PowerShell command) then keeps the output pipe open, communicate() blocks until that grandchild
    ends and the call never returns (2026-12-18: host_exec stuck in STARTED_NO_RESULT for hours)."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            os.killpg(proc.pid, 9)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _run_capture(argv: list[str], stdin_data: bytes | None, timeout: int, max_out: int) -> tuple[int, str]:
    """Run argv with a hard deadline. Output goes to temp FILES, not pipes: a descendant holding a handle cannot block us.
    Always returns (code, output) within about timeout + 20 s; on timeout the whole process tree is killed (code 124)."""
    import tempfile
    with tempfile.TemporaryFile() as fo, tempfile.TemporaryFile() as fe:
        try:
            p = subprocess.Popen(argv, stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
                                 stdout=fo, stderr=fe, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                 start_new_session=(os.name != "nt"))
        except OSError as e:
            return 127, f"{type(e).__name__}: {e}"
        timed_out = False
        try:
            if stdin_data is not None:
                try:
                    p.stdin.write(stdin_data)
                    p.stdin.close()
                except OSError:
                    pass
            p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(p)
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        def _read(f: Any) -> str:
            f.seek(0)
            return f.read(max_out + 4000).decode("utf-8", "replace").replace("\r\n", "\n")
        so, se = _read(fo), _read(fe)
        if timed_out:
            return 124, (f"timeout after {timeout}s (process tree killed; output so far:)\n" + so)[:max_out]
        code = p.returncode if p.returncode is not None else 124
        return code, (so + (("\n[stderr] " + se) if code and se else ""))[:max_out]


def _go(h: dict[str, Any], host: str, op: str, args: dict[str, Any], script: str, timeout: int = TIMEOUT) -> tuple[int, str]:
    """transport 'agent' (variant C): hand the job to the host's outbound-connecting agent; otherwise SSH/local `script`."""
    if h["transport"] == "agent":
        import agent_hub_server
        return agent_hub_server.submit_job(host, op, args, timeout)
    return _exec(h, script, timeout)


def _canonical_host(name: str) -> str:
    """Accept the machine names humans and project docs actually use."""
    if not isinstance(name, str):
        return ""
    raw = name.strip()
    folded = raw.casefold()
    cfg = _config()
    for key in cfg:
        if key.casefold() == folded:
            return key
    return HOST_ALIASES.get(folded, raw)


def _host(name: str) -> dict[str, Any] | None:
    return _config().get(_canonical_host(name))


def _seen(host: str):
    import agent_hub_server
    t = agent_hub_server.last_seen(host)
    return None if t is None else int(t)


def host_list() -> dict[str, Any]:
    cfg = _config()
    return {"ok": True, "hosts": {k: {"os": v["os"], "transport": v["transport"], "roots": v["roots"],
                                      "run": sorted(v.get("run", {})),
                                      **({"agent_last_seen_s": _seen(k)} if v["transport"] == "agent" else {})} for k, v in cfg.items()},
            "aliases": dict(HOST_ALIASES),
            "note": "Host names are case-insensitive; AORUS/local/localhost resolve to aorustim."}


def host_status(host: str) -> dict[str, Any]:
    host = _canonical_host(host)
    h = _host(host)
    if not h:
        _audit({"host": host, "op": "status", "denied": "unknown host"})
        return {"ok": False, "error": f"unknown host {host!r}; call executor_host_list"}
    code, out = _go(h, host, "status", {}, STATUS_CMD.get(h["os"], ""))
    _audit({"host": host, "op": "status", "code": code, "bytes": len(out)})
    return {"ok": code == 0, "host": host, "exit": code, "output": out}


def _normalise_extensions(extensions: list[str] | None) -> list[str]:
    out: list[str] = []
    for item in extensions or []:
        if not isinstance(item, str):
            continue
        ext = item.strip().lower()
        if not ext:
            continue
        if not ext.startswith("."):
            ext = "." + ext
        if re.fullmatch(r"\.[a-z0-9][a-z0-9._+-]{0,15}", ext) and ext not in out:
            out.append(ext)
    return out[:20]


def _windows_find_script(root: str, roots: list[str], query: str, extensions: list[str],
                         max_results: int, max_depth: int) -> str:
    payload = base64.b64encode(json.dumps({
        "root": root, "roots": roots, "query": query, "extensions": extensions,
        "max_results": max_results, "max_depth": max_depth,
    }).encode("utf-8")).decode("ascii")
    return (
        "$ErrorActionPreference='Stop';"
        f"$a=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{payload}'))|ConvertFrom-Json;"
        "$base=[IO.Path]::GetFullPath($a.root);"
        "if(-not (Test-Path -LiteralPath $base -PathType Container)){'NOT_FOUND';exit 4};"
        "$ok=$false;foreach($r in $a.roots){$rr=[IO.Path]::GetFullPath($r).TrimEnd('\\');"
        "if($base.Equals($rr,[StringComparison]::OrdinalIgnoreCase)-or "
        "$base.StartsWith($rr+'\\',[StringComparison]::OrdinalIgnoreCase)){$ok=$true}};"
        "if(-not $ok){'DENIED_OUTSIDE_ROOTS';exit 3};"
        "$q=[string]$a.query;$ext=@($a.extensions);$depth=[int]$a.max_depth;$n=[int]$a.max_results;"
        "$filter=if([string]::IsNullOrEmpty($q)){'*'}else{'*'+[WildcardPattern]::Escape($q)+'*'};"
        "Get-ChildItem -LiteralPath $base -File -Recurse -Depth $depth -Filter $filter -ErrorAction SilentlyContinue | Where-Object {"
        "([string]::IsNullOrEmpty($q) -or $_.Name.IndexOf($q,[StringComparison]::OrdinalIgnoreCase) -ge 0) -and "
        "($ext.Count -eq 0 -or $ext -contains $_.Extension.ToLowerInvariant())"
        "} | Select-Object -First $n | ForEach-Object {"
        "[pscustomobject]@{path=$_.FullName;name=$_.Name;size=$_.Length;modified=$_.LastWriteTimeUtc.ToString('o')} | "
        "ConvertTo-Json -Compress};exit 0"
    )


def _linux_find_script(root: str, roots: list[str], query: str, extensions: list[str],
                       max_results: int, max_depth: int) -> str:
    allowed = "|".join(shlex.quote(r.rstrip("/")) + "|" + shlex.quote(r.rstrip("/")) + "/*" for r in roots)
    name = f"*{query}*" if query else "*"
    ext_expr = ""
    if extensions:
        parts = [f"-iname {shlex.quote('*' + ext)}" for ext in extensions]
        ext_expr = " \\( " + " -o ".join(parts) + " \\)"
    return (
        f"p=$(realpath -e -- {shlex.quote(root)}) || {{ echo NOT_FOUND; exit 4; }}\n"
        f"case \"$p\" in {allowed}) ;; *) echo DENIED_OUTSIDE_ROOTS; exit 3;; esac\n"
        f"find \"$p\" -maxdepth {max_depth} -type f -iname {shlex.quote(name)}{ext_expr} "
        f"-printf '%p\\t%s\\t%TY-%Tm-%TdT%TH:%TM:%TSZ\\n' 2>/dev/null | head -n {max_results}"
    )


def host_find(host: str, query: str = "", root: str = "", extensions: list[str] | None = None,
              max_results: int = 50, max_depth: int = 8) -> dict[str, Any]:
    """Bounded read-only filename search under a configured readable root; never accepts command text."""
    host = _canonical_host(host)
    h = _host(host)
    if not h:
        _audit({"host": host, "op": "find", "denied": "unknown host"})
        return {"ok": False, "error": f"unknown host {host!r}; call executor_host_list"}
    if not isinstance(query, str) or len(query) > 120 or "\x00" in query:
        return {"ok": False, "error": "query must be a string of at most 120 characters"}
    if not isinstance(root, str) or len(root) > 400 or "\x00" in root:
        return {"ok": False, "error": "root must be a string of at most 400 characters"}
    chosen_root = root.strip() or h["roots"][0]
    if DENY_NAME.search(chosen_root):
        _audit({"host": host, "op": "find", "root": chosen_root[:200], "denied": "secret-like name"})
        return {"ok": False, "error": "root looks like a secret/credential path; refused"}
    exts = _normalise_extensions(extensions)
    n = max(1, min(int(max_results), FIND_MAX_RESULTS))
    depth = max(1, min(int(max_depth), FIND_MAX_DEPTH))
    script = "" if h["transport"] == "agent" else (
        _linux_find_script if h["os"] == "linux" else _windows_find_script
    )(chosen_root, h["roots"], query.strip(), exts, n, depth)
    code, out = _go(h, host, "find", {
        "query": query.strip(), "root": chosen_root, "extensions": exts,
        "max_results": n, "max_depth": depth,
    }, script, FIND_TIMEOUT)
    _audit({"host": host, "op": "find", "root": chosen_root[:200], "query": query[:120],
            "extensions": exts, "code": code, "bytes": len(out)})
    marker = out.split()[0] if out.split() else ""
    reason = {3: "outside allowed roots", 4: "not found"}.get(code)
    if code and not reason:
        reason = {"DENIED_OUTSIDE_ROOTS": "outside allowed roots", "NOT_FOUND": "not found"}.get(marker)
    if reason:
        return {"ok": False, "host": host, "error": reason, "roots": h["roots"]}
    timed_out = code == 124
    if code and not timed_out:
        return {"ok": False, "host": host, "exit": code, "error": out[:500]}
    items: list[dict[str, Any]] = []
    for line in out.splitlines():
        try:
            if h["os"] == "windows":
                item = json.loads(line)
            else:
                path, size, modified = line.rsplit("\t", 2)
                item = {"path": path, "name": Path(path).name, "size": int(size), "modified": modified}
        except (ValueError, TypeError):
            continue
        if not DENY_NAME.search(str(item.get("path", ""))):
            items.append(item)
    res: dict[str, Any] = {"ok": True, "host": host, "root": chosen_root, "query": query.strip(),
                           "extensions": exts, "count": len(items), "truncated": len(items) >= n or timed_out,
                           "files": items}
    if timed_out:  # bug-01MAAESBXGA3: a slow walk used to return an empty exit-124 error; keep what was found
        res["partial"] = True
        res["advice"] = (f"search stopped at {FIND_TIMEOUT}s; {len(items)} match(es) found so far. "
                         "Narrow `root` to a subfolder, add `extensions`, or lower max_depth and retry.")
    return res


def host_run(host: str, name: str) -> dict[str, Any]:
    host = _canonical_host(host)
    h = _host(host)
    cmd = (h or {}).get("run", {}).get(name) if isinstance(name, str) else None
    if not h or cmd is None:
        _audit({"host": host, "op": "run", "name": str(name)[:60], "denied": "not in allowlist"})
        return {"ok": False, "error": "unknown host or command name; call executor_host_list"}
    code, out = _go(h, host, "run", {"name": name}, cmd)
    _audit({"host": host, "op": "run", "name": name, "code": code, "bytes": len(out)})
    return {"ok": code == 0, "host": host, "name": name, "exit": code, "output": out}


def _linux_read_script(path: str, roots: list[str], n: int) -> str:
    cases = "|".join(shlex.quote(r.rstrip("/")) + "/*" for r in roots)
    return (f'p=$(realpath -e -- {shlex.quote(path)}) || {{ echo NOT_FOUND; exit 4; }}\n'
            'case "$p" in *.pem|*.key|*/.ssh/*|*/.aws/*|*/id_*|*/.env*|*secret*|*token*|*credential*|*password*|*shadow*) '
            'echo DENIED_OUTSIDE_ROOTS; exit 3;; esac\n'
            f'case "$p" in {cases}) [ -f "$p" ] || {{ echo NOT_A_FILE; exit 5; }}; head -c {n} -- "$p";;\n'
            f'*) echo DENIED_OUTSIDE_ROOTS; exit 3;; esac')


def _windows_read_script(path: str, roots: list[str], n: int) -> str:
    pb = base64.b64encode(path.encode("utf-8")).decode("ascii")
    rb = base64.b64encode(json.dumps(roots).encode("utf-8")).decode("ascii")
    return ("$ErrorActionPreference='Stop';"
            f"$p=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{pb}'));"
            f"$roots=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{rb}'))|ConvertFrom-Json;"
            "if(-not (Test-Path -LiteralPath $p -PathType Leaf)){'NOT_FOUND';exit 4};"
            "$f=(Get-Item -LiteralPath $p).FullName;"
            "$ok=$false;foreach($r in $roots){if($f.StartsWith($r.TrimEnd('\\')+'\\',[StringComparison]::OrdinalIgnoreCase)){$ok=$true}};"
            "if(-not $ok){'DENIED_OUTSIDE_ROOTS';exit 3};"
            f"$s=[IO.File]::Open($f,'Open','Read','ReadWrite');$b=New-Object byte[] {n};$k=$s.Read($b,0,{n});$s.Close();"
            "[Text.Encoding]::UTF8.GetString($b,0,$k)")


def host_read(host: str, path: str, max_bytes: int = DEFAULT_MAX_BYTES) -> dict[str, Any]:
    host = _canonical_host(host)
    h = _host(host)
    if not h:
        _audit({"host": host, "op": "read", "denied": "unknown host"})
        return {"ok": False, "error": f"unknown host {host!r}; call executor_host_list"}
    if not isinstance(path, str) or not path or len(path) > 400 or "\x00" in path:
        return {"ok": False, "error": "path must be a non-empty string"}
    if DENY_NAME.search(path):
        _audit({"host": host, "op": "read", "path": path[:200], "denied": "secret-like name"})
        return {"ok": False, "error": "path looks like a secret/credential file; refused"}
    n = max(1, min(int(max_bytes), HARD_MAX_BYTES))
    script = "" if h["transport"] == "agent" else (
        _linux_read_script if h["os"] == "linux" else _windows_read_script)(path, h["roots"], n)
    if h["transport"] == "agent":
        code, out = _go(h, host, "read", {"path": path, "max_bytes": n}, script)
    else:  # the generic 20000-char output cap of _exec silently cut reads asked for up to 200000 (bug-01MA9ZXQEPEF)
        code, out = _exec(h, script, max_out=n + 100)
    _audit({"host": host, "op": "read", "path": path[:200], "code": code, "bytes": len(out)})
    reason = {3: "outside allowed roots", 4: "not found", 5: "not a file"}.get(code)
    if code and not reason:  # ssh to a Windows host flattens exit codes to 1: fall back to the marker line
        reason = {"DENIED_OUTSIDE_ROOTS": "outside allowed roots", "NOT_FOUND": "not found",
                  "NOT_A_FILE": "not a file"}.get(out.split()[0] if out.split() else "")
    if reason:
        return {"ok": False, "host": host, "error": reason, "roots": h["roots"]}
    returned = len(out.encode("utf-8"))
    res: dict[str, Any] = {"ok": code == 0, "host": host, "path": path, "exit": code, "truncated_at": n,
                           "returned_bytes": returned, "requested_bytes": n, "truncated": returned >= n,
                           "content": out}
    if res["truncated"]:
        res["next"] = ("the file may be longer than the part returned: read the rest with "
                       f"executor_host_fetch(host, path, offset={returned}) (base64 pages)")
    return res


# ---- Full mode (RDC parity, owner decision 2026-11-22): any command, any file, any path, on hosts with transport local/ssh.
# The goal is to replace Desktop Commander Remote (10k calls/month) with the hub: no allowlist, no roots. Still audited.
# Kill switch: set "full": false for a host in host_relay.json, or create host-relay-full.off in C:/AI/llm/aiye-executor.
FULL_OFF = Path("C:/AI/llm/aiye-executor/host-relay-full.off")
FULL_MAX_OUT = 100000
HUB_LIMIT_NOTE = ("exit 124 = the HUB killed the command at its timeout_s (the hub's hard limit is 600 s); the command did not fail by itself. "
                  "A long run (full test suite, build, scan) goes to executor_proc_start(host, command, cwd, lane='work', ttl_s=<seconds>) "
                  "and its output is read in parts with executor_proc_read(proc_id, offset=<last next_offset>).")
FULL_MAX_TIMEOUT = 600  # detached + tree-kill + guaranteed receipt: a long suite (pytest ~240 s) may run in host_exec
FETCH_MAX = 150000


def _full_host(host: str) -> tuple[dict[str, Any] | None, str]:
    host = _canonical_host(host)
    h = _host(host)
    if not h:
        return None, f"unknown host {host!r}; call executor_host_list"
    if FULL_OFF.exists() or h.get("full") is False or h["transport"] == "agent":
        return None, "full mode is off for this host"
    return h, ""


def guard_refusal(host: str, command: str, op: str) -> dict[str, Any] | None:
    """Owner rule ONE_PROJECT_ONE_DIR (no new project folders / worktrees under C:/projects). Shared by host_exec and the
    detached host processes (host_procs): same guard, no second door. Returns the refusal dict or None."""
    import dir_guard
    host = _canonical_host(host)
    if dir_guard.enabled() and dir_guard.guarded_host(host):
        verdict = dir_guard.check(command)
        if verdict:
            dir_guard.log_refusal(host, command, verdict)
            _audit({"host": host, "op": op, "cmd": command[:300], "denied": dir_guard.RULE, "new_dirs": verdict["new_dirs"]})
            return {**verdict, "host": host, "exit": None, "output": ""}
    # Owner 2026-12-20: local LLMs only through one door (local_model_door.py): no own llama-server with a stray GGUF, no Ollama dialogs.
    import local_model_door
    if local_model_door.enabled() and local_model_door.guarded_host(host):
        verdict = local_model_door.check(command)
        if verdict:
            local_model_door.log_refusal(host, command, verdict)
            _audit({"host": host, "op": op, "cmd": command[:300], "denied": local_model_door.RULE, "why": verdict["why"]})
            return {**verdict, "host": host, "exit": None, "output": ""}
    # Owner 2026-12-26: no agent windows in the owner's Chrome (browser_window_door.py); open chats are reached with tab_css.
    import browser_window_door
    if browser_window_door.enabled() and browser_window_door.guarded_host(host):
        verdict = browser_window_door.check(command)
        if verdict:
            browser_window_door.log_refusal(host, command, verdict)
            _audit({"host": host, "op": op, "cmd": command[:300], "denied": browser_window_door.RULE, "why": verdict["why"]})
            return {**verdict, "host": host, "exit": None, "output": ""}
    return None


_LIVE: dict[str, float] = {}  # call_id -> deadline (epoch s) of host_exec threads alive in THIS hub process
# call_id of the host_exec this process started last: set the moment its exec_start is audited, BEFORE the command can run,
# so a dispatcher that fails after that point (2026-12-18 NameError) still tells the chat which call to look up
LAST_CALL_ID: str = ""


def key_call_id(host: str, key: str) -> str:
    """call_id of a host_exec started with this idempotency_key: deterministic, so the caller knows it before the reply."""
    return "hk-" + hashlib.sha1(f"{_canonical_host(host)}|{key.strip()}".encode("utf-8")).hexdigest()[:12]


def cmd_sha(host: str, command: str) -> str:
    """Fingerprint of (host, command) kept in every exec_start: a chat that never got a call_id (no idempotency_key and a
    dispatcher that died after the start) finds its call in executor_host_exec_recent(host) by the same text."""
    return hashlib.sha1(f"{host}|{command}".encode("utf-8")).hexdigest()[:12]


def caller_tag() -> dict[str, str]:
    """Who is calling, as remote_dispatch.note_caller set it from hub_call(project, chat_label, chat) or from the same keys inside
    arguments. Written into exec_start BEFORE the command runs, so a chat whose turn was cut before the call_id reached it
    (GIM-46 21:08 Projectc hx-093d4031c0: DONE in 1.3 s, the facade answered at 4.1 s, the chat had already dropped the call)
    finds its own calls with executor_host_exec_recent without knowing any id."""
    tag = {"chat": os.environ.get("AIYE_CALLER_CHAT", ""), "chat_label": os.environ.get("AIYE_CALLER_LABEL", ""),
           "project": os.environ.get("AIYE_CALLER_PROJECT", "")}
    return {k: v[:200] for k, v in tag.items() if v}


def _same_caller(rec: dict, me: dict[str, str]) -> bool:
    if me.get("chat"):
        return rec.get("chat") == me["chat"]
    return all(rec.get(k) == me[k] for k in ("chat_label", "project") if me.get(k))


def host_exec(host: str, command: str, timeout_s: int = 60, idempotency_key: str = "") -> dict[str, Any]:
    """Run any command: PowerShell on Windows hosts, bash on Linux hosts.
    idempotency_key: a call repeated with the same key is NOT run again; the first run's receipt comes back (REPLAYED), or
    RUNNING if it is still going. Lets a chat that lost its reply retry blindly (ChatGPT Code Mode continuation loss)."""
    host = _canonical_host(host)
    h, err = _full_host(host)
    if not h:
        _audit({"host": host, "op": "exec", "denied": err})
        return {"ok": False, "error": err}
    if not isinstance(command, str) or not command.strip() or len(command) > 20000:
        return {"ok": False, "error": "command must be a non-empty string of at most 20000 characters"}
    t = max(1, min(int(timeout_s), FULL_MAX_TIMEOUT))
    refusal = guard_refusal(host, command, "exec")
    if refusal:
        return refusal
    t0 = time.time()
    key = (idempotency_key or "").strip()
    if key:
        call_id = key_call_id(host, key)
        prev = [c for c in (host_exec_recent(host, 1, call_id).get("calls") or []) if c.get("status") != "UNKNOWN"]
        if prev:
            c0 = prev[0]
            if c0["status"] == "DONE":
                return {"ok": c0.get("exit") == 0, "status": "REPLAYED", "host": host, "exit": c0.get("exit"),
                        "output": c0.get("output_tail", ""), "call_id": call_id, "first_run_at": c0.get("at"),
                        "note": "same idempotency_key: NOT run again; output is the first run's tail"}
            if c0["status"] == "LOST":
                return {"ok": False, "status": "LOST", "terminal": True, "host": host, "call_id": call_id,
                        "note": "same idempotency_key: the first run never finished (hub restarted or the call was lost). "
                                "NOT run again; use a NEW idempotency_key if it is safe to re-run."}
            return {"ok": None, "status": "RUNNING", "terminal": False, "host": host, "call_id": call_id,
                    "note": "same idempotency_key: the first run started and has no result yet; NOT run again. "
                            f"Poll executor_host_exec_recent(call_id='{call_id}') every ~20 s until DONE or LOST."}
    else:
        call_id = "hx-" + uuid.uuid4().hex[:10]
    global LAST_CALL_ID
    _audit({"host": host, "op": "exec_start", "call_id": call_id, "cmd": command[:300], "timeout_s": t,
            "cmd_sha": cmd_sha(host, command), "key": key[:120], **caller_tag()})
    LAST_CALL_ID = call_id
    if os.environ.get("AIYE_HOST_EXEC_DETACH") == "1":
        return _exec_detached(host, command, t, t0, call_id)
    box: dict[str, Any] = {}
    _LIVE[call_id] = t0 + t

    def _run() -> None:
        # The receipt is written in finally: whatever _exec does (even raises), the call ends in a terminal record.
        c, o = 70, "hub error: host_exec thread died before producing a result"
        try:
            c, o = _exec(h, command, t, FULL_MAX_OUT)
        except BaseException as e:  # noqa: BLE001
            c, o = 70, f"hub error: {type(e).__name__}: {e}"
        finally:
            box["r"] = (c, o)
            late = "late" in box  # the caller was already told RUNNING: keep a long tail so the receipt is useful
            _audit({"host": host, "op": "exec", "call_id": call_id, "cmd": command[:300], "code": c, "bytes": len(o),
                    "s": round(time.time() - t0, 1), "tail": o[-(LATE_TAIL if late else RECEIPT_TAIL):]})
            _LIVE.pop(call_id, None)

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    th.join(SOFT_WAIT_S)
    if th.is_alive():
        box["late"] = True
        left = max(1, int(t0 + t - time.time()))
        return {"ok": None, "status": "RUNNING", "terminal": False, "host": host, "call_id": call_id,
                "ends_within_s": left + 20, "poll_every_s": 20, "max_polls": left // 20 + 3,
                "message": (f"Still running after {SOFT_WAIT_S}s; this command is killed by the hub at timeout_s={t} (at most {left}s more), "
                            f"so it ALWAYS ends with DONE (exit code + output tail). Next step: call executor_host_exec_recent(call_id='{call_id}') "
                            f"every ~20 s, at most {left // 20 + 3} times; the status will be DONE (read exit and output_tail) or, if the hub restarted "
                            "meanwhile, LOST (final: no receipt; the command may or may not have run - check its side effects before re-running). Stop polling at DONE or LOST. "
                            f"For commands longer than {FULL_MAX_TIMEOUT}s use executor_proc_start.")}
    code, out = box["r"]
    res = {"ok": code == 0, "host": host, "exit": code, "output": out, "truncated": len(out) >= FULL_MAX_OUT,
           "call_id": call_id}
    if code == 124:
        res["limit_note"] = HUB_LIMIT_NOTE
    return res


def _running_reply(host: str, call_id: str, t: int, t0: float) -> dict[str, Any]:
    left = max(1, int(t0 + t - time.time()))
    return {"ok": None, "status": "RUNNING", "terminal": False, "host": host, "call_id": call_id,
            "ends_within_s": left + 20, "poll_every_s": 20, "max_polls": left // 20 + 3,
            "message": (f"Still running; this command is killed by the hub at timeout_s={t} (at most {left}s more), "
                        f"so it ALWAYS ends with DONE (exit code + output tail). Next step: call executor_host_exec_recent(call_id='{call_id}') "
                        f"every ~20 s, at most {left // 20 + 3} times; the status will be DONE (read exit and output_tail) or, if the hub restarted "
                        "meanwhile, LOST (final: no receipt; the command may or may not have run - check its side effects before re-running). Stop polling at DONE or LOST. "
                        f"For commands longer than {FULL_MAX_TIMEOUT}s use executor_proc_start.")}


DISPATCH_BUDGET_S = 13  # whole facade call (dispatcher start-up + wait) stays well under the chat's tool_use cut (owner 2026-12-19: все чаты рвались на You stopped, calls.jsonl показал кластер host_exec ровно на 28 с - ChatGPT MCP tool_use timeout оказался короче комментария о «~45 s» в исходнике; при 20 с клиент успевает получить RUNNING+call_id и продолжить через executor_host_exec_recent)


DONE_MARKER_TTL_S = 600   # a .done marker is only for the caller still waiting (<= DISPATCH_BUDGET_S); the receipt is in the audit


def _sweep_spool(spool: Path) -> None:
    """Keep the spool small. A <call_id>.done marker is read only by a caller still inside its wait; when that caller already
    answered RUNNING nobody reads it (the receipt is in the audit), so it goes after DONE_MARKER_TTL_S. A <call_id>.json spec is
    removed by its worker when it ends; one still there long after its own timeout belongs to a worker that never started or
    was killed (that call reads LOST in host_exec_recent), so it goes too."""
    now = time.time()
    try:
        entries = list(spool.iterdir())
    except OSError:
        return
    for p in entries:
        try:
            age = now - p.stat().st_mtime
            if p.suffix == ".done" and age > DONE_MARKER_TTL_S:
                p.unlink()
            elif p.suffix == ".json" and age > FULL_MAX_TIMEOUT + LOST_GRACE_S + 300:
                p.unlink()
            elif p.name.startswith(".") and age > 3600:     # temp file of an interrupted atomic write
                p.unlink()
        except OSError:
            pass


def _spawn_worker(argv: list[str], kw: dict[str, Any]) -> str:
    """Start the worker; return which way it went. On Windows it first tries to leave the caller's job object
    (CREATE_BREAKAWAY_FROM_JOB): a job closed or terminated with the facade would otherwise take the worker along. A job that
    does not allow breakaway refuses that with ERROR_ACCESS_DENIED: then the worker starts inside it ("in_job"). The worker
    itself records its job's limits in its receipt (host_exec_worker.job_info)."""
    if os.name != "nt":
        subprocess.Popen(argv, start_new_session=True, **kw)
        return "posix_session"
    base = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        subprocess.Popen(argv, creationflags=base | 0x01000000, **kw)  # CREATE_BREAKAWAY_FROM_JOB
        return "breakaway"
    except OSError as e:
        refused = getattr(e, "winerror", None)
    # A job without breakaway (stand 2026-12-18: winerror 5) would take the worker along when it is closed or terminated.
    # WMI creates the process from its own service host, outside every job of this caller (the hub supervisor starts so too).
    if _spawn_via_wmi(argv, str(kw.get("cwd") or "")):
        return f"wmi(breakaway refused: winerror {refused})"
    subprocess.Popen(argv, creationflags=base, **kw)
    return f"in_job(breakaway refused: winerror {refused}; wmi failed)"


def _spawn_via_wmi(argv: list[str], cwd: str) -> bool:
    """Win32_Process.Create with a hidden window; True when WMI reports ReturnValue 0."""
    exe = Path(argv[0])
    windowless = exe.with_name("pythonw.exe")
    line = subprocess.list2cmdline([str(windowless if windowless.exists() else exe), *argv[1:]])
    esc = lambda v: v.replace("'", "''")  # noqa: E731
    ps = ("$si = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ShowWindow=[uint16]0};"
          f"$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{{CommandLine='{esc(line)}';"
          f"CurrentDirectory='{esc(cwd)}'; ProcessStartupInformation=$si}}; [int]$r.ReturnValue")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True, text=True,
                           timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.returncode == 0 and r.stdout.strip().splitlines()[-1:] == ["0"]
    except (OSError, subprocess.SubprocessError):
        return False


def _exec_detached(host: str, command: str, t: int, t0: float, call_id: str) -> dict[str, Any]:
    """Short-lived caller process (the ChatGPT facade runs each call in a fresh process): the command runs in a detached
    worker that outlives this process and writes the receipt itself (host_exec_worker.py)."""
    spool = AUDIT_PATH.parent / "host-exec-spool"
    spec = spool / f"{call_id}.json"
    done = spool / f"{call_id}.done"
    fail = None
    try:
        spool.mkdir(parents=True, exist_ok=True)
        tmp = spool / f".{call_id}.json.tmp"
        # audit travels in the spec: a worker started through WMI does not inherit this process's environment
        tmp.write_text(json.dumps({"call_id": call_id, "host": host, "command": command, "timeout_s": t, "t0": t0,
                                   "max_out": FULL_MAX_OUT, "audit": str(AUDIT_PATH)}), encoding="utf-8")
        os.replace(tmp, spec)
        argv = [sys.executable, str(Path(__file__).with_name("host_exec_worker.py")), str(spec)]
        kw: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                              "cwd": str(Path(__file__).parent), "close_fds": True}
        spawn = _spawn_worker(argv, kw)
        _audit({"host": host, "op": "exec_spawn", "call_id": call_id, "spawn": spawn})
    except Exception as e:  # noqa: BLE001
        fail = f"hub error: cannot start the host_exec worker: {type(e).__name__}: {e}"
    if fail:
        _audit({"host": host, "op": "exec", "call_id": call_id, "cmd": command[:300], "code": 70, "bytes": len(fail),
                "s": round(time.time() - t0, 1), "tail": fail})
        return {"ok": False, "host": host, "exit": 70, "output": fail, "truncated": False, "call_id": call_id}
    # The chat cuts a tool call at ~45 s counted from ITS request, and the dispatcher's own start-up (import of the hub,
    # seconds; tens of seconds under a burst) is part of it: answer within DISPATCH_BUDGET_S of the dispatcher's start.
    try:
        d0 = float(os.environ.get("AIYE_DISPATCH_T0") or t0)
    except ValueError:
        d0 = t0
    deadline = min(time.time() + SOFT_WAIT_S, d0 + DISPATCH_BUDGET_S)
    _sweep_spool(spool)
    while time.time() < deadline:
        if done.exists():
            try:
                r = json.loads(done.read_text(encoding="utf-8"))
                code, out = int(r["code"]), str(r["output"])
                for p in (done,):
                    try:
                        p.unlink()
                    except OSError:
                        pass
                res = {"ok": code == 0, "host": host, "exit": code, "output": out, "truncated": len(out) >= FULL_MAX_OUT,
                       "call_id": call_id}
                if code == 124:
                    res["limit_note"] = HUB_LIMIT_NOTE
                return res
            except (OSError, ValueError, KeyError):
                pass  # half-written marker: look again
        time.sleep(0.25)
    return _running_reply(host, call_id, t, t0)


def host_exec_recent(host: str = "", limit: int = 5, call_id: str = "") -> dict[str, Any]:
    """Receipts of recent host_exec calls, for a caller whose chat lost the reply (e.g. ChatGPT 'Code Mode continuation is no
    longer available'). status (terminal = no more polling): DONE (exit + output tail; exit 124 = hub killed it at timeout_s),
    RUNNING (not terminal; alive, ends by itself no later than its timeout), LOST (terminal: no result will ever come, the hub
    restarted or the call was lost; it may still have run: check side effects before re-running). The command itself is NOT re-run. Read-only."""
    host = _canonical_host(host) if host else ""
    call_id = (call_id or "").strip()
    if call_id and not re.match(r"h[xk]-", call_id):
        # not a call_id: the caller's own idempotency_key (known to it BEFORE the call, unlike the call_id that only arrives
        # with the reply; GIM-46 21:03 hx-ec4afb4d13: the chat aborted the turn, the receipt was DONE but never shown)
        if not host:
            return {"ok": False, "error": "to look a call up by its idempotency_key pass host as well (the id is derived from host|key)"}
        call_id = key_call_id(host, call_id)
    # bytes from the end; the audit is tens of MB, never read all of it. A call_id is nearly always recent: look in the last
    # 2 MB first and widen only if it is not there (the 24 MB read took up to 27 s, over half the chat's call budget).
    steps = (2, 8) if call_id else (6,)   # 2026-12-20: 24 MB cost up to 27 s for every key that was not there; 8 MB is days of calls
    lines: list[str] = []
    for mb in steps:
        try:
            size = AUDIT_PATH.stat().st_size
            want = mb * 1024 * 1024
            with AUDIT_PATH.open("rb") as f:
                f.seek(max(0, size - want))
                raw = f.read()
            lines = raw.decode("utf-8", errors="replace").splitlines()
            if size > want:
                lines = lines[1:]  # first line is cut mid-way
            if not call_id or size <= want or f'"call_id": "{call_id}"'.encode() in raw:
                break
        except FileNotFoundError:
            lines = []
            break
        except OSError as e:
            return {"ok": False, "error": str(e)}
    starts: dict[str, dict] = {}
    done: dict[str, dict] = {}
    order: list[str] = []
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        cid = r.get("call_id")
        if not cid or (host and r.get("host") != host):
            continue
        if r.get("op") == "exec_start":
            starts[cid] = r
            order.append(cid)
        elif r.get("op") == "exec":
            done[cid] = r
            if cid not in starts:
                order.append(cid)
    scope = "all callers"
    me = caller_tag() if not call_id else {}
    if me:
        mine = [cid for cid in order if _same_caller(starts.get(cid) or {}, me)]
        if mine:
            order, scope = mine, "this chat: " + ", ".join(f"{k}={v}" for k, v in me.items())
        else:
            scope = "all callers (no call of this chat in the audit tail: " + ", ".join(f"{k}={v}" for k, v in me.items()) + ")"
    ids = [call_id] if call_id else order[-max(1, min(int(limit), 20)):][::-1]
    out = []
    for cid in ids:
        d, s0 = done.get(cid), starts.get(cid)
        if not d and not s0:
            if call_id:
                out.append({"call_id": cid, "status": "UNKNOWN", "terminal": True,
                            "next": "no such call_id in the last 8 MB of the hub audit (wrong id/key, wrong host, or older than days); do not poll. "
                                    "Verify by the command's own side effects (files, processes) before re-running"})
            continue
        base = d or s0
        item = {"call_id": cid, "host": base.get("host"), "at": (s0 or d).get("t"), "cmd": base.get("cmd"),
                "cmd_sha": (s0 or {}).get("cmd_sha")}
        for k in ("key", "chat_label", "project", "chat"):
            if (s0 or {}).get(k) and not isinstance(s0[k], bool):
                item[k] = s0[k]
        if d:
            item.update({"status": "DONE", "terminal": True, "exit": d.get("code"), "seconds": d.get("s"),
                         "output_tail": d.get("tail", "")})
            if d.get("code") == 124:
                item["timed_out"] = True
                item["limit_note"] = HUB_LIMIT_NOTE
        else:
            limit_s = float(s0.get("timeout_s") or FULL_MAX_TIMEOUT)
            started = _parse_t(s0.get("t"))
            age = (time.time() - started) if started else 0.0
            if cid in _LIVE or age <= limit_s + LOST_GRACE_S:  # live here, or maybe in another hub process: grace period
                item.update({"status": "RUNNING", "terminal": False, "age_s": round(age), "poll_every_s": 20,
                             "ends_within_s": max(0, round(limit_s + LOST_GRACE_S - age)),
                             "next": "poll again in ~20 s; stop at DONE or LOST"})
            else:
                item.update({"status": "LOST", "terminal": True, "age_s": round(age),
                             "next": "no result will ever arrive (hub restarted or the call was lost): do not poll; "
                                     "the command MAY have run (no receipt does not mean no effect): check its side effects (files, processes, commits) before re-running, and re-run only if it is safe to repeat"})
        out.append(item)
    res: dict[str, Any] = {"ok": True, "calls": out}
    if not call_id:
        res["scope"] = scope
    return res


LOST_GRACE_S = 40  # after the command's own timeout (+ tree kill) a start with no result is declared LOST


def _parse_t(s: Any) -> float | None:
    try:
        return time.mktime(time.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, OverflowError):
        return None


def host_fetch(host: str, path: str, offset: int = 0, max_bytes: int = FETCH_MAX) -> dict[str, Any]:
    """Binary-safe read of any file: returns base64 of bytes [offset, offset+max_bytes). Page with next_offset."""
    host = _canonical_host(host)
    h, err = _full_host(host)
    if not h:
        _audit({"host": host, "op": "fetch", "denied": err})
        return {"ok": False, "error": err}
    n = max(1, min(int(max_bytes), FETCH_MAX))
    off = max(0, int(offset))
    pb = base64.b64encode(path.encode("utf-8")).decode("ascii")
    if h["os"] == "windows":
        script = ("$ErrorActionPreference='Stop';"
                  f"$p=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{pb}'));"
                  "$s=[IO.File]::Open($p,'Open','Read','ReadWrite');$len=$s.Length;"
                  f"$null=$s.Seek({off},'Begin');$b=New-Object byte[] {n};$k=$s.Read($b,0,{n});$s.Close();"
                  "'SIZE='+$len;[Convert]::ToBase64String($b,0,$k)")
    else:
        script = (f'p=$(printf %s {shlex.quote(pb)} | base64 -d); [ -f "$p" ] || {{ echo NOT_FOUND; exit 4; }}\n'
                  f'echo SIZE=$(stat -c %s -- "$p"); tail -c +{off + 1} -- "$p" | head -c {n} | base64 -w0')
    code, out = _exec(h, script, 60, 400000)
    lines = out.split()
    _audit({"host": host, "op": "fetch", "path": path[:200], "offset": off, "code": code, "bytes": len(out)})
    if code != 0 or len(lines) < 1 or not lines[0].startswith("SIZE="):
        return {"ok": False, "host": host, "exit": code, "error": out[:300]}
    size = int(lines[0][5:])
    data = lines[1] if len(lines) > 1 else ""
    got = len(base64.b64decode(data)) if data else 0
    return {"ok": True, "host": host, "path": path, "size": size, "offset": off, "bytes": got, "base64": data,
            "next_offset": off + got if off + got < size else None}
