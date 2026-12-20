"""Bounded cleanup of `<root>/worktrees`: the job worktrees the hub creates and never removes.

Stdlib only. Every job with a repository gets its own `git worktree` under `<root>/worktrees/<job_id>`
on its own branch `aiye/exec-<id>`; nothing ever deleted them, so the folder grew past 900 checkouts of
whole repositories (disk, and a `git worktree list` the repository has to walk on every operation).

The janitor is a reader by default: `scan()` says what is there and what it judges removable, and only
`apply_removals()` touches the disk. A worktree is removable ONLY when every condition holds:

* it belongs to a job that is TERMINAL and finished more than `job_days` ago (non-job worktrees, e.g.
  `integ-*`, need `other_days` and their branch merged into `origin/master` - see `inspect`);
* its working tree is clean, or every uncommitted path is already inside the hub's own snapshot commit
  for that job (`snapshot_commit` in executor.py), so no delivered work is lost;
* the branch ref still exists in the owning repository: removing the checkout keeps the WORK reachable,
  and the janitor never deletes a branch;
* nothing live is sitting in it: a RUNNING/QUEUED job, a job process still alive, a worktree git itself
  marks `locked`, or the directory the janitor itself runs in.

Anything the janitor cannot read (a damaged `.git` gitfile, an unreadable `git status`, a missing job
record) is KEPT with the reason written down. Uncertainty never removes.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

JOB_ID = re.compile(r"^jx-[a-f0-9]{12}$")
TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT", "INTERRUPTED"}
HANDOFF_FILE = "AIYE_EXECUTOR_TASK.md"          # the hub writes it INTO the worktree; never the agent's work
SNAPSHOT_SUBJECT = "aiye snapshot "              # executor.snapshot_commit
DEFAULT_JOB_DAYS = 3
DEFAULT_OTHER_DAYS = 7
MERGE_TARGET = "origin/master"
LOG_PATHS = 12                                   # uncommitted paths kept per entry in the report
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


# ---- small readers ------------------------------------------------------------------------------

def git_out(cwd: Path, *args: str, timeout: int = 60) -> tuple[int, str, str]:
    """Run git in `cwd`; (returncode, stdout, stderr). A missing git or a timeout is a failure, never a raise:
    these trees are damaged by definition and one bad checkout must not stop the sweep."""
    try:
        p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)
    return p.returncode, p.stdout, p.stderr


def git(cwd: Path, *args: str, timeout: int = 60) -> Optional[str]:
    """Stripped stdout of a successful git command, None when it failed."""
    code, out, _ = git_out(cwd, *args, timeout=timeout)
    return out.strip() if code == 0 else None


def read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        return json.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, UnicodeError):
        return None


def dir_size(path: Path) -> int:
    """Bytes on disk below `path`; unreadable entries count as 0 rather than stopping the walk."""
    total = 0
    for current, _dirs, files in os.walk(path, onerror=lambda _e: None):
        for name in files:
            try:
                total += os.stat(os.path.join(current, name), follow_symlinks=False).st_size
            except OSError:
                pass
    return total


def human(size: Optional[float]) -> str:
    if size is None:
        return "-"
    value = float(size)
    for unit in ("B", "K", "M", "G"):
        if value < 1024 or unit == "G":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}G"


def _key(path: Path) -> str:
    """Comparable form of a path: Windows gitfiles and `git worktree list` disagree on case and separators."""
    return os.path.normcase(os.path.abspath(str(path)))


def _contains(parent: Path, child: Path) -> bool:
    try:
        child.relative_to(parent)
    except ValueError:
        return False
    return True


# ---- the repository a worktree belongs to -------------------------------------------------------

def owning_repo(path: Path) -> tuple[Optional[Path], Optional[Path]]:
    """(repository, git admin directory) read from the worktree's `.git` gitfile.

    A linked worktree has a FILE `.git` holding `gitdir: <repo>/.git/worktrees/<name>`; the repository is
    three levels up. Returns (None, None) when the directory is not a linked worktree at all."""
    gitfile = path / ".git"
    if not gitfile.is_file():
        return None, None
    try:
        text = gitfile.read_text(encoding="utf-8").strip()
    except OSError:
        return None, None
    if not text.startswith("gitdir:"):
        return None, None
    admin = Path(text.split(":", 1)[1].strip())
    if admin.parent.name != "worktrees" or admin.parent.parent.name != ".git":
        return None, admin                       # an unexpected layout: report the admin dir, judge nothing
    return admin.parent.parent.parent, admin


def registered(repo: Path) -> dict[str, dict[str, Any]]:
    """`git worktree list --porcelain` of one repository, keyed by normalized path.

    Per entry: `head`, `branch` (empty when detached), `locked` (git's own "do not touch this" marker,
    which the janitor always honours) and `prunable`."""
    out = git(repo, "worktree", "list", "--porcelain", timeout=120)
    found: dict[str, dict[str, Any]] = {}
    if out is None:
        return found
    current: dict[str, Any] = {}
    for line in out.splitlines() + [""]:
        if not line.strip():
            if current:
                found[_key(Path(current.pop("path")))] = current
            current = {}
            continue
        field, _, value = line.partition(" ")
        if field == "worktree":
            current = {"path": value, "head": "", "branch": "", "locked": False, "prunable": False}
        elif field == "HEAD":
            current["head"] = value
        elif field == "branch":
            current["branch"] = value.rpartition("refs/heads/")[2] or value
        elif field in ("locked", "prunable"):
            current[field] = True
    return found


def branch_tips(repo: Path) -> dict[str, str]:
    """Every local branch of one repository -> its tip SHA. One call: a hub repository carries a branch per
    job, and asking `rev-parse` once per worktree would be hundreds of git processes."""
    out = git(repo, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads", timeout=120)
    tips: dict[str, str] = {}
    for line in (out or "").splitlines():
        name, _, sha = line.rpartition(" ")
        if name and sha:
            tips[name] = sha
    return tips


def repo_info(repo: Path) -> dict[str, Any]:
    """What one owning repository has to say, read once for all of its worktrees."""
    return {"worktrees": registered(repo), "branches": branch_tips(repo)}


def merged_into(repo: Path, sha: str, target: str = MERGE_TARGET) -> Optional[bool]:
    """Is `sha` already contained in `target`? None when the target ref does not exist here (unknown -> keep)."""
    if not sha or git(repo, "rev-parse", "--verify", "--quiet", target) is None:
        return None
    code, _, _ = git_out(repo, "merge-base", "--is-ancestor", sha, target)
    return code == 0


# ---- what the job itself says ---------------------------------------------------------------------

def job_record(root: Path, job_id: str) -> dict[str, Any]:
    """State, finish time, branch and recorded pid of a job, as far as its folder still tells us."""
    folder = root / "jobs" / job_id
    status = read_json(folder / "status.json") or {}
    receipt = read_json(folder / "receipt.json") or {}
    state = status.get("state") or receipt.get("state") or ""
    finished = receipt.get("ended_at") or (status.get("updated_at") if state in TERMINAL else None)
    return {
        "state": state or "NO_JOB_RECORD",
        "finished_at": finished,
        "pid": status.get("pid"),
        # the hub names the branch after the job; the receipt is the record of what it really used
        "branch": receipt.get("git_branch") or "aiye/exec-" + job_id[3:],
    }


def process_alive(pid: Any) -> bool:
    """Best-effort: is the job's recorded process still running? (executor's own probe; False when unknown.)"""
    try:
        import executor                           # lazy: executor imports this module at its top
    except Exception:                             # noqa: BLE001 - a liveness probe must never break the sweep
        return False
    return executor.pid_alive(pid)


def age_days(stamp: Optional[str], path: Path, now: datetime) -> tuple[Optional[float], str, str]:
    """(age in days, the timestamp used, where it came from). Falls back to the directory's mtime."""
    when, source = None, ""
    if stamp:
        try:
            when, source = datetime.fromisoformat(str(stamp).replace("Z", "+00:00")), "job record"
        except ValueError:
            when = None
    if when is None:
        try:
            when, source = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc), "directory mtime"
        except OSError:
            return None, "", "unknown"
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return round((now - when).total_seconds() / 86400.0, 2), when.isoformat(timespec="seconds"), source


