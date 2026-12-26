"""Daily read-only reconciliation of the project lists (owner 2026-12-24, docs/PROJECT_REGISTRIES_AUDIT_20261224.md).

The hub registry, the Proteus world, the folders in C:\\projects and the GitHub repositories of OWNER are four independent lists.
This module only COMPARES them and reports what one knows and the hub registry does not. It changes nothing. It also reports (owner 2026-12-24) the projects that have no backlog / no docs/PLAN.md and open tasks without a stage.
"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import backlog_ops as bl
import project_registry as pr

INTERVAL = timedelta(hours=24)
PROJECTS_ROOT = Path(r"C:\projects")


def _gh_repos() -> list[dict[str, Any]]:
    try:
        r = subprocess.run(["gh", "repo", "list", "OWNER", "--limit", "300", "--json", "name,isArchived"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=40)
        rows = json.loads(r.stdout) if r.returncode == 0 else []
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    return [x for x in rows if isinstance(x, dict) and x.get("name")]


def _noise(name: str) -> bool:
    low = name.casefold()
    return low.startswith(("backup-", "_", ".")) or low.endswith(("-releases", "-state")) or pr.core(name) != pr.norm(name)


def ignored(root: Path | None = None) -> set[str]:
    """Names the owner/agent decided are not projects (one-off repair repos, archived side repos): <root>/state/registry_sync_ignore.json,
    {"names": {"folder-or-repo": "reason"}}. Absent file = nothing ignored."""
    root = root or pr.EXECUTOR_ROOT
    names = pr._read_json(Path(root) / "state" / "registry_sync_ignore.json").get("names") or {}
    return {pr.norm(n) for n in names}


def backlog_report(data: dict[str, Any], skip: set[str]) -> dict[str, Any]:
    """Per registered project: is a backlog declared and present, is there a plan, which open tasks have no stage."""
    missing, no_plan, no_stage = [], [], {}
    for entry in data["projects"]:
        name, repo = str(entry.get("name") or ""), Path(str(entry.get("path") or ""))
        if pr.norm(name) in skip or not entry.get("confirmed", True) or not repo.is_dir():
            continue
        cfg = entry.get("backlog") if isinstance(entry.get("backlog"), dict) else {}
        if cfg.get("kind") == "google_doc" and cfg.get("file"):
            continue
        target = repo / str(cfg.get("file") or "")
        if not cfg.get("file") or not target.is_file():
            missing.append(name)
            continue
        if not (repo / "docs" / "PLAN.md").is_file():
            no_plan.append(name)
        bare = [t["id"] for t in bl.open_tasks(bl._read(target)[0]) if not t["stage"]]
        if bare:
            no_stage[name] = bare
    return {"projects_without_backlog": missing, "projects_without_plan": no_plan, "tasks_without_stage": no_stage}


def scan(data: dict[str, Any] | None = None, *, projects_root: Path = PROJECTS_ROOT, world: Path | None = None,
         repos: list[dict[str, Any]] | None = None, skip: set[str] | None = None) -> dict[str, Any]:
    data = data or pr.load()
    skip = ignored() if skip is None else skip
    dup_paths = {pr.ntpath.normcase(pr.ntpath.normpath(str(x.get("path") or ""))) for x in data.get("duplicates") or []}
    world = world or pr._world_root()
    known = lambda n: pr.find(n, data) is not None or pr.find_via_world(n, data, world) is not None  # noqa: E731
    folders = []
    if projects_root.is_dir():
        for d in sorted(projects_root.iterdir()):
            if d.is_dir() and not d.is_junction() and not _noise(d.name) and pr.norm(d.name) not in skip and pr.ntpath.normcase(pr.ntpath.normpath(str(d))) not in dup_paths and (d / ".git").exists():
                slug = pr._origin_slug(d)
                if slug.startswith("owner/") and slug.split("/", 1)[1] == d.name.casefold() and pr.checkout_identity(str(d), data) is None:
                    folders.append(d.name)
    gh = [r["name"] for r in (repos or []) if not r.get("isArchived") and not _noise(r["name"]) and pr.norm(r["name"]) not in skip and not known(r["name"])]
    world_missing, empty_link = [], []
    if world is not None:
        for d in sorted(world.glob("entity.project.*")):
            paths = [str(x.get("project_path") or "") for x in pr._read_json(d / "projects.json").get("projects") or []]
            if paths and not any(pr.checkout_identity(p, data) for p in paths):
                world_missing.append(d.name)
    for entry in data["projects"]:
        if not entry.get("proteus") and pr.world_entities_named(entry["name"], world):
            empty_link.append(entry["name"])
    return {"unregistered_folders": folders, "unregistered_repos": gh, "world_project_not_in_hub": world_missing,
            "hub_project_empty_proteus_link": empty_link, **backlog_report(data, skip)}


def tick(root: Path, now: datetime | None = None, *, force: bool = False) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """At most once a day: scan, store the result in <root>/state/registry_sync.json, return (state, anomalies)."""
    now = now or datetime.now(timezone.utc)
    state_file = Path(root) / "state" / "registry_sync.json"
    prev = pr._read_json(state_file)
    try:
        last = datetime.fromisoformat(str(prev.get("at") or ""))
    except ValueError:
        last = None
    if not force and last and now - last < INTERVAL:
        return prev, []
    if not pr.enabled() or not pr.CONFIGURED_REGISTRY:
        return {"skipped": "registry off"}, []
    result = scan(repos=_gh_repos())
    state = {"at": now.isoformat(), **result}
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    anoms = []
    names = result["unregistered_folders"] + result["unregistered_repos"] + result["world_project_not_in_hub"]
    if names:
        anoms.append({"kind": "registry_drift", "severity": "info", "key": "registry_drift",
                      "text": f"реестр проектов хаба не знает {len(names)}: " + ", ".join(names[:6]) + ("…" if len(names) > 6 else "")
                              + " (полный список: state/registry_sync.json)"})
    bare = result["projects_without_backlog"]
    if bare:
        anoms.append({"kind": "backlog_missing", "severity": "info", "key": "backlog_missing",
                      "text": f"проекты без беклога: {len(bare)} ({', '.join(bare[:5])}{'…' if len(bare) > 5 else ''})"})
    stageless = {k: len(v) for k, v in result["tasks_without_stage"].items()}
    if stageless:
        anoms.append({"kind": "backlog_no_stage", "severity": "info", "key": "backlog_no_stage",
                      "text": "задачи без этапа: " + ", ".join(f"{k} {n}" for k, n in sorted(stageless.items(), key=lambda x: -x[1])[:5])})
    return state, anoms
