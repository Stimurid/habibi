"""Project map built from the hub itself (draft registry; Agentum's verified registry AGT-REG-001 replaces it later).

For the last 7 days of `jobs/*/spec.json`: ticket prefix -> canonical repository(ies) + clients + last activity. Work copies are NOT projects:
worktrees, dated clones (`*-20261124`), `_hub_temp_*` intake copies and `jobs/*/workspace` are folded into the ONE canonical repository
(origin URL -> `C:\\projects\\<repo name>`; `git rev-parse --git-common-dir`; string cleanup when the copy is gone).
Per project: `*BACKLOG*.md` files of the canonical repo with open-item counts, open GitHub issues (`gh issue list`, read-only, bounded, an error never
breaks the map), the offers rule (`project_offers.json`, edited by the owner: ask by default, never for personal topics).

`python executor.py project-map` prints the table and writes <root>/project_map.json. Read-only everywhere except that one file.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

SCHEMA = "AIYE_PROJECT_MAP_v1"
OFFERS_FILE = "project_offers.json"
MAP_FILE = "project_map.json"
PROJECTS_ROOT = Path(os.environ.get("AIYE_PROJECTS_ROOT", r"C:\projects"))

# the owner edits <root>/project_offers.json; these are the defaults written there on first run. "never" = personal, the hub never offers or works.
DEFAULT_OFFERS: dict[str, Any] = {
    "default": "ask",
    "never_prefixes": ["HEALTH", "GEMOTEST", "TG", "TELEGRAM", "PERSONAL"],
    "never_repo_words": ["telegram", "gemotest", "health"],
    "projects": {},            # PREFIX -> {"offers": "ask|allow|never", "repo": "C:\\projects\\x" (optional hint), "note": ""}
}
DATED = re.compile(r"[-_]\d{8}(?:[-_].*)?$")
# Only the job's own WORKSPACE is a job location (`jobs/<jid>/workspace`). The hub keeps its per-run temp root beside
# the job log (`...\jobs\<jid>\test-tmp-*`) and puts worktrees in `worktrees/`, so a pattern that matched ANY folder
# under `jobs\` dropped real repositories from the map - the temp path of the hub's own test run included.
JOB_WORKSPACE = re.compile(r"[\\/]jobs[\\/][^\\/]+[\\/]workspace([\\/]|$)", re.I)
TEMP = re.compile(r"[\\/]_hub_temp_[^\\/]*", re.I)
BACKLOG_DIRS = ("", "docs", "docs/plans", "plans", "ops", "backlogs")
BACKLOG_NAME = re.compile(r"backlog.*\.md$", re.I)          # BACKLOG.md, PROJECTG_OPEN_BACKLOG.md, PALLADA_BOARD_BACKLOG_CURRENT.md
GH_TIMEOUT = 20
GH_BUDGET_SECONDS = 90
GH_LIMIT = 15
ISSUE_CACHE_SECONDS = 3600


def utc(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).isoformat(timespec="seconds")


def _ts(value: Any) -> float | None:
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except (TypeError, ValueError):
        return None


def _jread(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def _jwrite(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + os.urandom(4).hex() + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- offers config

def offers_config(root: Path, create: bool = False) -> dict[str, Any]:
    path = Path(root) / OFFERS_FILE
    cfg = json.loads(json.dumps(DEFAULT_OFFERS))
    over = _jread(path, None)
    if isinstance(over, dict):
        for k, v in over.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    elif create and not path.exists():
        _jwrite(path, DEFAULT_OFFERS)
    return cfg


def offers_for(prefix: str, repos: list[str], cfg: dict[str, Any]) -> str:
    """ask (default) | allow | never. Personal topics are `never` whatever else says: by prefix, or by a word in the repo name."""
    pre = prefix.upper()
    own = (cfg.get("projects") or {}).get(pre) or {}
    if pre in {str(x).upper() for x in cfg.get("never_prefixes") or []}:
        return "never"
    for r in repos:
        low = r.lower()
        if any(w and w.lower() in low for w in cfg.get("never_repo_words") or []):
            return "never"
    val = str(own.get("offers") or cfg.get("default") or "ask").lower()
    return val if val in ("ask", "allow", "never") else "ask"


# ---------------------------------------------------------------- repository normalization

def _git(path: str, *args: str, timeout: int = 10) -> str | None:
    try:
        r = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def slug_of(url: str | None) -> str | None:
    m = re.search(r"github\.com[:/]+([^/]+/[^/]+?)(?:\.git)?/?$", url or "")
    return m.group(1) if m else None


def _norm_path(p: str) -> str:
    p = os.path.normpath(p.replace("/", os.sep))
    if re.match(r"^[Dd]:\\projects\\", p) and (PROJECTS_ROOT / p.split("\\", 2)[2].split("\\")[0]).exists():
        p = str(PROJECTS_ROOT) + p[len("D:\\projects"):]          # D:\projects is the physical home of junctions under C:\projects
    return p


def string_fallback(path: str) -> str | None:
    """The copy is gone (or not a repo): cut job workspaces, `_hub_temp_*`, dated suffixes; keep the first folder under C:\\projects."""
    if not path or JOB_WORKSPACE.search(path):
        return None
    p = TEMP.sub("", _norm_path(path))
    try:
        rel = Path(p).relative_to(PROJECTS_ROOT)
    except ValueError:
        return p
    first = DATED.sub("", rel.parts[0]) if rel.parts else ""
    return str(PROJECTS_ROOT / first) if first else None


def identity(path: str, cache: dict[str, dict[str, Any]], _depth: int = 0) -> dict[str, Any]:
    """{exists, origin_slug, common_root} of one work copy; a local-path origin is followed once."""
    if path in cache:
        return cache[path]
    out: dict[str, Any] = {"path": path, "exists": False, "slug": None, "common_root": None}
    cache[path] = out
    if not path or not Path(path).is_dir():
        return out
    common = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common is None:
        return out
    out["exists"] = True
    cr = os.path.normpath(common)
    out["common_root"] = _norm_path(os.path.dirname(cr) if os.path.basename(cr) == ".git" else cr)
    origin = _git(path, "config", "--get", "remote.origin.url")
    out["slug"] = slug_of(origin)
    if not out["slug"] and origin and _depth < 2 and re.match(r"^([A-Za-z]:[\\/]|[\\/])", origin):
        out["slug"] = identity(_norm_path(origin), cache, _depth + 1).get("slug")
    return out


def canonical_for(slug: str | None, ident: dict[str, Any], seen_path: str) -> tuple[str | None, bool]:
    """-> (canonical path, found). With a slug: C:\\projects\\<repo name> (or its `code` subfolder) if that is a git repo; else the copy's common root."""
    if slug:
        name = slug.split("/", 1)[1]
        for cand in (PROJECTS_ROOT / name, PROJECTS_ROOT / name / "code", PROJECTS_ROOT / name / "repo"):
            if (cand / ".git").exists():
                return str(cand), True
        for cand in (PROJECTS_ROOT / name.lower(),):
            if (cand / ".git").exists():
                return str(cand), True
    cr = ident.get("common_root")
    if cr and not DATED.search(os.path.basename(cr)) and Path(cr).is_dir():
        return cr, True
    fb = string_fallback(seen_path)
    return fb, bool(fb and (Path(fb) / ".git").exists())