# ---- the working tree ------------------------------------------------------------------------------

def status_entries(worktree: Path) -> Optional[list[tuple[str, str]]]:
    """[(porcelain code, path)] of everything uncommitted or untracked; None when git could not say."""
    code, out, _ = git_out(worktree, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all",
                           timeout=120)
    if code != 0:
        return None
    return [(item[:2], item[3:]) for item in out.split("\0") if len(item) > 3]


def snapshot_sha(worktree: Path, job_id: str) -> str:
    """SHA of the hub's snapshot commit for this job on the checked-out branch, '' when there is none."""
    out = git(worktree, "log", "-n", "50", "--format=%H %s")
    if not out:
        return ""
    for line in out.splitlines():
        sha, _, subject = line.partition(" ")
        if subject.startswith(SNAPSHOT_SUBJECT + job_id):
            return sha
    return ""


def uncaptured_paths(worktree: Path, entries: list[tuple[str, str]], sha: str) -> list[str]:
    """Uncommitted paths that would really be LOST by removing this worktree.

    The hub's handoff file is its own and never counts. When the job has a snapshot commit (`sha`), everything
    that `git add -A` put into it is already safe on the branch, so only paths that still differ from the
    snapshot (or appeared after it) count."""
    dirty = sorted({p for _code, p in entries if p != HANDOFF_FILE})
    if not dirty or not sha:
        return dirty
    changed = git(worktree, "diff", "--name-only", sha)
    if changed is None:
        return dirty                              # cannot compare -> assume nothing is captured
    untracked = {p for code, p in entries if code == "??" and p != HANDOFF_FILE}
    return sorted(untracked | {p for p in changed.splitlines() if p and p != HANDOFF_FILE})


