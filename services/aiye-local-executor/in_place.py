"""in_place: a code job that works directly in the project's own folder instead of a private git worktree (owner 2026-12-02).

Normal code jobs get `git worktree add -b aiye/exec-<id>` under <root>/worktrees: parallel-safe, but the result sits on a side branch
that nobody merges, and every job re-checks-out the whole project (the 7 GB of manual-worktrees). `in_place=true` is the explicit
alternative for ONE job that the owner or caller waits for:

  * the agent edits the real checkout, on its CURRENT branch, and leaves the changes UNCOMMITTED in the working tree (no snapshot
    commit, no hub commit on the owner's branch, no auto-granted `git commit`);
  * allowed only for agents that take their task on stdin and leave nothing of their own in the folder (claude, codex, codex2);
  * only mode=code + allow_edits on an existing repo (not new_repo), starting from the current state (no `ref`, no `after`);
  * refused while the working tree is dirty (the owner's own edits would be mixed with the agent's: commit or stash first);
  * ONE in-place job per repository at a time (lock file); a second one is refused while the first is queued/running;
  * new files and subfolders are welcome but must follow the project's structure: the agent is told so, and the receipt carries an
    `in_place_layout` report (soft warnings, never a failure) for files dropped in the project root, crowded folders and scratch names.
Kill switch AIYE_IN_PLACE=off.

Default (owner 2026-12-07: "no project branches in the hub, all work in the project folders; commit and push after work"): a code job on an existing
repo with a claude/codex/codex2 agent runs in place WITHOUT being asked, whenever the folder is clean and no other in-place job holds it (else it falls
back to a worktree, as before). When the job ends the hub COMMITS what is in the working tree (message `aiye job <id>`; a failed/timed-out job is committed
as work in progress, never left as an uncommitted pile) and, for a SUCCEEDED job whose hub tests did not FAIL, PUSHES the current branch (never forced; a
failed push is reported in the receipt, the commit stays in the project folder). `worktree: true` asks for the old private worktree. AIYE_IN_PLACE_DEFAULT=off
turns the default off.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

IN_PLACE_AGENTS = ("claude", "codex", "codex2")
CROWDED = 12                      # this many NEW files directly in one folder is a dump, not a structure
ROOT_OK = re.compile(r"(?i)^(readme[^/]*|license[^/]*|changelog[^/]*|\.gitignore|\.gitattributes|pyproject\.toml|package\.json|"
                     r"package-lock\.json|requirements[^/]*\.txt|setup\.(py|cfg)|makefile|dockerfile|\.editorconfig|agents\.md|claude\.md)$")
SCRATCH = re.compile(r"(?i)(^|[\\/._-])(tmp|temp|scratch|backup|bak|copy|untitled)(\d*)([\\/._-]|$)|\(\d+\)")

NOTE = """\
[AIYE in-place job] You are working directly in the project's own folder, on its current branch. Nobody else edits it while you run.
- Leave your changes in the working tree: the hub commits and pushes them when you finish. Do not commit, push, branch, stash, reset or clean.
- Keep to the project's existing structure: put each new file in the folder where files of its kind already live (source next to
  source, tests with tests, docs with docs, scripts with scripts). Read the folder layout first and follow it.
- A new subfolder is fine when a new component needs one: give it a meaningful name and put related files together in it.
- Do not put loose files in the project root unless it is a root file by convention (README, config, license).
- Do not dump many files into one folder; no scratch, temporary, backup or copy files; remove any you create before you finish.
- Touch only what the task needs.

