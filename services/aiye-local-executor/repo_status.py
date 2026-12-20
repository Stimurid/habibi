"""executor_repo_status: read-only git state of local repositories in ONE short call.

Why (2026-12-09): a chat built a long PowerShell command (backticks, quotes, `$`) inside a JavaScript cell to look at
several checkouts; its own cell raised SyntaxError, the retry lost the Code Mode continuation, and nothing reached the
hub. Asking "what is the state of these repos" needs no command text at all: the caller sends paths, the hub runs fixed
git arguments (no shell, no free text) and returns branch, HEAD, cleanliness, ahead/behind, last commits, remotes.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

ROOTS = (Path("C:/projects"), Path("D:/projects"), Path("C:/AI/llm/aiye-executor"))
MAX_PATHS = 8
GIT_TIMEOUT = 15


def _inside_roots(p: Path) -> bool:
    try:
        rp = p.resolve()
    except OSError:
        return False
    for root in ROOTS:
        try:
            rp.relative_to(root.resolve())
            return True
        except (ValueError, OSError):
            continue
    return False


def _git(repo: Path, *args: str) -> tuple[int, str]:
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=GIT_TIMEOUT, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, f"{type(exc).__name__}: {exc}"
    return r.returncode, (r.stdout if r.returncode == 0 else (r.stderr or r.stdout)).strip()


def one(path: str, commits: int = 3) -> dict[str, Any]:
    p = Path(path)
    if not _inside_roots(p):
        return {"path": path, "ok": False, "error": "outside allowed roots (C:/projects, D:/projects, hub runtime)"}
    if not p.exists():
        return {"path": path, "ok": False, "error": "not found"}
    code, top = _git(p, "rev-parse", "--show-toplevel")
    if code != 0:
        return {"path": path, "ok": False, "error": "not a git repository"}
    out: dict[str, Any] = {"path": path, "ok": True}
    _, out["head"] = _git(p, "rev-parse", "HEAD")
    _, out["branch"] = _git(p, "rev-parse", "--abbrev-ref", "HEAD")
    _, status = _git(p, "status", "--porcelain")
    lines = [ln for ln in status.splitlines() if ln.strip()]
    out["clean"] = not lines
    out["changed_count"] = len(lines)
    out["changed_sample"] = lines[:10]
    code, ab = _git(p, "rev-list", "--left-right", "--count", "HEAD...@{upstream}")
    if code == 0 and ab:
        a, _, b = ab.partition("\t")
        out["ahead"], out["behind"] = int(a or 0), int(b or 0)
    else:
        out["upstream"] = "none"
    n = max(1, min(int(commits), 10))
    _, log = _git(p, "log", f"-{n}", "--format=%h %cI %s")
    out["last_commits"] = log.splitlines()
    _, remotes = _git(p, "branch", "-r", "--format=%(refname:short)")
    out["remote_branches"] = remotes.splitlines()[:15]
    return out


def repo_status(paths: list[str] | str, commits: int = 3) -> dict[str, Any]:
    if isinstance(paths, str):
        paths = [paths]
    paths = [p for p in (paths or []) if isinstance(p, str) and p.strip()]
    if not paths:
        return {"ok": False, "error": "paths is empty: pass up to 8 absolute repository paths"}
    if len(paths) > MAX_PATHS:
        return {"ok": False, "error": f"at most {MAX_PATHS} paths per call"}
    return {"ok": True, "repos": [one(p.strip(), commits) for p in paths]}