# ---- judgement ---------------------------------------------------------------------------------------

def inspect(root: Path, path: Path, *, now: datetime, job_days: float, other_days: float,
            with_size: bool, live_paths: list[Path], repos: dict[str, dict[str, Any]],
            alive: Callable[[Any], bool]) -> dict[str, Any]:
    """One worktree directory: what it is, and every reason it must be kept (empty reasons = removable)."""
    name = path.name
    job_id = name if JOB_ID.match(name) else ""
    entry: dict[str, Any] = {
        "name": name, "path": str(path), "kind": "job" if job_id else "other", "job_id": job_id,
        "state": "", "finished_at": "", "age_source": "", "age_days": None,
        "bytes": dir_size(path) if with_size else None,
        "repo": "", "branch": "", "branch_exists": None, "branch_tip": "",
        "merged_into_master": None, "locked": False, "dirty": None,
        "uncaptured": [], "uncaptured_count": 0, "snapshot": "", "reasons": [], "removable": False,
    }
    reasons: list[str] = entry["reasons"]

    for live in live_paths:
        if _contains(path, live):
            reasons.append("a live process (the janitor itself) is inside this worktree")
            break

    repo, admin = owning_repo(path)
    if repo is None:
        reasons.append("not a linked git worktree" if admin is None
                       else "unexpected git admin layout: " + str(admin))
        return entry
    entry["repo"] = str(repo)
    if admin is not None and not admin.is_dir():
        reasons.append("its git admin directory is gone (run `git worktree prune` and look by hand)")
        return entry

    if _key(repo) not in repos:
        repos[_key(repo)] = repo_info(repo)
    known = repos[_key(repo)]
    reg = known["worktrees"].get(_key(path))
    if reg is None:
        reasons.append("the repository does not list it as a worktree")
        return entry
    entry["locked"] = bool(reg["locked"])
    if entry["locked"]:
        reasons.append("git marks this worktree locked")

    # state and age
    if job_id:
        rec = job_record(root, job_id)
        entry["state"] = rec["state"]
        entry["branch"] = rec["branch"]
        if rec["state"] == "NO_JOB_RECORD":
            reasons.append("no job record: state unknown")
        elif rec["state"] not in TERMINAL:
            reasons.append(f"job is {rec['state']}")
        if alive(rec["pid"]):
            reasons.append(f"the job's process {rec['pid']} is still alive")
        days, stamp, source = age_days(rec["finished_at"], path, now)
        limit = job_days
    else:
        entry["state"] = "n/a (not a hub job)"
        entry["branch"] = reg["branch"]
        days, stamp, source = age_days(None, path, now)
        limit = other_days
    entry.update(age_days=days, finished_at=stamp, age_source=source)
    if days is None:
        reasons.append("age unknown")
    elif days < limit:
        reasons.append(f"only {days:.1f}d old (keep {limit:g}d)")

    # the work must stay reachable: the branch ref, never the checkout, is what holds it
    entry["branch_tip"] = known["branches"].get(entry["branch"], "")
    entry["branch_exists"] = bool(entry["branch_tip"]) if entry["branch"] else None
    if entry["branch"] and not entry["branch_tip"]:
        reasons.append(f"branch {entry['branch']} no longer exists: removing would make the work unreachable")

    # nothing uncommitted may be lost
    entries = status_entries(path)
    if entries is None:
        reasons.append("git status is unreadable here")
    else:
        entry["dirty"] = len(entries)
        uncaptured: list[str] = []
        if entries:               # a clean worktree needs no snapshot lookup: that is the common case of 900
            entry["snapshot"] = snapshot_sha(path, job_id) if job_id else ""
            uncaptured = uncaptured_paths(path, entries, entry["snapshot"])
        entry["uncaptured_count"] = len(uncaptured)
        entry["uncaptured"] = uncaptured[:LOG_PATHS]        # the reason needs a sample, not a whole diff
        if uncaptured:
            reasons.append(f"{len(uncaptured)} uncommitted path(s) no snapshot captured")

    # a non-job worktree (integ-*, a hand-made checkout) carries no job evidence: require its work in master
    if not job_id:
        entry["merged_into_master"] = merged_into(repo, entry["branch_tip"] or reg["head"])
        if entry["merged_into_master"] is None:
            reasons.append(f"cannot tell whether its branch is in {MERGE_TARGET}")
        elif not entry["merged_into_master"]:
            reasons.append(f"branch is not fully merged into {MERGE_TARGET}")

    entry["removable"] = not reasons
    return entry


