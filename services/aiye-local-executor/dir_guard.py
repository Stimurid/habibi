"""Owner rule ONE_PROJECT_ONE_DIR (C:\\projects\\AGENTS.md, 2026-11-03) enforced by the hub itself, not by asking chats.

Why (2026-11-25): 13 extra `pallada-*` folders in C:\\projects (+ 81 git worktrees of one repo) were all created by chat
commands run through executor_host_exec on AORUS (host-relay-audit.jsonl), none by hub jobs.

What it does: before host_exec runs a command on a guarded host, the command text is scanned. A command that CREATES a new
first-level folder under a guarded root (default C:\\projects) is NOT run and gets a refusal with `rule: ONE_PROJECT_ONE_DIR`.
"Creates" = git worktree add / git clone / gh repo clone / git init <dir> / mkdir / md / New-Item / robocopy / xcopy /
Copy-Item / Move-Item / cp / mv / Expand-Archive / git archive-extract style targets whose first-level folder under the root
does not exist yet and is not allow-listed. Sub-folders of an EXISTING project, paths outside the root (C:\\AI\\llm\\..., D:\\AI,
%TEMP%), and everything else pass untouched.

Honest limits: this is a static scan of the command text, a tripwire against the observed habit, not a sandbox. A command that
builds the path at run time ("C:\\pro"+"jects\\x") is not seen. Hub JOB agents are not hooked here (their CLIs have their own
permission systems); use `python dir_guard.py check "<command>"` to preview any command.

Config (all optional) in dir_guard.json next to this file; DEFAULTS below. Kill switch: environment AIYE_DIR_GUARD=off for the
supervisor/MCP process. Every refusal is audited by the caller (host-relay-audit.jsonl) and appended to dir-guard.log.
Linux hosts (linux-box, server1) are NOT guarded: they have their own layout; only hosts listed in `hosts` are.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "dir_guard.json"
LOG_PATH = Path(r"C:\AI\llm\aiye-executor\dir-guard.log")
RULE = "ONE_PROJECT_ONE_DIR"

DEFAULTS: dict[str, Any] = {
    "roots": ["C:\\projects"],
    "hosts": ["aorustim"],
    # first-level names (fnmatch, case-insensitive) that may always be created under a root; the owner adds a name here to
    # start a genuinely new project
    "allow_names": [],
    # the hub itself
    "allow_names_always": ["aorus-ecosystem-live"],
}

_VERB = re.compile(
    r"(?<![\w-])(?:git\s+(?:-C\s+\S+\s+)?(?:worktree\s+add|clone|init)|gh\s+repo\s+clone|mkdir|md|new-item|ni|robocopy|xcopy|"
    r"copy-item|cpi|copy|cp|move-item|mi|move|mv|expand-archive|rename-item|tar|unzip|7z)(?![\w-])", re.I)


def config() -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    try:
        if CONFIG_PATH.exists():
            loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update({k: v for k, v in loaded.items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    return cfg


def enabled() -> bool:
    return os.environ.get("AIYE_DIR_GUARD", "on").strip().lower() not in ("off", "0", "false", "no")


def guarded_host(host: str) -> bool:
    return str(host) in config()["hosts"]


def _norm(p: str) -> str:
    return p.replace("/", "\\").rstrip("\\")


def _first_level_targets(command: str, roots: list[str]) -> list[tuple[str, str]]:
    """(root, first-level name) for every path in the command that points at or below <root>\\<name>."""
    out: list[tuple[str, str]] = []
    for root in roots:
        r = _norm(root)
        # quoted or bare, either slash direction, optional $env-free literal; name stops at a separator/quote/space
        pat = re.compile(re.escape(r).replace("\\\\", r"[\\/]+") + r"[\\/]+([^\\/\s'\"`;,|)(<>*?]+)", re.I)
        for m in pat.finditer(command):
            out.append((root, m.group(1)))
    return out


def _allowed(name: str, cfg: dict[str, Any]) -> bool:
    return any(fnmatch(name.lower(), pat.lower()) for pat in list(cfg["allow_names"]) + list(cfg["allow_names_always"]))


def check(command: str, *, exists=os.path.exists) -> dict[str, Any] | None:
    """None = fine. Otherwise the refusal dict (ok False, rule, error, new_dirs). `exists` is injectable for tests."""
    cfg = config()
    if not isinstance(command, str) or not _VERB.search(command):
        return None
    new_dirs: list[str] = []
    for root, name in _first_level_targets(command, cfg["roots"]):
        if name in (".", "..") or _allowed(name, cfg):
            continue
        if exists(os.path.join(root, name)):
            continue                                # an existing project / folder: its sub-folders are the project's business
        full = root.rstrip("\\") + "\\" + name
        if full not in new_dirs:
            new_dirs.append(full)
    if not new_dirs:
        return None
    return {"ok": False, "rule": RULE, "refused": True, "new_dirs": new_dirs,
            "error": (f"{RULE}: refused, nothing was run. The command would create a new folder under {cfg['roots'][0]} "
                      f"({', '.join(new_dirs)}). Owner rule: one project - one canonical folder. Use branches inside "
                      "C:\\projects\\<project>; put git worktrees and test copies in C:\\AI\\llm\\... (hub worktrees) or a temporary "
                      "folder the hub cleans itself (D:\\AI\\_<name> or %TEMP%), never a sibling folder in C:\\projects. "
                      "A genuinely new project is created by the owner (adds its name to dir_guard.json `allow_names`).")}


def log_refusal(host: str, command: str, verdict: dict[str, Any]) -> None:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "host": host, "rule": RULE,
                                "new_dirs": verdict["new_dirs"], "cmd": command[:300]}, ensure_ascii=False) + "\n")
    except OSError:
        pass


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "check":
        res = check(sys.argv[2])
        print(json.dumps(res or {"ok": True, "rule": RULE, "note": "would pass the guard"}, ensure_ascii=False, indent=1))
        raise SystemExit(3 if res else 0)
    print('usage: python dir_guard.py check "<command>"')
