"""One tool policy for hub job agents (owner 2026-11-26): the same MCP servers whichever CLI runs the job.

The registry is job_tools.json. For a job the hub picks the servers (select), then wires them into the chosen CLI:

  claude    --strict-mcp-config --mcp-config <job>/job-mcp.json + --allowedTools mcp__<server> (+ --disallowedTools for tools_deny)
  codex     -c mcp_servers.<server>.* per server; every other server of that CODEX_HOME's config.toml gets enabled=false;
            -c features.apps=false (the account's ChatGPT connectors)
  cursor    <workspace>/.cursor/mcp.json overlay (restored after the run) + --approve-mcps; the owner's global
            ~/.cursor/mcp.json servers are switched off for this workspace (~/.cursor/projects/<slug>/mcp-disabled.json)
  opencode  OPENCODE_CONFIG_CONTENT "mcp" (+ "tools": {"<server>_<tool>": false} for tools_deny)

Agents without MCP (mai, kimi, the direct runner) get nothing; a requested tool is then listed as skipped in the receipt.
Google Drive keeps its own selection/health/prompt note in drive_tools.py.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Callable

import drive_tools

HERE = Path(__file__).resolve().parent
REGISTRY = HERE / "job_tools.json"
OPENCLAW = Path.home() / ".openclaw" / "openclaw.json"
CURSOR_HOME = Path.home() / ".cursor"
WIRED_AGENTS = ("claude", "codex", "codex2", "cursor", "opencode", "openrouter", "tyumgu", "anthropic", "local")
OPENCODE_FAMILY = ("opencode", "openrouter", "tyumgu", "anthropic", "local")


def registry() -> dict[str, dict[str, Any]]:
    return json.loads(REGISTRY.read_text(encoding="utf-8-sig"))["servers"]


def names() -> list[str]:
    return list(registry())


def normalize_request(raw: Any) -> list[str]:
    """spec['tools'] -> list of registry names. Unknown names raise ValueError (submit refuses the job)."""
    if raw in (None, "", []):
        return []
    items = [raw] if isinstance(raw, str) else list(raw)
    out: list[str] = []
    known = registry()
    for item in items:
        for name in str(item).replace(",", " ").split():
            name = name.strip().lower()
            if name not in known:
                raise ValueError(f"unknown job tool {name!r}; known: {', '.join(known)}")
            if name not in out:
                out.append(name)
    return out


def select(spec: dict[str, Any], prompt_text: str) -> tuple[list[str], dict[str, str]]:
    """(servers to attach, {server: why skipped}) for one job. Requested (spec['tools']) + auto ones the text mentions."""
    reg = registry()
    if (spec.get("ticket") in ("ART-MODE-04", "PROJECTD-LIFECYCLE-BATCH")
            and spec.get("agent") == "codex" and spec.get("mode") == "audit"
            and spec.get("drive_tools") is False and not spec.get("tools") and not spec.get("repo")):
        return [], {}
    # PROJECTD text is data. References inside manuscripts do not request tools.
    if (spec.get("ticket") == "ART-MODE-04" and spec.get("agent") == "cursor"
            and spec.get("mode") == "audit" and spec.get("drive_tools") is False
            and not spec.get("tools") and not spec.get("repo")):
        return [], {}
    requested = [n for n in (spec.get("tools") or []) if n in reg]
    agent, mode = spec.get("agent"), spec.get("mode") or "audit"
    texts = [prompt_text, str(spec.get("goal_doc") or ""), *[str(r) for r in (spec.get("goal_refs") or [])]]
    chosen: list[str] = []
    skipped: dict[str, str] = {}
    for name, srv in reg.items():
        if name == "drive":
            want = drive_tools.wanted(spec, prompt_text) or "drive" in requested
            if spec.get("drive_tools") is False:
                want = False
        elif name in requested:
            want = True
        elif srv.get("attach") == "auto" and srv.get("mention") and spec.get("kind") != "organ":
            rx = re.compile(srv["mention"], re.IGNORECASE)
            want = any(rx.search(t or "") for t in texts)
        else:
            want = False
        if not want:
            continue
        if agent not in WIRED_AGENTS:
            if name in requested or name == "drive":
                skipped[name] = f"agent {agent} cannot load MCP servers"
            continue
        if mode not in srv.get("modes", ["audit", "code"]):
            skipped[name] = f"not for {mode} jobs"
            continue
        chosen.append(name)
    return chosen, skipped


# ----------------------------------------------------------------- server entries

def _openclaw(name: str) -> dict[str, Any]:
    try:
        return json.loads(OPENCLAW.read_text(encoding="utf-8-sig"))["mcp"]["servers"][name]
    except (OSError, ValueError, KeyError):
        return {}


def _subst(s: str) -> str:
    return s.replace("{python}", sys.executable).replace("{services}", str(HERE.parent))


def entry(name: str, mode: str) -> dict[str, Any]:
    """{command, args, env} for one server in one job mode."""
    srv = registry()[name]
    base = _openclaw(srv["openclaw"]) if srv.get("openclaw") else {}
    env = {str(k): str(v) for k, v in (base.get("env") or {}).items()}
    env.update(srv.get("env") or {})
    if mode != "code":
        env.update(srv.get("env_audit") or {})
    return {"command": _subst(str(srv.get("command") or base.get("command") or "")),
            "args": [_subst(str(a)) for a in (srv.get("args") if "args" in srv else base.get("args") or [])],
            "env": env}


def is_mcp(name: str) -> bool:
    return registry()[name].get("type", "mcp") == "mcp"


def mcp_only(attached: list[str]) -> list[str]:
    return [n for n in attached if is_mcp(n)]


def available(name: str) -> tuple[bool, str]:
    """Cheap launch check: an MCP server's command exists (drive has its own selftest in drive_tools.health);
    an http tool's health URL answers; a cli tool's files exist."""
    if not is_mcp(name):
        import tool_inventory
        srv = registry()[name]
        if srv.get("type") == "cli":
            return tool_inventory.files_present([_subst(f) for f in srv.get("files") or []])
        ok, detail = tool_inventory._http(srv["health"])
        return ok, ("OK" if ok else "not answering: " + detail)
    cmd = entry(name, "audit")["command"]
    if not cmd:
        return False, "no command (not in job_tools.json / ~/.openclaw/openclaw.json)"
    if Path(cmd).is_file() or shutil.which(cmd):
        return True, "OK"
    return False, f"command not found: {cmd}"


def deny(name: str) -> list[str]:
    return list(registry()[name].get("tools_deny") or [])


def note(attached: list[str], mode: str) -> str:
    """Prompt preamble: what the agent has. Drive keeps its longer note from drive_tools."""
    text = drive_tools.note(mode) if "drive" in attached else ""
    others = [n for n in attached if n != "drive"]
    if others:
        reg = registry()
        lines = "\n".join(f"- {n}: {reg[n]['description']}" + (f"\n  how: {_subst(reg[n]['usage'])}" if reg[n].get("usage") else "")
                          for n in others)
        text += ("=== HUB TOOLS ===\nThe hub gave you these tools (MCP servers; 'how' = a local HTTP service or command you call yourself):\n"
                 + lines + "\n"
                 "Use them when the task needs them; if a tool returns an error, quote it in your answer.\n"
                 "=== END HUB TOOLS ===\n\n")
    return text


# ----------------------------------------------------------------- per-CLI wiring

def claude_config(folder: Path, attached: list[str], mode: str) -> Path:
    attached = mcp_only(attached)
    path = folder / "job-mcp.json"
    servers = {n: {"type": "stdio", **entry(n, mode)} for n in attached}
    path.write_text(json.dumps({"mcpServers": servers}, ensure_ascii=False), encoding="utf-8")
    return path


def claude_args(folder: Path, attached: list[str], mode: str) -> list[str]:
    attached = mcp_only(attached)
    if not attached:
        return ["--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']
    args = ["--strict-mcp-config", "--mcp-config", str(claude_config(folder, attached, mode))]
    for n in attached:                       # a server-wide rule allows its tools headless
        args += ["--allowedTools", "mcp__" + n]
    for n in attached:
        for tool in deny(n):
            args += ["--disallowedTools", f"mcp__{n}__{tool}"]
    return args


def _toml_str(s: str) -> str:
    return json.dumps(s.replace("\\", "/"), ensure_ascii=False)


def codex_foreign(home: Path | None) -> list[str]:
    """MCP servers of the CODEX_HOME's own config.toml (the owner's apps): switched off in hub jobs."""
    cfg = (home or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")) / "config.toml"
    try:
        import tomllib
        data = tomllib.loads(cfg.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, ImportError):
        return []
    return list((data.get("mcp_servers") or {}).keys())


def codex_args(attached: list[str], mode: str, home: Path | None = None) -> list[str]:
    reg = registry()
    attached = mcp_only(attached)
    # the account's ChatGPT connectors (codex_apps: Canva, Spaces, Plaud... 390 tools in a live job 2026-11-26) are off in hub jobs
    args: list[str] = ["-c", "features.apps=false"]
    for n in codex_foreign(home):
        if n not in attached:
            args += ["-c", f"mcp_servers.{_key(n)}.enabled=false"]
    for n in attached:
        e, k = entry(n, mode), _key(n)
        env = "{" + ", ".join(f"{json.dumps(a)} = {json.dumps(b)}" for a, b in e["env"].items()) + "}"
        args += ["-c", f"mcp_servers.{k}.command={_toml_str(e['command'])}",
                 "-c", f"mcp_servers.{k}.args=[{', '.join(_toml_str(a) for a in e['args'])}]",
                 "-c", f"mcp_servers.{k}.env={env}",
                 "-c", f"mcp_servers.{k}.startup_timeout_sec=60",
                 "-c", f"mcp_servers.{k}.tool_timeout_sec={int(reg[n].get('tool_timeout_sec') or 600)}",
                 # headless `codex exec` runs with approval policy never: without this every MCP call is refused
                 # ("MCP tool call requires approval, but approval policy is never", live 2026-11-26)
                 "-c", f'mcp_servers.{k}.default_tools_approval_mode="approve"']
        if deny(n):
            args += ["-c", f"mcp_servers.{k}.disabled_tools=[{', '.join(json.dumps(t) for t in deny(n))}]"]
    return args


def _key(name: str) -> str:
    """A TOML dotted-key segment: bare when it can be, quoted otherwise (paper-search is bare-safe; 'Dropbox MCP' is not)."""
    return name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else json.dumps(name)


def opencode_config(attached: list[str], mode: str) -> dict[str, Any]:
    """The "mcp" and "tools" parts of OPENCODE_CONFIG_CONTENT ({} when nothing is attached)."""
    attached = mcp_only(attached)
    if not attached:
        return {}
    reg = registry()
    mcp = {}
    for n in attached:
        e = entry(n, mode)
        mcp[n] = {"type": "local", "command": [e["command"], *e["args"]], "environment": e["env"], "enabled": True,
                  "timeout": int(reg[n].get("tool_timeout_sec") or 60) * 1000}
    out: dict[str, Any] = {"mcp": mcp}
    off = {f"{n}_{t}": False for n in attached for t in deny(n)}
    if off:
        out["tools"] = off
    return out


def cursor_slug(workspace: Path) -> str:
    """Cursor's per-workspace folder name under ~/.cursor/projects (C:\\AI\\x\\jx-1 -> C-AI-x-jx-1, checked live 2026-11-26)."""
    return re.sub(r"[^A-Za-z0-9-]+", "-", str(workspace)).strip("-")