"""


def default_enabled() -> bool:
    return os.environ.get("AIYE_IN_PLACE_DEFAULT", "on").strip().lower() not in ("off", "0", "false", "no")


def commit_all(repo: str, jid: str, status: str, ticket: str, git: Callable[..., str]) -> dict[str, Any]:
    """Commit everything the job left in the project folder (secret-looking paths are unstaged by snapshot_guard). Never raises."""
    out: dict[str, Any] = {"commit": None, "branch": None, "error": None}
    try:
        r = Path(repo)
        git(r, "add", "-A", "--", ".")
        try:
            import snapshot_guard
            snapshot_guard.apply(r, git)
        except Exception:  # noqa: BLE001 - the guard is an extra, never a reason to leave work uncommitted
            pass
        out["branch"] = git(r, "rev-parse", "--abbrev-ref", "HEAD")
        if git(r, "diff", "--cached", "--name-only").strip():
            note = "" if status == "SUCCEEDED" else f" [{status}: work in progress]"
            git(r, "-c", "user.name=aiye-executor", "-c", "user.email=aiye-executor@localhost", "commit", "--no-verify", "-q",
                "-m", f"aiye job {jid}: {ticket or 'in-place work'}{note}")
            out["commit"] = git(r, "rev-parse", "HEAD")
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    return out


def push_current(repo: str, timeout: int = 120) -> dict[str, Any]:
    """git push of the current branch to its remote, fast-forward only (never --force). Returns {pushed, remote, error}."""
    import subprocess
    out: dict[str, Any] = {"pushed": False, "remote": None, "error": None}
    try:
        remotes = subprocess.run(["git", "-C", repo, "remote"], capture_output=True, text=True, timeout=30).stdout.split()
        if not remotes:
            out["error"] = "no remote configured"
            return out
        out["remote"] = "origin" if "origin" in remotes else remotes[0]
        r = subprocess.run(["git", "-C", repo, "push", out["remote"], "HEAD"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout)
        out["pushed"] = r.returncode == 0
        if r.returncode != 0:
            out["error"] = (r.stderr or r.stdout).strip().splitlines()[-1][:240] if (r.stderr or r.stdout).strip() else f"git push exit {r.returncode}"
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    return out


def enabled() -> bool:
    return os.environ.get("AIYE_IN_PLACE", "on").strip().lower() not in ("off", "0", "false", "no")


def lock_path(root: Path, repo: str) -> Path:
    key = hashlib.sha1(os.path.normcase(os.path.abspath(str(repo))).encode("utf-8")).hexdigest()[:16]
    return root / "in_place_locks" / f"{key}.json"


def check(root: Path | None, repo: str, git: Callable[..., str], job_state: Callable[[Path, str], str], jid: str | None = None) -> None:
    """Raise ValueError unless an in-place job may start in `repo` now (clean tree, no other live in-place job)."""
    dirty = git(Path(repo), "status", "--porcelain", "--untracked-files=normal", raw=True).strip()
    if dirty:
        shown = "; ".join(ln.strip() for ln in dirty.splitlines()[:6])
        raise ValueError(f"IN_PLACE_DIRTY: the project folder has uncommitted changes ({shown}"
                         f"{' ...' if len(dirty.splitlines()) > 6 else ''}). An in-place job would mix them with its own. "
                         "Commit or stash them first, or order the job without in_place (it then works in its own worktree).")
    if root is None:
        return
    lock = lock_path(root, repo)
    try:
        held = json.loads(lock.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    other = str(held.get("job_id") or "")
    if other and other != jid:
        try:
            state = job_state(root, other)
        except Exception:  # noqa: BLE001 - an unreadable holder is a stale lock
            state = ""
        if state in ("QUEUED", "RUNNING"):
            raise ValueError(f"IN_PLACE_BUSY: job {other} is already working in place in this project ({state}). One in-place job per "
                             "project at a time: wait for it (executor_status) or order this one without in_place.")


def acquire(root: Path, repo: str, jid: str, git: Callable[..., str], job_state: Callable[[Path, str], str]) -> None:
    check(root, repo, git, job_state, jid)
    lock = lock_path(root, repo)
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(json.dumps({"job_id": jid, "repo": str(repo), "at": time.strftime("%Y-%m-%dT%H:%M:%S")}), encoding="utf-8")


def release(root: Path, repo: str, jid: str) -> None:
    lock = lock_path(root, repo)
    try:
        if json.loads(lock.read_text(encoding="utf-8")).get("job_id") == jid:
            lock.unlink()
    except (OSError, ValueError):
        pass


def layout_report(porcelain: str) -> dict[str, Any]:
    """Soft review of WHERE the agent put new files. Input: `git status --porcelain --untracked-files=all` text."""
    new = [ln[3:].strip().strip('"').replace("\\", "/") for ln in porcelain.splitlines() if ln.startswith("??")]
    warnings: list[str] = []
    per_dir: dict[str, int] = {}
    for path in new:
        folder = path.rsplit("/", 1)[0] if "/" in path else "."
        per_dir[folder] = per_dir.get(folder, 0) + 1
        if "/" not in path and not ROOT_OK.match(path):
            warnings.append(f"new file in the project root: {path}")
        if SCRATCH.search(path):
            warnings.append(f"scratch-looking name: {path}")
    for folder, n in sorted(per_dir.items()):
        if n >= CROWDED:
            warnings.append(f"{n} new files directly in one folder: {folder}")
    top = sorted({p.split("/", 1)[0] for p in new if "/" in p})
    return {"new_files": len(new), "new_top_level_folders": top, "warnings": warnings[:30], "ok": not warnings}