def scan(root: Path, *, now: Optional[datetime] = None, job_days: float = DEFAULT_JOB_DAYS,
         other_days: float = DEFAULT_OTHER_DAYS, keep_last: int = 0, with_size: bool = True,
         live_paths: Optional[list[Path]] = None,
         alive: Callable[[Any], bool] = process_alive) -> dict[str, Any]:
    """Read-only sweep of `<root>/worktrees`. Changes nothing, on disk or in git."""
    now = now or datetime.now(timezone.utc)
    if live_paths is None:
        live_paths = [Path.cwd().resolve(), Path(__file__).resolve()]
    repos: dict[str, dict[str, Any]] = {}
    folder = root / "worktrees"
    entries = [inspect(root, p, now=now, job_days=job_days, other_days=other_days, with_size=with_size,
                       live_paths=live_paths, repos=repos, alive=alive)
               for p in sorted(folder.iterdir()) if p.is_dir()] if folder.is_dir() else []

    if keep_last > 0:
        jobs = sorted((e for e in entries if e["kind"] == "job"),
                      key=lambda e: (e["finished_at"] or "", e["name"]), reverse=True)
        for e in jobs[:keep_last]:
            e["reasons"].append(f"among the newest {keep_last} job worktrees (--keep-last)")
            e["removable"] = False

    removable = [e for e in entries if e["removable"]]
    return {
        "generated_at": now.isoformat(timespec="seconds"), "root": str(root),
        "policy": {"job_days": job_days, "other_days": other_days, "keep_last": keep_last,
                   "merge_target": MERGE_TARGET, "sized": with_size},
        "applied": False, "bytes_freed": 0, "removed": 0,
        "totals": {
            "worktrees": len(entries), "jobs": sum(e["kind"] == "job" for e in entries),
            "other": sum(e["kind"] == "other" for e in entries), "removable": len(removable),
            "bytes": sum(e["bytes"] or 0 for e in entries) if with_size else None,
            "removable_bytes": sum(e["bytes"] or 0 for e in removable) if with_size else None,
        },
        "entries": entries,
    }


