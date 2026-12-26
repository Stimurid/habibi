"""Deliver an accepted code job into master (owner 2026-12-24: «один проект — одна ветка master»).

A hub code job ends on its own branch `aiye/exec-*` in its own worktree. Once the owner/reviewer ACCEPTS it
(`aiye-exec rate <job> accepted`, MCP `executor_rate`) or runs `aiye-exec deliver <job>`, the branch is merged into master of the
live checkout, pushed, and then the branch + worktree are removed. Chains `--after` / `@after` are not touched: they pin the
predecessor's SHA (receipt.git_head), and a merge (fast-forward when possible, a merge commit otherwise) keeps every original
commit reachable from master. Nothing is thrown away:
  * a merge conflict is aborted and reported, branch and worktree stay (both sides kept);
  * the branch is deleted only with `git branch -d` (git refuses unless it is merged into HEAD=master);
  * the worktree is removed only without --force (a dirty one stays and is reported).
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

MAIN = "master"   # fallback only: the real main branch is resolved per repository by main_branch()
BRANCH_RE = re.compile(r"aiye/exec-[0-9a-f]+")


def _git(repo: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def _out(r: subprocess.CompletedProcess) -> str:
    return (r.stderr or r.stdout or "").strip()[:300]


def _registry_default_ref(repo: Path) -> str:
    """default_ref of the hub project registry entry whose path is this repo ('' if none / unreadable)."""
    try:
        import json
        data = json.loads((Path(__file__).with_name("projects.json")).read_text(encoding="utf-8"))
        here = str(repo.resolve()).lower().rstrip("\\/")
        for e in data.get("projects", []):
            if str(Path(e.get("path", "")).resolve()).lower().rstrip("\\/") == here:
                return str(e.get("default_ref") or "")
    except Exception:  # noqa: BLE001
        pass
    return ""


def main_branch(repo: Path | str) -> str:
    """Main branch of THIS repository: origin/HEAD, else the hub registry's default_ref, else master/main by existence."""
    repo = Path(repo)

    def exists(b: str) -> bool:
        return bool(b) and _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{b}").returncode == 0

    r = _git(repo, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    if r.returncode == 0:
        b = r.stdout.strip().removeprefix("refs/remotes/origin/")
        if exists(b):
            return b
    b = _registry_default_ref(repo)
    if exists(b):
        return b
    for b in ("master", "main"):
        if exists(b):
            return b
    head = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    return head if head and head != "HEAD" else MAIN


def deliver_branch(repo: Path | str, branch: str, *, push: bool = True, cleanup: bool = True) -> dict[str, Any]:
    """Merge `branch` into master of `repo` (the live checkout), push, clean up. Never raises: returns {ok, status, ...}."""
    repo = Path(repo)
    res: dict[str, Any] = {"ok": False, "branch": branch}
    if not BRANCH_RE.fullmatch(branch):
        return {**res, "status": "SKIPPED_NOT_HUB_BRANCH"}
    main = main_branch(repo)
    res["main"] = main
    head = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if head.returncode != 0 or head.stdout.strip() != main:
        return {**res, "status": "BLOCKED_LIVE_NOT_ON_MASTER", "detail": head.stdout.strip() or _out(head), "expected": main}
    if _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
        return {**res, "status": "BRANCH_GONE"}
    if (repo / ".git" / "index.lock").exists():
        return {**res, "status": "BLOCKED_GIT_BUSY"}

    already = _git(repo, "merge-base", "--is-ancestor", branch, main).returncode == 0
    if not already:
        # someone's uncommitted edits in the live tree must not be fought: refuse when they touch files the branch changes
        dirty = {ln[3:].split(" -> ")[-1].strip('"') for ln in _git(repo, "status", "--porcelain").stdout.splitlines() if ln.strip()}
        base = _git(repo, "merge-base", main, branch).stdout.strip()
        changed = set(_git(repo, "diff", "--name-only", f"{base}..{branch}").stdout.split())
        overlap = sorted(dirty & changed)
        if overlap:
            return {**res, "status": "BLOCKED_DIRTY_OVERLAP", "detail": ", ".join(overlap[:8])}
        m = _git(repo, "merge", "--ff-only", branch)
        res["how"] = "ff"
        if m.returncode != 0:
            res["how"] = "merge-commit"
            m = _git(repo, "merge", "--no-edit", "-m", f"merge {branch} into {main} (accepted hub job)", branch)
            if m.returncode != 0:
                _git(repo, "merge", "--abort")
                return {**res, "status": "CONFLICT_KEPT_BOTH", "detail": _out(m)}
    else:
        res["how"] = "already-in-master"

    if push:
        p = _git(repo, "push", "origin", main, timeout=180)
        res["pushed"] = p.returncode == 0
        if p.returncode != 0:
            res["push_error"] = _out(p)
    if cleanup:
        res["cleanup"] = cleanup_branch(repo, branch, main)
    res["ok"] = True
    res["status"] = "DELIVERED" if res.get("pushed", True) else "DELIVERED_NOT_PUSHED"
    return res


def cleanup_branch(repo: Path, branch: str, main: str | None = None) -> dict[str, Any]:
    """Remove the branch's worktree (not forced) and the branch (-d: only if merged). Reports what stayed."""
    out: dict[str, Any] = {}
    main = main or main_branch(repo)
    if _git(repo, "merge-base", "--is-ancestor", branch, main).returncode != 0:
        return {"kept": f"not merged into {main}"}
    wt = _git(repo, "worktree", "list", "--porcelain").stdout.split("\n\n")
    for block in wt:
        info = dict(line.split(" ", 1) if " " in line else (line, "") for line in block.splitlines())
        if info.get("branch") == f"refs/heads/{branch}" and info.get("worktree"):
            r = _git(repo, "worktree", "remove", info["worktree"])
            out["worktree_removed"] = r.returncode == 0
            if r.returncode != 0:
                out["worktree_kept"] = _out(r)
    r = _git(repo, "branch", "-d", branch)
    out["branch_deleted"] = r.returncode == 0
    if r.returncode != 0:
        out["branch_kept"] = _out(r)
    return out


def deliver_job(job_folder: Path) -> dict[str, Any]:
    """Deliver a finished hub code job by its receipt. Only committed code jobs on an aiye/exec-* branch qualify."""
    import json
    try:
        rec = json.loads((Path(job_folder) / "receipt.json").read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": "NO_RECEIPT", "detail": str(exc)[:100]}
    branch, repo = str(rec.get("git_branch") or ""), rec.get("repo")
    if rec.get("mode") != "code" or not branch or not repo:
        return {"ok": False, "status": "SKIPPED_NOT_CODE_JOB"}
    if not (rec.get("git_evidence") or {}).get("committed_delta"):
        return {"ok": False, "status": "SKIPPED_NO_COMMITTED_DELTA"}
    return deliver_branch(Path(repo), branch)
