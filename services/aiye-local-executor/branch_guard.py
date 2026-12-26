"""Branch guard: «один проект — одна ветка master» (owner 2026-12-24).

Read-only. Called from watch.collect every 20 minutes (like the VPN guard). Reports critical anomalies when
  (a) the live tree is not on master,
  (b) master is behind / diverged from origin/master (or has stayed unpushed for `unpushed_hours`),
  (c) branches with commits that are not in master exist (aiye/exec-*, feat/*, claude/*, ...) once they are older than
      `stale_hours`, or a worktree with its own branch has been hanging around longer than `stale_hours`.
Fresh work (a running job's branch) is not an anomaly: only age makes it one. Minimal protection, no enforcement.
"""
from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

MAIN = "master"   # fallback; the main branch is resolved per repository (master_delivery.main_branch)
HUB_REPOS = [r"C:\projects\pantheon-runtimes"]   # besides the live hub checkout; projects.json entries with "branch_guard": true are added
STALE_HOURS = 12
UNPUSHED_HOURS = 6


def _git(repo: Path, *args: str, timeout: int = 30) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:200])
    return r.stdout.strip()


def _an(kind: str, severity: str, key: str, text: str) -> dict[str, Any]:
    return {"kind": kind, "severity": severity, "key": key, "text": text}


def default_repos(live: Path | str | None = None) -> list[Path]:
    """Repositories the guard watches: the live hub checkout, then HUB_REPOS and registry entries flagged branch_guard."""
    import json
    out = [Path(live) if live else Path(__file__).resolve().parents[2]]
    extra = list(HUB_REPOS)
    try:
        data = json.loads(Path(__file__).with_name("projects.json").read_text(encoding="utf-8"))
        extra += [e["path"] for e in data.get("projects", []) if e.get("branch_guard") and e.get("path")]
    except Exception:  # noqa: BLE001
        pass
    for p in extra:
        p = Path(p)
        if p.exists() and (p / ".git").exists() and all(p.resolve() != o.resolve() for o in out):
            out.append(p)
    return out