# ---- the only part that touches the disk --------------------------------------------------------------

def remove_worktree(repo: Path, path: Path) -> str:
    """Remove ONE worktree through its owning repository. '' on success, the git error otherwise.

    `git worktree remove` deletes the checkout and its admin directory - never the branch, so the work
    stays reachable."""
    code, out, err = git_out(repo, "worktree", "remove", "--force", str(path), timeout=300)
    if code != 0:
        return ((err or out).strip() or "git worktree remove failed")[-300:]
    if path.exists():
        return "git reported success but the directory is still there"
    return ""


def apply_removals(report: dict[str, Any]) -> dict[str, Any]:
    """Remove every worktree `scan` judged removable, then prune each repository once. Mutates `report`."""
    touched: list[Path] = []
    for entry in report["entries"]:
        if not entry["removable"]:
            continue
        repo = Path(entry["repo"])
        error = remove_worktree(repo, Path(entry["path"]))
        entry["removed"] = not error
        if error:
            entry["error"] = error
        else:
            report["bytes_freed"] += entry["bytes"] or 0
            report["removed"] += 1
            if repo not in touched:
                touched.append(repo)
    for repo in touched:
        git(repo, "worktree", "prune", timeout=300)
    report["applied"] = True
    return report


def write_report(root: Path, report: dict[str, Any]) -> Path:
    """Durable evidence of what was removed and what was kept, under `<root>/logs`."""
    folder = root / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = str(report["generated_at"])[:10]
    path, n = folder / f"janitor-{stamp}.json", 2
    while path.exists():                          # several runs a day must not overwrite each other's evidence
        path, n = folder / f"janitor-{stamp}-{n}.json", n + 1
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    return path


def run(root: Path, *, apply: bool = False, **options: Any) -> dict[str, Any]:
    """Dry run by default: scan and report. With `apply=True` also remove and write the JSON report."""
    report = scan(root, **options)
    if apply:
        apply_removals(report)
        report["report_path"] = str(write_report(root, report))
    return report


def format_table(report: dict[str, Any]) -> str:
    head = (f"{'worktree':24s} {'state':16s} {'age_d':>7s} {'size':>8s} {'dirty':>6s} "
            f"{'branch':8s} {'verdict':9s} why")
    lines = [head]
    for e in report["entries"]:
        branch = "-" if e["branch_exists"] is None else ("ok" if e["branch_exists"] else "GONE")
        verdict = "REMOVED" if e.get("removed") else ("remove" if e["removable"] else "keep")
        why = e.get("error") or "; ".join(e["reasons"])
        age = "-" if e["age_days"] is None else format(e["age_days"], ".1f")
        dirty = "-" if e["dirty"] is None else str(e["dirty"])
        lines.append(f"{e['name'][:24]:24s} {str(e['state'])[:16]:16s} {age:>7s} "
                     f"{human(e['bytes']):>8s} {dirty:>6s} {branch:8s} {verdict:9s} {why}")
    t = report["totals"]
    lines.append(f"\n{t['worktrees']} worktrees ({t['jobs']} jobs, {t['other']} other), "
                 f"{t['removable']} removable, {human(t['removable_bytes'])} of {human(t['bytes'])}")
    if report["applied"]:
        lines.append(f"removed {report['removed']}, freed {human(report['bytes_freed'])}; "
                     f"report: {report.get('report_path', '')}")
    else:
        lines.append("dry run: nothing was removed and no report was written (add --apply)")
    return "\n".join(lines)