# ---------------------------------------------------------------- collect from jobs

def prefix_of(ticket: Any) -> str | None:
    m = re.match(r"^([A-Za-z][A-Za-z0-9]*)-", str(ticket or ""))
    return m.group(1).upper() if m else None


def read_specs(root: Path, days: int, now: float) -> list[dict[str, Any]]:
    out = []
    jobs = Path(root) / "jobs"
    try:
        entries = list(jobs.iterdir())
    except OSError:
        return out
    cutoff = now - days * 86400
    for d in entries:
        sp = d / "spec.json"
        try:
            if sp.stat().st_mtime < cutoff - 86400:
                continue
        except OSError:
            continue
        spec = _jread(sp, None)
        if not isinstance(spec, dict):
            continue
        t = _ts(spec.get("created_at")) or sp.stat().st_mtime
        if t >= cutoff:
            out.append({"t": t, "ticket": spec.get("ticket"), "repo": spec.get("repo"), "client": spec.get("client"),
                        "caller": spec.get("caller") if isinstance(spec.get("caller"), dict) else {}, "job": d.name})
    return out


def backlog_files(repo: str | None) -> list[dict[str, Any]]:
    if not repo:
        return []
    found = []
    for sub in BACKLOG_DIRS:
        d = Path(repo) / sub if sub else Path(repo)
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            if BACKLOG_NAME.search(n) and (d / n).is_file():
                try:
                    text = (d / n).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                found.append({"path": (Path(sub) / n).as_posix(), "open_items": len(re.findall(r"^\s*[-*]\s*\[ \]", text, re.M))})
    return found