def cursor_global() -> list[str]:
    try:
        return list(json.loads((CURSOR_HOME / "mcp.json").read_text(encoding="utf-8-sig")).get("mcpServers", {}))
    except (OSError, ValueError):
        return []


def cursor_prepare(workspace: Path, attached: list[str], mode: str) -> Callable[[], None]:
    """Switch the owner's global Cursor servers off for this workspace and overlay <workspace>/.cursor/mcp.json with
    the attached servers. Returns the function that restores the workspace's .cursor/mcp.json after the run."""
    attached = mcp_only(attached)
    foreign = [n for n in cursor_global() if n not in attached]
    if foreign:
        proj = CURSOR_HOME / "projects" / cursor_slug(workspace)
        try:
            proj.mkdir(parents=True, exist_ok=True)
            (proj / "mcp-disabled.json").write_text(json.dumps(foreign, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    if not attached:
        return lambda: None
    cfg_dir = workspace / ".cursor"
    path = cfg_dir / "mcp.json"
    created_dir = not cfg_dir.exists()
    before = path.read_bytes() if path.exists() else None
    data: dict[str, Any] = {}
    if before is not None:
        try:
            data = json.loads(before.decode("utf-8"))
        except ValueError:
            data = {}
    servers = data.setdefault("mcpServers", {})
    for n in attached:
        servers[n] = entry(n, mode)
    cfg_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def restore() -> None:
        try:
            if before is None:
                path.unlink(missing_ok=True)
                if created_dir and cfg_dir.exists() and not any(cfg_dir.iterdir()):
                    cfg_dir.rmdir()
            else:
                path.write_bytes(before)
        except OSError:
            pass
    return restore