def check(repo: Path | str, now: datetime | None = None, *, stale_hours: float = STALE_HOURS,
          unpushed_hours: float = UNPUSHED_HOURS, fetch: bool = True) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    repo = Path(repo)
    now = now or datetime.now(timezone.utc)
    import master_delivery
    MAIN = master_delivery.main_branch(repo)   # noqa: N806  per-repository main branch (master, main, ...)
    state: dict[str, Any] = {"repo": str(repo), "main": MAIN}
    anoms: list[dict[str, Any]] = []
    try:
        head = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    except Exception as exc:  # noqa: BLE001
        state["error"] = str(exc)
        return state, [_an("branch_guard_error", "warning", "branch_guard:error", f"сторож веток не смог прочитать git: {exc}")]
    state["live_branch"] = head
    if head != MAIN:
        anoms.append(_an("branch_guard_live_branch", "critical", "branch_guard:live",
                         f"Хаб работает не из основной ветки (сейчас {head}). Новая работа уходит мимо {MAIN}, отдай это агенту."))

    if fetch:
        try:
            _git(repo, "fetch", "--quiet", "origin", MAIN, timeout=25)
        except Exception as exc:  # noqa: BLE001
            state["fetch_error"] = str(exc)
    try:
        behind, ahead = (int(x) for x in _git(repo, "rev-list", "--left-right", "--count", f"origin/{MAIN}...{MAIN}").split())
    except Exception as exc:  # noqa: BLE001
        behind = ahead = 0
        state["origin_error"] = str(exc)
    state["behind"], state["ahead"] = behind, ahead
    if behind and ahead:
        anoms.append(_an("branch_guard_diverged", "critical", "branch_guard:diverged",
                         f"Основная ветка разошлась с репозиторием. Здесь лишних изменений {ahead}, не хватает {behind}; отдай это агенту."))
    elif behind:
        anoms.append(_an("branch_guard_behind", "critical", "branch_guard:behind",
                         f"Основная ветка отстала от репозитория на {behind} изменений. Отдай обновление агенту."))
    elif ahead:
        oldest = _git(repo, "log", f"origin/{MAIN}..{MAIN}", "--format=%ct").split()
        age_h = (now.timestamp() - min(int(t) for t in oldest)) / 3600 if oldest else 0
        state["unpushed_age_h"] = round(age_h, 1)
        if age_h > unpushed_hours:
            anoms.append(_an("branch_guard_unpushed", "critical", "branch_guard:unpushed",
                             f"{ahead} изменений не отправлены в репозиторий уже {int(age_h)} ч. Отдай отправку агенту."))

    stale: list[str] = []
    try:
        rows = _git(repo, "for-each-ref", "--no-merged", MAIN, "--format=%(refname:short)|%(committerdate:unix)", "refs/heads").splitlines()
    except Exception:  # noqa: BLE001
        rows = []
    unmerged = []
    for row in rows:
        name, _, ts = row.partition("|")
        if name == MAIN or not ts.isdigit():
            continue
        unmerged.append(name)
        if (now.timestamp() - int(ts)) / 3600 > stale_hours:
            stale.append(name)
    state["unmerged_branches"] = len(unmerged)
    if stale:
        anoms.append(_an("branch_guard_unmerged", "critical", "branch_guard:unmerged",
                         f"Не влиты в основную ветки агентов: {len(stale)} (старше {int(stale_hours)} ч). Работа сделана и может потеряться. Ветки: " + ", ".join(sorted(stale)[:5])
                         + (" …" if len(stale) > 5 else "")))

    dangling: list[str] = []
    try:
        blocks = _git(repo, "worktree", "list", "--porcelain").split("\n\n")
    except Exception:  # noqa: BLE001
        blocks = []
    main_path = repo.resolve()
    for b in blocks:
        info = dict(line.split(" ", 1) if " " in line else (line, "") for line in b.splitlines())
        path, branch = info.get("worktree"), info.get("branch", "").removeprefix("refs/heads/")
        if not path or not branch or branch == MAIN or Path(path).resolve() == main_path:
            continue
        try:
            gitdir = Path(_git(Path(path), "rev-parse", "--absolute-git-dir"))
            mtime = max((gitdir / n).stat().st_mtime for n in ("HEAD", "index") if (gitdir / n).exists())
        except Exception:  # noqa: BLE001
            continue
        if (now - datetime.fromtimestamp(mtime, tz=timezone.utc)) > timedelta(hours=stale_hours):
            dangling.append(f"{branch}")
    state["dangling_worktrees"] = len(dangling)
    if dangling:
        anoms.append(_an("branch_guard_worktrees", "critical", "branch_guard:worktrees",
                         f"Не убраны рабочие копии агентов: {len(dangling)} (старше {int(stale_hours)} ч). Они занимают место. Ветки: " + ", ".join(sorted(dangling)[:5])
                         + (" …" if len(dangling) > 5 else "")))
    state["ok"] = not anoms
    return state, anoms


def check_all(repos: list[Path | str], now: datetime | None = None, **kw: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Check several repositories. The first one is the primary: its state is returned as is (+ "others"), its anomaly keys are
    unchanged; anomalies of the others get the repo name in key and text."""
    state: dict[str, Any] = {}
    anoms: list[dict[str, Any]] = []
    others: dict[str, Any] = {}
    for i, repo in enumerate(repos):
        st, an = check(repo, now, **kw)
        if i == 0:
            state = st
        else:
            name = Path(repo).name
            others[name] = st
            for a in an:
                a["key"] = f"{a['key']}:{name}"
                a["text"] = f"{name}: {a['text']}"
        anoms += an
    if others:
        state["others"] = others
        state["ok"] = state.get("ok", True) and all(o.get("ok", False) for o in others.values())
    return state, anoms