def fetch_issues(slug: str, *, run: Callable[..., Any] | None = None) -> dict[str, Any]:
    """`gh issue list`, read-only; any failure -> {"error": ...}, never raises."""
    runner = run or subprocess.run
    try:
        r = runner(["gh", "issue", "list", "-R", slug, "--state", "open", "--limit", str(GH_LIMIT), "--json", "number,title,labels,updatedAt,url"],
                   capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=GH_TIMEOUT,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as exc:
        return {"error": f"{type(exc).__name__}: {str(exc)[:100]}"}
    if r.returncode != 0:
        return {"error": (r.stderr or r.stdout or "gh failed").strip()[:160]}
    try:
        rows = json.loads(r.stdout or "[]")
    except ValueError:
        return {"error": "gh returned non-JSON"}
    return {"items": [{"number": x.get("number"), "title": str(x.get("title") or "")[:140], "url": x.get("url"), "updated": x.get("updatedAt"),
                       "labels": [str(l.get("name")) for l in x.get("labels") or [] if isinstance(l, dict)]} for x in rows if isinstance(x, dict)]}


def issues_cached(root: Path, slugs: list[str], now: float, *, fetch: Callable[[str], dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    """Issues per slug with a 1-hour cache and an overall time budget; slugs beyond the budget say so instead of blocking."""
    fetch = fetch or fetch_issues
    cache_path = Path(root) / "state" / "project_map" / "issues-cache.json"
    cache = _jread(cache_path, {})
    cache = cache if isinstance(cache, dict) else {}
    out: dict[str, dict[str, Any]] = {}
    todo = []
    for s in slugs:
        c = cache.get(s)
        if isinstance(c, dict) and now - float(c.get("at") or 0) < ISSUE_CACHE_SECONDS and "error" not in c.get("data", {}):
            out[s] = c["data"]
        else:
            todo.append(s)
    deadline = time.time() + GH_BUDGET_SECONDS
    if todo:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = {s: pool.submit(lambda s=s: fetch(s) if time.time() < deadline else {"error": "skipped: time budget"}) for s in todo}
            for s, f in futs.items():
                try:
                    out[s] = f.result(timeout=GH_BUDGET_SECONDS + GH_TIMEOUT)
                except Exception as exc:  # noqa: BLE001
                    out[s] = {"error": f"{type(exc).__name__}"}
                if "error" not in out[s]:
                    cache[s] = {"at": now, "data": out[s]}
        try:
            _jwrite(cache_path, cache)
        except OSError:
            pass
    return out


def build(root: Path, *, days: int = 7, now: float | None = None, with_issues: bool = True,
          fetch: Callable[[str], dict[str, Any]] | None = None) -> dict[str, Any]:
    root = Path(root)
    now = time.time() if now is None else now
    cfg = offers_config(root)
    specs = read_specs(root, days, now)
    idc: dict[str, dict[str, Any]] = {}
    projects: dict[str, dict[str, Any]] = {}
    for s in specs:
        pre = prefix_of(s["ticket"])
        if not pre or str(s["client"] or "").upper() == "SLEEPWALK":     # the hub's own runs must not make a project look active
            continue
        p = projects.setdefault(pre, {"prefix": pre, "jobs": 0, "last_job_at": 0.0, "clients": {}, "repos": {}, "channels": {}})
        p["jobs"] += 1
        p["last_job_at"] = max(p["last_job_at"], s["t"])
        if s["client"]:
            p["clients"][str(s["client"])] = p["clients"].get(str(s["client"]), 0) + 1
        ch = (s["caller"] or {}).get("channel")
        if ch:
            p["channels"][ch] = p["channels"].get(ch, 0) + 1
        repo = s["repo"]
        if not repo:
            continue
        ident = identity(str(repo), idc)
        canon, found = canonical_for(ident.get("slug"), ident, str(repo))
        if not canon:
            continue                                       # a job workspace: not a project location
        r = p["repos"].setdefault(canon, {"canonical": canon, "slug": ident.get("slug"), "exists": found, "jobs": 0, "copies": set()})
        r["jobs"] += 1
        if str(repo) != canon:
            r["copies"].add(os.path.basename(str(repo).rstrip("\\/")) or str(repo))
    for pre, hint in (cfg.get("projects") or {}).items():                       # owner's repo hints
        if isinstance(hint, dict) and hint.get("repo") and pre.upper() in projects:
            h = _norm_path(str(hint["repo"]))
            ident = identity(h, idc)
            projects[pre.upper()]["repos"].setdefault(h, {"canonical": h, "slug": ident.get("slug"), "exists": Path(h).is_dir(), "jobs": 0, "copies": set()})
    slugs = sorted({r["slug"] for p in projects.values() for r in p["repos"].values() if r["slug"]})
    # issues only for projects that are not `never`
    wanted = sorted({r["slug"] for p in projects.values() for r in p["repos"].values() if r["slug"]
                     and offers_for(p["prefix"], [x["canonical"] for x in p["repos"].values()], cfg) != "never"})
    issues = issues_cached(root, wanted, now, fetch=fetch) if with_issues else {}
    rows = []
    for p in sorted(projects.values(), key=lambda x: -x["last_job_at"]):
        repos = sorted(p["repos"].values(), key=lambda r: -r["jobs"])
        paths = [r["canonical"] for r in repos]
        offers = offers_for(p["prefix"], paths, cfg)
        entry = {"prefix": p["prefix"], "jobs_7d": p["jobs"], "last_job_at": utc(p["last_job_at"]), "clients": dict(sorted(p["clients"].items(), key=lambda kv: -kv[1])),
                 "channels": p["channels"], "offers": offers,
                 "repos": [{"canonical": r["canonical"], "slug": r["slug"], "exists": r["exists"], "jobs": r["jobs"], "copies": sorted(r["copies"])[:6]} for r in repos],
                 "backlogs": [], "issues": {}}
        if offers != "never":
            for r in repos:
                for b in backlog_files(r["canonical"] if r["exists"] else None):
                    entry["backlogs"].append({"repo": r["canonical"], **b})
                if r["slug"] and r["slug"] in issues:
                    entry["issues"][r["slug"]] = issues[r["slug"]]
        rows.append(entry)
    return {"schema": SCHEMA, "generated_at": utc(now), "window_days": days, "jobs_scanned": len(specs), "projects": rows, "gh_slugs": slugs}


def save(root: Path, data: dict[str, Any]) -> Path:
    path = Path(root) / MAP_FILE
    _jwrite(path, data)
    return path


def load(root: Path, max_age_seconds: float = 3600, now: float | None = None) -> dict[str, Any] | None:
    """The saved map if fresh enough, else None (callers rebuild)."""
    d = _jread(Path(root) / MAP_FILE, None)
    if not isinstance(d, dict) or d.get("schema") != SCHEMA:
        return None
    t = _ts(d.get("generated_at"))
    if t is None or (time.time() if now is None else now) - t > max_age_seconds:
        return None
    return d


def table(data: dict[str, Any]) -> str:
    lines = [f"project map {data['generated_at']}: {len(data['projects'])} projects, {data['jobs_scanned']} jobs in {data['window_days']} d",
             f"{'PREFIX':<12}{'JOBS':>5}  {'LAST':<20}{'OFFERS':<7}{'BKLG f/open':>13}{'ISS':>5}  REPO / CLIENTS"]
    for p in data["projects"]:
        bk = sum(b["open_items"] for b in p["backlogs"])
        iss = sum(len(v.get("items", [])) for v in p["issues"].values())
        repo = "; ".join(r["canonical"] + ("" if r["exists"] else " (?)") for r in p["repos"][:2]) or "-"
        clients = ",".join(list(p["clients"])[:3])
        lines.append(f"{p['prefix']:<12}{p['jobs_7d']:>5}  {p['last_job_at'][:19].replace('T', ' '):<20}{p['offers']:<7}{str(len(p["backlogs"])) + "/" + str(bk):>13}{iss:>5}  {repo}  [{clients}]")
    return "\n".join(lines)


# ---------------------------------------------------------------- items for sleepwalk

SAFE_RULES = (("tests", re.compile(r"\b(tests?|unit[- ]?tests?|coverage|pytest)\b|тест|покрыт", re.I)),
              ("docs", re.compile(r"\b(docs?|documentation|readme|typo|changelog)\b|документ|описани|опечатк", re.I)),
              ("small", re.compile(r"\b(small|tiny|trivial|good first issue|minor|cleanup|lint)\b|мелк|небольш", re.I)))
LABEL_CLASS = {"tests": "tests", "test": "tests", "documentation": "docs", "docs": "docs", "good first issue": "small", "small": "small", "chore": "small"}
ACTION_START = re.compile(r"^(add|write|update|fix|improve|extend|cover|document|clarify|correct|expand|refresh|rename|добав|напиш|обнов|исправ|покро|допиш)", re.I)
BLOCK_WORDS =re.compile(r"\b(secret|token|password|credential|migrat|production|prod\b|deploy|vpn|delete|drop)\b|секрет|пароль|удал|прод", re.I)


def safe_class(title: str, labels: list[str] | None = None) -> str | None:
    """tests | docs | small, or None: an item without an explicit safe class is NOT taken."""
    if BLOCK_WORDS.search(title or ""):
        return None
    for l in labels or []:
        c = LABEL_CLASS.get(str(l).lower())
        if c:
            return c
    title = (title or "").strip()
    if len(title) > 90 or not ACTION_START.match(title):   # a product name containing "docs" is not a docs task: the title opens with a small-change verb
        return None
    for cls, rx in SAFE_RULES:
        if rx.search(title):
            return cls
    return None


def open_items(project: dict[str, Any]) -> list[dict[str, Any]]:
    """Open BACKLOG lines and open issues of one project entry, each with a stable id, its source and its safe class (None = not takeable)."""
    items: list[dict[str, Any]] = []
    for b in project.get("backlogs") or []:
        try:
            text = (Path(b["repo"]) / b["path"]).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            m = re.match(r"^\s*[-*]\s*\[ \]\s*(.+)$", line)
            if not m:
                continue
            body = m.group(1).strip()
            km = re.match(r"^([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*-\d{1,4})\b[\s|:.\-]*(.*)$", body)
            title = (km.group(2) if km and km.group(2) else body)[:160]
            iid = km.group(1) if km else "BL-" + hashlib.sha1(body.encode("utf-8")).hexdigest()[:8]
            items.append({"id": iid, "title": title, "source": f"backlog:{b['repo']}:{b['path']}", "repo": b["repo"], "safe_class": safe_class(title)})
    for slug, data in (project.get("issues") or {}).items():
        repo = next((r["canonical"] for r in project.get("repos") or [] if r.get("slug") == slug), None)
        for it in data.get("items") or []:
            title = it.get("title") or ""
            items.append({"id": f"{slug}#{it.get('number')}", "title": title[:160], "source": f"issue:{it.get('url')}", "repo": repo,
                          "safe_class": safe_class(title, it.get("labels"))})
    return items
