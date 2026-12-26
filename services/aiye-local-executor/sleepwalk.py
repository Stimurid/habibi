"""B5 "сомнамбулия" (owner approved rule v1, 2026-11-21; Proteus claim.908dc1888e5e).

The hub itself starts a run of unfinished project work when a provider's limit would otherwise expire unused.
One more cycle of the supervisor's evolution worker (see `executor.evolution_worker`), not a separate daemon.

Rule (owner's wording, do not change without the owner):
 (1) in a window of the provider (and, if it has several, in its LONGEST window too, 2026-12-25): usable - max(used_fraction, forecast_fraction) >= 0.25 and resets_at within 24 h (5-hour windows: 6 h);
 (2) no owner job queued/running for that provider; a sleepwalk run has the lowest urgency ("whenever");
 (3) the provider is not behind a closed gate and not stopped by the owner (blocked.json); a paid API never;
 (4) the window reserve is never touched (usable already excludes it; the guard below also keeps the provider's OTHER windows from hitting a wall);
 (5) one run at a time, at most one run per project per 24 h.
Allowed: Codex, codex2, Cursor Auto pool, MiniMax. Claude Team is EXCLUDED unless the owner sets `include_claude` in the config.
Result of a run: a separate branch and a ready PR, NEVER a merge. Stops: the run budget (seconds; tokens are recorded),
red tests after the order's 2 fix cycles (no PR, a note stays), 2 empty runs in a row pause the project.

Additions of this implementation (not in the owner's text, all on the safe side): a window counts only if its data is fresh (<= 60 min old) and its
resets_at is in the future; every other fresh window of the same provider must keep >= 0.10 headroom; a provider with no auth is skipped.
Source 2 (2026-11-27, OFF by default): the project map (`project_map.py`, built from the hub's own jobs) - open BACKLOG lines and open GitHub issues of
active projects whose `offers` is not `never`, only items with an explicit safe class (tests / docs / small), one project at a time, a project at most
once per `project_map.cooldown_hours` (6 h). Enabled only by `project_map.enabled` in the sleepwalk config; while `project_map.dry_run` is true (the default)
the tick only records what it WOULD take (`offers.jsonl`), nothing starts. The old `backlogs/sleepwalk-*.md` queues keep working and come first.
State and the decision journal: <root>/state/sleepwalk/ (journal-YYYY-MM-DD.jsonl: one row per tick, with the numbers).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

SCHEMA = "AIYE_SLEEPWALK_v1"
CLIENT = "SLEEPWALK"

DEFAULT_CONFIG: dict[str, Any] = {
    "min_headroom": 0.25,
    "guard_headroom": 0.10,
    "horizon_hours": 24,
    "short_window_minutes": 300,
    "short_horizon_hours": 6,
    "max_data_age_minutes": 60,
    "tick_seconds": 300,
    "include_claude": False,
    # limits-row key -> hub agent id that does the work (Cursor: only the cheap Auto/Composer pool; Kimi and every paid API are not listed)
    "providers": {"codex": "codex", "codex2": "codex2", "cursor_auto": "cursor", "opencode": "opencode"},
    "run": {"max_seconds": 2400, "token_cap": 600000, "fix_cycles": 2, "stale_hours": 6},
    "project_cooldown_hours": 24,
    # source 2: the project map. enabled=false: the old queues only. dry_run=true: record "would take", start nothing (the owner's word turns it off).
    # step 4: the hub writes first (hub_outreach.py). enabled=false; dry_run=true records "would write" only; chatgpt_web has its own flag (off).
    "outreach": {"enabled": False, "dry_run": True, "telegram": True, "local_session": True, "chatgpt_web": False},
    "project_map": {"enabled": False, "dry_run": True, "cooldown_hours": 6, "active_hours": 72, "map_max_age_minutes": 60,
                    "classes": ["tests", "docs", "small"]},
    "pause_after_empty": 2,
    "projects": [
        {"id": "hub", "repo": "C:\\projects\\aorus-ecosystem-live", "base": "master",
         "queue": "backlogs/sleepwalk-queue.md", "ticket_key": "HUB-SLEEPWALK"},
        # clean main, pipeline.json with pytest on origin/main, own GitHub repo; queue file lives in the hub (absolute path), the repo is not touched
        {"id": "kairoskopion", "repo": "C:/projects/Kairoskopion", "base": "origin/main",
         "queue": "C:/projects/aorus-ecosystem-live/backlogs/sleepwalk-kairoskopion.md", "ticket_key": "KAIROSKOPION-SLEEPWALK"},
    ],
}

TERMINAL_FAIL = {"TESTS_FAILED", "FIX_FAILED", "TESTS_NOT_RUN", "REVIEW_FAILED", "REVIEW_INVALID", "REVIEW_NOT_STRUCTURED", "ESCALATED",
                 "AUTHOR_FAILED", "AUTHOR_FAILED_SNAPSHOT_FAILED", "AUTHOR_FAILED_SPLIT_EXHAUSTED", "DIVERTED_TO_PLAN", "SPLIT_TO_PLAN"}
READY = {"READY_FOR_HUMAN_ACCEPTANCE"}
ITEM_RE = re.compile(r"^\s*-\s*\[( |x|X)\]\s*([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*-\d{2,4})\s*\|\s*(.+?)\s*(?:\|\s*(.*))?$")


def utc(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).isoformat(timespec="seconds")


def _ts(value: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return None


def folder(root: Path) -> Path:
    d = Path(root) / "state" / "sleepwalk"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def _write(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + os.urandom(4).hex() + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def config(root: Path) -> dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    over = _read(folder(root) / "config.json", {})
    if isinstance(over, dict):
        for k, v in over.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg


def switch(root: Path) -> dict[str, Any]:
    """enabled: the owner's panel switch (default ON). live=False is the dry-run mode: decisions are journaled, nothing starts."""
    rec = _read(folder(root) / "switch.json", {})
    return {"enabled": bool(rec.get("enabled", True)), "live": bool(rec.get("live", True)), "updated": rec.get("updated")}


def set_switch(root: Path, enabled: bool | None = None, live: bool | None = None) -> dict[str, Any]:
    cur = switch(root)
    if enabled is not None:
        cur["enabled"] = bool(enabled)
    if live is not None:
        cur["live"] = bool(live)
    cur["updated"] = utc()
    _write(folder(root) / "switch.json", cur)
    return cur


# ---------------------------------------------------------------- the rule: pure functions

def window_check(w: dict[str, Any], now: float, cfg: dict[str, Any]) -> dict[str, Any]:
    """One window of one provider -> the numbers and why it does or does not count as idle capacity."""
    minutes = int(w.get("window_minutes") or 0)
    used = float(w.get("used_fraction") or 0.0)
    fc = w.get("forecast_fraction")
    usable = w.get("usable")
    usable = (1.0 - float(w.get("reserve") or 0.0)) if usable is None else float(usable)
    peak = max(used, float(fc) if fc is not None else 0.0)
    headroom = usable - peak
    resets = _ts(w.get("resets_at"))
    horizon_h = cfg["short_horizon_hours"] if 0 < minutes <= cfg["short_window_minutes"] else cfg["horizon_hours"]
    hours_left = None if resets is None else (resets - now) / 3600.0
    age = w.get("observed_age_minutes")
    out = {"window": w.get("window_label") or minutes, "used": round(used, 4), "forecast": fc, "usable": round(usable, 4),
           "headroom": round(headroom, 4), "hours_to_reset": None if hours_left is None else round(hours_left, 2),
           "horizon_h": horizon_h, "age_min": age, "unlimited": bool(w.get("unlimited")), "minutes": minutes}
    if w.get("unlimited"):
        return {**out, "fresh": False, "qualifies": False, "why": "unlimited plan: not a capacity that expires"}
    if hours_left is None or hours_left <= 0:
        return {**out, "fresh": False, "qualifies": False, "why": "resets_at missing or in the past: stale window"}
    if age is not None and float(age) > cfg["max_data_age_minutes"]:
        return {**out, "fresh": False, "qualifies": False, "why": f"data {age} min old (> {cfg['max_data_age_minutes']})"}
    out["fresh"] = True
    if headroom < cfg["min_headroom"]:
        return {**out, "qualifies": False, "why": f"headroom {headroom:.2f} < {cfg['min_headroom']}"}
    if hours_left > horizon_h:
        return {**out, "qualifies": False, "why": f"reset in {hours_left:.1f} h > {horizon_h} h"}
    return {**out, "qualifies": True, "why": f"headroom {headroom:.2f}, reset in {hours_left:.1f} h"}


def provider_check(row: dict[str, Any], agent: str, now: float, cfg: dict[str, Any], *, blocked: set[str], gated_closed: set[str],
                   queued_agents: list[str], running_agents: list[str]) -> dict[str, Any]:
    """Conditions (1)-(4) for one limits row. Returns {ok, reason, windows}."""
    key = row.get("provider")
    wins = [window_check(w, now, cfg) for w in (row.get("windows") or [])]
    res: dict[str, Any] = {"provider": key, "agent": agent, "windows": wins, "ok": False}
    if key == "claude" or agent == "claude":
        if not cfg.get("include_claude"):
            return {**res, "reason": "Claude Team is excluded (shares the owner's quota)"}
    if agent in blocked or key in blocked:
        return {**res, "reason": "stopped by the owner (blocked.json)"}
    if agent in gated_closed or key in gated_closed:
        return {**res, "reason": "behind a closed gate"}
    if any(h.get("code") == "no_auth" for h in (row.get("health") or [])):
        return {**res, "reason": "no auth"}
    owner_busy = [a for a in queued_agents + running_agents if a in (agent, "auto")]
    if owner_busy:
        return {**res, "reason": f"owner work queued/running on {agent} ({len(owner_busy)})"}
    if not wins:
        return {**res, "reason": "no limit windows"}
    good = [w for w in wins if w["qualifies"]]
    if not good:
        return {**res, "reason": "no window qualifies: " + "; ".join(f"{w['window']}: {w['why']}" for w in wins)}
    # 2026-12-25 (owner): a short window refills every few hours, only the LONGEST window really expires. Without the longest window
    # qualifying too, a "5 h" headroom was burning the provider's weekly quota (MiniMax 2% -> 18% in a day).
    longest = max(wins, key=lambda w: w.get("minutes") or 0)
    if len(wins) > 1 and (longest.get("minutes") or 0) > 0 and not longest["qualifies"]:
        return {**res, "reason": f"longest window {longest['window']} does not qualify: {longest['why']}"}
    walls = [w for w in wins if w.get("fresh") and not w["qualifies"] and w["headroom"] < cfg["guard_headroom"]]
    if walls:
        return {**res, "reason": "another window near a wall: " + "; ".join(f"{w['window']}: headroom {w['headroom']}" for w in walls)}
    best = max(good, key=lambda w: w["headroom"])
    return {**res, "ok": True, "reason": f"{best['window']}: {best['why']}", "headroom": best["headroom"]}


def project_check(project: dict[str, Any], pstate: dict[str, Any], now: float, cfg: dict[str, Any], item: dict[str, Any] | None) -> dict[str, Any]:
    if pstate.get("paused"):
        return {"id": project["id"], "ok": False, "reason": f"paused after {pstate.get('empty_streak')} empty runs in a row (owner resumes)"}
    last = pstate.get("last_run_ts")
    cooldown = float(project.get("cooldown_hours") or cfg["project_cooldown_hours"])
    if last and now - float(last) < cooldown * 3600:
        return {"id": project["id"], "ok": False, "reason": f"already ran {(now - float(last)) / 3600:.1f} h ago (once per {cooldown:g} h)"}
    if not item:
        return {"id": project["id"], "ok": False, "reason": "no open item in the project's sleepwalk queue"}
    return {"id": project["id"], "ok": True, "reason": "item " + item["id"], "item": item["id"]}


def decide(snapshot: dict[str, Any], state: dict[str, Any], cfg: dict[str, Any], now: float, items: dict[str, dict[str, Any] | None],
           map_cands: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The whole rule as ONE pure function. snapshot: limits, queued, running, blocked_agents, gated_closed. items: next open item per project id."""
    out: dict[str, Any] = {"at": utc(now), "start": None, "providers": [], "projects": []}
    active = state.get("active")
    if active:
        out["reason"] = f"a run is active ({active.get('order_id')}): one at a time"
        return out
    blocked = set(snapshot.get("blocked_agents") or [])
    gated = set(snapshot.get("gated_closed") or [])
    queued = [str(j.get("agent")) for j in snapshot.get("queued") or [] if j.get("client") != CLIENT]
    running = [str(j.get("agent")) for j in snapshot.get("running") or [] if j.get("client") != CLIENT]
    rows = {r.get("provider"): r for r in snapshot.get("limits") or []}
    allowed = dict(cfg["providers"])
    if cfg.get("include_claude"):
        allowed["claude"] = "claude"
    for key, agent in allowed.items():
        row = rows.get(key)
        if row is None:
            out["providers"].append({"provider": key, "agent": agent, "ok": False, "reason": "no limits row", "windows": []})
            continue
        out["providers"].append(provider_check(row, agent, now, cfg, blocked=blocked, gated_closed=gated, queued_agents=queued, running_agents=running))
    for p in cfg["projects"]:
        out["projects"].append(project_check(p, (state.get("projects") or {}).get(p["id"], {}), now, cfg, items.get(p["id"])))
    out["projects"].extend(map_cands or [])                # source 2 (project map): after the old queues, never before them
    good_p = sorted((x for x in out["providers"] if x["ok"]), key=lambda x: -x["headroom"])
    good_j = [x for x in out["projects"] if x["ok"]]
    if good_p and good_j:
        out["start"] = {"provider": good_p[0]["provider"], "agent": good_p[0]["agent"], "project": good_j[0]["id"], "item": good_j[0]["item"],
                        "headroom": good_p[0]["headroom"], "why": good_p[0]["reason"]}
        for k in ("source", "project_def", "item_def"):
            if good_j[0].get(k):
                out["start"][k] = good_j[0][k]
        out["reason"] = "START"
    elif not good_p:
        out["reason"] = "no provider has idle capacity"
    else:
        out["reason"] = "no project can run"
    return out


# ---------------------------------------------------------------- project queue

def read_items(project: dict[str, Any]) -> list[dict[str, Any]]:
    """`- [ ] KEY-001 | title | details` lines of the project's queue file; checked items are done."""
    path = Path(project["repo"]) / project["queue"]
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    items = []
    for line in text.splitlines():
        m = ITEM_RE.match(line)
        if m:
            items.append({"id": m.group(2), "title": m.group(3).strip(), "details": (m.group(4) or "").strip(), "done": m.group(1) != " "})
    return items


def next_item(project: dict[str, Any], pstate: dict[str, Any]) -> dict[str, Any] | None:
    tried = set(pstate.get("attempted") or [])
    for it in read_items(project):
        if not it["done"] and it["id"] not in tried:
            return it
    return None


# ---------------------------------------------------------------- source 2: the project map

def default_base(repo: str) -> str | None:
    """origin/<default branch> of a repo, or None when it cannot be told (such a project is not taken)."""
    try:
        head = _git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        if head:
            return head
    except Exception:  # noqa: BLE001
        pass
    for cand in ("origin/main", "origin/master"):
        try:
            _git(repo, "rev-parse", "--verify", "--quiet", cand)
            return cand
        except Exception:  # noqa: BLE001
            continue
    return None


def map_candidate(root: Path, cfg: dict[str, Any], state: dict[str, Any], now: float, *, map_data: dict[str, Any] | None = None,
                  base_fn: Callable[[str], str | None] | None = None, offers_cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """At most ONE candidate entry for decide(): the most recently active project (offers != never) with a takeable item of a safe class.
    Returns [] when the source is off, else [candidate] or [one 'nothing to take' entry with the reasons]."""
    mc = cfg.get("project_map") or {}
    if not mc.get("enabled"):
        return []
    import project_map
    data = map_data or project_map.load(root, float(mc["map_max_age_minutes"]) * 60, now)
    if data is None:
        data = project_map.build(root, now=now)
        project_map.save(root, data)
    ocfg = offers_cfg if offers_cfg is not None else project_map.offers_config(root)
    base_fn = base_fn or default_base
    why: dict[str, int] = {}
    tried_all = {i for k, v in (state.get("projects") or {}).items() if k.startswith("map:") for i in v.get("attempted") or []}
    for p in data.get("projects") or []:
        pre = p["prefix"]
        paths = [r["canonical"] for r in p.get("repos") or []]
        if project_map.offers_for(pre, paths, ocfg) == "never":
            why["never"] = why.get("never", 0) + 1
            continue
        age_h = (now - (project_map._ts(p.get("last_job_at")) or 0)) / 3600
        if age_h > float(mc["active_hours"]):
            why["inactive"] = why.get("inactive", 0) + 1
            continue
        cands = [i for i in project_map.open_items(p) if i["safe_class"] in mc["classes"] and i.get("repo") and i["id"] not in tried_all]
        if not cands:
            why["no safe item"] = why.get("no safe item", 0) + 1
            continue
        item = cands[0]
        slug = next((r.get("slug") for r in p["repos"] if r["canonical"] == item["repo"]), None)
        base = base_fn(item["repo"]) if slug else None
        if not slug or not base:
            why["repo not publishable"] = why.get("repo not publishable", 0) + 1
            continue
        pdef = {"id": "map:" + pre.lower(), "prefix": pre, "repo": item["repo"], "base": base, "ticket_key": f"SLEEPWALK-{pre}", "slug": slug,
                "cooldown_hours": float(mc["cooldown_hours"]), "source": "project_map"}
        chk = project_check(pdef, (state.get("projects") or {}).get(pdef["id"], {}), now, cfg, item)
        if not chk["ok"]:
            why[chk["reason"][:40]] = why.get(chk["reason"][:40], 0) + 1
            continue
        return [{**chk, "source": "project_map", "project_def": pdef,
                 "item_def": {"id": item["id"], "title": item["title"], "details": f"Source: {item['source']}. Safe class: {item['safe_class']} - stay inside this class.",
                              "safe_class": item["safe_class"], "source": item["source"]}}]
    return [{"id": "project_map", "ok": False, "reason": "nothing to take from the project map: " + (", ".join(f"{k} x{v}" for k, v in why.items()) or "no projects")}]


def _offer_row(d: dict[str, Any], now: float, mode: str) -> dict[str, Any]:
    st = d["start"]
    return {"at": utc(now), "mode": mode, "project": st["project_def"]["prefix"], "item": st["item"], "title": st["item_def"]["title"],
            "safe_class": st["item_def"]["safe_class"], "source": st["item_def"]["source"], "repo": st["project_def"]["repo"],
            "provider": st["provider"], "agent": st["agent"]}


def offers_journal(root: Path, row: dict[str, Any]) -> None:
    with (folder(root) / "offers.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"schema": SCHEMA, **row}, ensure_ascii=False, sort_keys=True) + chr(10))


def preview(root: Path, *, snapshot_fn: Callable[[], dict[str, Any]] | None = None, now: float | None = None) -> dict[str, Any]:
    """Read-only 'what would you take now', the project map source forced ON and in dry-run; writes nothing (the map file is rebuilt only when stale)."""
    root = Path(root)
    now = time.time() if now is None else now
    cfg = config(root)
    cfg["project_map"] = {**cfg["project_map"], "enabled": True, "dry_run": True}
    state = load_state(root)
    if snapshot_fn is None:
        import dashboard

        def snapshot_fn() -> dict[str, Any]:
            d, _ = dashboard.data_cached(root)
            return {"limits": d.get("limits"), "queued": d.get("queued"), "running": d.get("running"),
                    "blocked_agents": (d.get("blocked") or {}).get("agents"), "gated_closed": d.get("gated_closed")}
    items = {p["id"]: next_item(p, (state.get("projects") or {}).get(p["id"], {})) for p in cfg["projects"]}
    d = decide(snapshot_fn(), state, cfg, now, items, map_candidate(root, cfg, state, now))
    d["mode"] = "preview (nothing starts)"
    return d


# ---------------------------------------------------------------- state, journal

def load_state(root: Path) -> dict[str, Any]:
    st = _read(folder(root) / "state.json", {})
    return st if isinstance(st, dict) else {}


def save_state(root: Path, st: dict[str, Any]) -> None:
    _write(folder(root) / "state.json", st)


def journal(root: Path, row: dict[str, Any]) -> None:
    path = folder(root) / f"journal-{datetime.now(timezone.utc):%Y-%m-%d}.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"schema": SCHEMA, **row}, ensure_ascii=False, sort_keys=True) + "\n")


# ---------------------------------------------------------------- bug reports to the hub inbox (bugreports.py): only for pathology, never for normal refusals

STUCK_TICKS = 12                   # ~1 h at tick_seconds=300: this many ticks in a row with the same project-side refusal
BUG_DEDUPE_HOURS = 24
_COOLDOWN_PREFIX = "already ran"   # a project in its 24 h cool-down is the rule working, not a fault


def _norm_reason(text: Any) -> str:
    return re.sub(r"\d+(?:\.\d+)?", "N", str(text or "")).strip()


def stuck_key(d: dict[str, Any]) -> str | None:
    """Why this tick took nothing for a reason that is NOT the rule working. None = normal (a start, a cool-down, no provider window, a run in progress).
    The project side is judged on its own: an empty queue is a fault even while the provider windows are closed, and it is the same fault tick after tick."""
    if d.get("reason") == "START_FAILED":
        return "START_FAILED: " + _norm_reason(d.get("start_error"))[:80]
    projects = d.get("projects") or []
    if not projects or any(p.get("ok") for p in projects):
        return None
    groups: dict[str, list[str]] = {}
    for p in projects:
        r = str(p.get("reason") or "")
        if r.startswith(_COOLDOWN_PREFIX):
            continue
        groups.setdefault(_norm_reason(r), []).append(str(p.get("id")))
    if not groups:
        return None
    return "; ".join(f"{r} [{','.join(ids)}]" for r, ids in sorted(groups.items()))


def _caller(tick_id: str) -> dict[str, Any]:
    return {"project": "hub", "chat_label": "sleepwalk", "chat": f"sleepwalk-{tick_id}", "client": CLIENT}


def _already_filed(root: Path, kind: str, title: str, now: float, hours: float = BUG_DEDUPE_HOURS) -> bool:
    try:
        import bugreports
        for line in bugreports.index_path(root).read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            ts = _ts(r.get("received_at"))
            if r.get("kind") == kind and r.get("title") == title and ts is not None and now - ts < hours * 3600:
                return True
    except Exception:  # noqa: BLE001 - no index yet
        pass
    return False


def file_bug(root: Path, kind: str, title: str, body: str, *, severity: str, requested_action: str, now: float, job_id: str = "",
             ticket: str = "", dedupe: bool = False) -> str | None:
    """Put one report into the hub's inbox by a direct call (same process). Never raises: a missing inbox must not stop sleepwalk. Returns the bug id."""
    title = title[:120]
    try:
        import bugreports
        if dedupe and _already_filed(root, kind, title, now):
            return None
        kw = dict(kind=kind, title=title, body=body, severity=severity, requested_action=requested_action, ticket=ticket,
                  caller=_caller(datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%dT%H%MZ")), snapshot_fn=lambda: {})
        try:
            bug = bugreports.report_bug(root, job_id=job_id, **kw)
        except bugreports.BugError:
            if not job_id:
                raise
            bug = bugreports.report_bug(root, **kw)        # a job id the inbox does not accept must not lose the report
        return bug["id"]
    except Exception:  # noqa: BLE001
        return None


def _journal_tail(root: Path, n: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for p in sorted(folder(root).glob("journal-*.jsonl"))[-2:]:
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if "projects" in r or r.get("reason") == "START_FAILED":
                    rows.append(r)
        except OSError:
            continue
    return rows[-n:]


def watch_stuck(root: Path, state: dict[str, Any], d: dict[str, Any], cfg: dict[str, Any], now: float) -> str | None:
    """Count consecutive ticks with the same stuck_key; at STUCK_TICKS file ONE report for the series. A different reason or a normal tick restarts the count."""
    if not d.get("projects") and d.get("reason") != "START_FAILED":
        return None                                        # a run is active / nothing was judged: neither counts nor resets
    n = int(cfg.get("stuck_ticks") or STUCK_TICKS)
    key = stuck_key(d)
    w = state.setdefault("bugwatch", {})
    if key is None:
        state["bugwatch"] = {}
        return None
    if w.get("key") != key:
        w = state["bugwatch"] = {"key": key, "count": 0, "reported": False}
    w["count"] = int(w.get("count", 0)) + 1
    if w["count"] < n or w.get("reported"):
        return None
    w["reported"] = True
    counts: dict[str, int] = {}
    for r in _journal_tail(root, n):
        k = stuck_key(r) or str(r.get("reason"))
        counts[k] = counts.get(k, 0) + 1
    body = (f"Сомнамбула {w['count']} тиков подряд ничего не берёт по одной и той же причине (тик каждые {cfg.get('tick_seconds')} с).\n\n"
            f"Причина: {key}\n\nПоследние {sum(counts.values())} тиков журнала по причинам:\n" + "".join(f"- {v} x {k}\n" for k, v in sorted(counts.items(), key=lambda x: -x[1])) +
            f"\nЖурнал: state/sleepwalk/journal-*.jsonl. Пока причина держится, новый багрепорт не подаётся (повтор не раньше чем через {BUG_DEDUPE_HOURS} ч).")
    return file_bug(root, "policy_violation", f"Сомнамбула {n} тиков не работает: {key}", body, severity="normal",
                    requested_action="посмотреть, почему всегда одна и та же причина", now=now, dedupe=True)


def morning_queue(root: Path) -> list[dict[str, Any]]:
    q = _read(folder(root) / "prs.json", [])
    return q if isinstance(q, list) else []


def view(root: Path) -> dict[str, Any]:
    """Read-only, never raises: for the dashboard."""
    try:
        sw = switch(root)
        st = load_state(root)
        prs = morning_queue(root)
        runs = st.get("runs_total", 0)
        last = None
        for p in sorted(folder(root).glob("journal-*.jsonl"))[-1:]:
            lines = p.read_text(encoding="utf-8").splitlines()
            if lines:
                last = json.loads(lines[-1])
        return {"enabled": sw["enabled"], "live": sw["live"], "runs_total": runs, "active": (st.get("active") or {}).get("order_id"),
                "review": [p for p in prs if p.get("state") == "OPEN"][-8:], "review_open": sum(1 for p in prs if p.get("state") == "OPEN"),
                "paused": [k for k, v in (st.get("projects") or {}).items() if v.get("paused")],
                "last": None if not last else {"at": last.get("at"), "reason": last.get("reason"), "start": last.get("start")}}
    except Exception as exc:  # noqa: BLE001 - the panel must not break
        return {"enabled": True, "live": False, "runs_total": 0, "review": [], "review_open": 0, "paused": [], "error": str(exc)[:120]}


# ---------------------------------------------------------------- start a run

def build_order(project: dict[str, Any], item: dict[str, Any], agent: str, cfg: dict[str, Any]) -> dict[str, Any]:
    ticket = f"{project['ticket_key']}-001"
    goal = f"[sleepwalk] {item['title']} ({item['id']}): bounded, test-verified change on its own branch; the owner reviews the PR."
    prompt = (
        f"Sleepwalk run for project `{project['id']}`, item {item['id']}: {item['title']}.\n{item['details']}\n\n"
        "Rules: work ONLY on this item; keep the change small and self-contained; add or update unit tests; run the project's tests; do not touch "
        "VPN/network settings, credentials, accounts or production; never merge or push (the hub publishes the branch and opens the PR). "
        "If the item is already done or impossible, change nothing and say why in one line.")
    review_prompt = ("Independent review of the sleepwalk change. Check scope (only the stated item), tests, no secrets, no network/VPN/account changes. "
                     "End with a line `REVIEW_VERDICT: PASS` or `REVIEW_VERDICT: FAIL`.")
    return {
        "goal": goal, "repo": project["repo"], "ref": project.get("base") or "HEAD", "ticket": ticket, "client": CLIENT, "urgency": "whenever",
        "tests": True, "fix_cycles": int(cfg["run"]["fix_cycles"]), "publish": {"mode": "none"},
        "author": {"prompt": prompt, "agent": agent, "role": "implement", "kind": "code", "model_tier": "cheap", "max_seconds": int(cfg["run"]["max_seconds"])},
        "review": {"prompt": review_prompt, "agent": "auto"},
    }


def start_run(root: Path, d: dict[str, Any], cfg: dict[str, Any], state: dict[str, Any], now: float, submit_fn: Callable[[Path, dict[str, Any]], str]) -> dict[str, Any]:
    import pipeline
    import executor
    project = d["start"].get("project_def") or next(p for p in cfg["projects"] if p["id"] == d["start"]["project"])
    item = d["start"].get("item_def") or next(i for i in read_items(project) if i["id"] == d["start"]["item"])
    order = build_order(project, item, d["start"]["agent"], cfg)
    record = pipeline.create_order(root, order, submit=submit_fn, read_spec=lambda r, jid: executor.json_read(r / "jobs" / jid / "spec.json"), estimate=None)
    ps = state.setdefault("projects", {}).setdefault(project["id"], {})
    ps["last_run_ts"] = now
    ps.setdefault("attempted", []).append(item["id"])
    state["active"] = {"order_id": record["order_id"], "project": project["id"], "item": item["id"], "agent": d["start"]["agent"],
                       "provider": d["start"]["provider"], "started_ts": now, "ticket": record.get("ticket")}
    if d["start"].get("project_def"):                      # a project-map run has no entry in the config: keep what advance() needs to publish
        state["active"].update(project_def=project, item_title=item["title"], source="project_map")
    state["runs_total"] = int(state.get("runs_total", 0)) + 1
    return record


# ---------------------------------------------------------------- finish a run: PR or a note

def _git(repo: str, *args: str, timeout: int = 120) -> str:
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout.strip()


def publish(root: Path, project: dict[str, Any], active: dict[str, Any], status: dict[str, Any], *,
            run: Callable[..., str] | None = None) -> dict[str, Any]:
    """Push the final code step's commit to a `sleepwalk/...` branch of the project's origin and open a PR (base = project base). Never merges."""
    git = run or _git
    steps = status.get("steps") or {}
    code_steps = [k for k in steps if k == "author" or re.fullmatch(r"(?:fix|review-fix)-\d+", k)]
    last = sorted(code_steps, key=lambda k: (0 if k == "author" else int(k.split("-")[-1])))[-1]
    jid = steps[last]["job_id"]
    receipt = _read(Path(root) / "jobs" / jid / "receipt.json", {})
    sha = receipt.get("git_head") or ""
    if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        raise RuntimeError("no exact commit sha in the receipt of " + jid)
    repo = project["repo"]
    branch = f"sleepwalk/{active['item'].lower()}-{active['order_id'][3:9]}"
    git(repo, "push", "origin", f"{sha}:refs/heads/{branch}")
    url = git(repo, "remote", "get-url", "origin")
    m = re.search(r"github\.com[:/]+([^/]+/[^/.]+?)(?:\.git)?$", url)
    if not m:
        raise RuntimeError("origin is not a GitHub repository: " + url)
    slug = m.group(1)
    title = f"[sleepwalk] {active['item']}: {active.get('title') or 'automatic run'}"[:120]
    body = (f"Автоматический запуск сомнамбулии хаба (B5). Ветка `{branch}`, коммит `{sha[:12]}`.\n\n"
            f"- заказ `{active['order_id']}`, исполнитель `{active['agent']}`, тикет `{active.get('ticket')}`\n"
            f"- вердикт хаба: `{status.get('verdict')}` (тесты прогнал хаб, независимый ревью вернул PASS)\n"
            f"- отчёт: `{steps.get(last, {}).get('report')}`\n\nНе влито и не будет влито автоматически: решение за владельцем.")
    out = subprocess.run(["gh", "pr", "create", "--repo", slug, "--base", (project.get("base") or "master").replace("origin/", "", 1), "--head", branch, "--title", title, "--body", body],
                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    if out.returncode != 0:
        raise RuntimeError("gh pr create failed: " + (out.stderr or out.stdout).strip()[:300])
    return {"branch": branch, "sha": sha, "pr_url": out.stdout.strip().splitlines()[-1], "repo": slug}


def _note(root: Path, active: dict[str, Any], status: dict[str, Any], why: str) -> str:
    path = folder(root) / "notes" / f"{active['order_id']}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    steps = status.get("steps") or {}
    path.write_text(
        f"# Сомнамбулия: записка по {active['order_id']} ({active['project']} / {active['item']})\n\n"
        f"- исполнитель: {active['agent']}; вердикт хаба: {status.get('verdict')}; раундов починки: {status.get('fix_rounds_used')}\n"
        f"- почему без PR: {why}\n" + "".join(f"- шаг {k}: {v.get('state')} / тесты {v.get('tests')} / {v.get('report')}\n" for k, v in steps.items()),
        encoding="utf-8")
    return str(path)


def advance(root: Path, cfg: dict[str, Any], state: dict[str, Any], now: float, *, live: bool,
            status_fn: Callable[[str], dict[str, Any]] | None = None, publish_fn: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """Move the active run forward. Returns a journal row when something happened."""
    active = state.get("active")
    if not active:
        return None
    if status_fn is None:
        import executor
        import pipeline
        status_fn = lambda oid: pipeline.order_status(root, oid, executor.json_read_safe)  # noqa: E731
    try:
        status = status_fn(active["order_id"])
    except Exception as exc:  # noqa: BLE001
        if now - active["started_ts"] > cfg["run"]["stale_hours"] * 3600:
            state["active"] = None
            file_bug(root, "hang", f"Сомнамбула: запуск {active['order_id']} потерян", f"Заказ {active['order_id']} ({active['project']} / {active['item']}) нечитаем дольше {cfg['run']['stale_hours']} ч: {exc}",
                     severity="normal", requested_action="посмотреть заказ и состояние пайплайна", now=now, dedupe=True)
            return {"event": "RUN_DROPPED", "order": active["order_id"], "reason": f"order unreadable: {exc}"}
        return None
    verdict = status.get("verdict")
    if verdict == "RUNNING":
        if now - active["started_ts"] > cfg["run"]["stale_hours"] * 3600:
            state["active"] = None
            file_bug(root, "hang", f"Сомнамбула: запуск {active['order_id']} потерян", f"Заказ {active['order_id']} ({active['project']} / {active['item']}) без результата дольше {cfg['run']['stale_hours']} ч.",
                     severity="normal", requested_action="посмотреть заказ и состояние пайплайна", now=now, dedupe=True)
            return {"event": "RUN_DROPPED", "order": active["order_id"], "reason": "no result within the run's time budget"}
        return None
    project = next((p for p in cfg["projects"] if p["id"] == active["project"]), None) or active.get("project_def")
    ps = state.setdefault("projects", {}).setdefault(active["project"], {})
    row: dict[str, Any] = {"event": "RUN_FINISHED", "order": active["order_id"], "verdict": verdict, "project": active["project"], "item": active["item"]}
    if verdict in TERMINAL_FAIL:
        steps = status.get("steps") or {}
        jid = next((v.get("job_id") for v in reversed(list(steps.values())) if isinstance(v, dict) and v.get("job_id")), "") or ""
        row["bug_id"] = file_bug(root, "wrong_result", f"Сомнамбула: запуск {active['order_id']} упал: {verdict}",
                                 f"Запуск сомнамбулы {active['order_id']} ({active['project']} / {active['item']}, исполнитель {active['agent']}) завершился вердиктом {verdict}. "
                                 f"Раундов починки: {status.get('fix_rounds_used')}. Контекст упавшего шага подтянет ящик по job_id.",
                                 severity="high", requested_action="посмотреть, почему запуск сомнамбулы провалился", now=now, job_id=str(jid),
                                 ticket=str(active.get("ticket") or ""))
    if verdict in READY and project:
        ps["empty_streak"] = 0
        ps["empty_orders"] = []
        if not live:
            row["note"] = "dry-run: PR not opened"
        else:
            try:
                active = {**active, "title": active.get("item_title") or next((i["title"] for i in (read_items(project) if project.get("queue") else []) if i["id"] == active["item"]), "")}
                pub = (publish_fn or publish)(root, project, active, status)
                row.update(pub)
                q = morning_queue(root)
                q.append({"state": "OPEN", "pr_url": pub["pr_url"], "repo": pub["repo"], "project": active["project"], "item": active["item"],
                          "order": active["order_id"], "agent": active["agent"], "at": utc(now)})
                _write(folder(root) / "prs.json", q)
            except Exception as exc:  # noqa: BLE001
                row["publish_error"] = str(exc)[:300]
                row["note_path"] = _note(root, active, status, "publication failed: " + str(exc)[:200])
    elif verdict in ("TESTS_FAILED", "FIX_FAILED", "TESTS_NOT_RUN", "REVIEW_FAILED", "REVIEW_INVALID", "REVIEW_NOT_STRUCTURED", "ESCALATED"):
        row["note_path"] = _note(root, active, status, f"verdict {verdict}: red tests after the order's fix cycles or a failed review; no PR")
        ps["empty_streak"] = 0
        ps["empty_orders"] = []
    else:                                                  # nothing delivered (author failed / empty / needs attention): an EMPTY run
        ps["empty_streak"] = int(ps.get("empty_streak", 0)) + 1
        ps.setdefault("empty_orders", []).append(active["order_id"])
        row["note_path"] = _note(root, active, status, f"verdict {verdict}: no deliverable (empty run {ps['empty_streak']})")
        if ps["empty_streak"] >= cfg["pause_after_empty"]:
            ps["paused"] = True
            row["paused_project"] = active["project"]
            orders = (ps.get("empty_orders") or [])[-int(ps["empty_streak"]):]
            row["bug_id"] = row.get("bug_id") or file_bug(
                root, "other", f"Проект {active['project']} поставлен на паузу: {ps['empty_streak']} пустых прогона",
                f"Сомнамбула остановила проект {active['project']} после {ps['empty_streak']} пустых прогонов подряд.\nЗаказы: {', '.join(orders)}\nПоследний вердикт: {verdict}.",
                severity="low", requested_action="посмотреть, что не так с бэклогом/настройкой проекта", now=now, dedupe=True)
    state["active"] = None
    return row


# ---------------------------------------------------------------- the tick (called by the supervisor's evolution worker)

def tick(root: Path, *, submit_fn: Callable[[Path, dict[str, Any]], str] | None = None, snapshot_fn: Callable[[], dict[str, Any]] | None = None,
         now: float | None = None, force: bool = False) -> dict[str, Any] | None:
    root = Path(root)
    now = time.time() if now is None else now
    cfg = config(root)
    sw = switch(root)
    state = load_state(root)
    finished = advance(root, cfg, state, now, live=sw["live"])
    if finished:
        journal(root, {"at": utc(now), **finished})
    if not force and now - float(state.get("last_tick_ts") or 0) < cfg["tick_seconds"]:
        if finished:
            save_state(root, state)
        return finished
    state["last_tick_ts"] = now
    if not sw["enabled"]:
        row = {"at": utc(now), "reason": "OFF: switched off on the panel", "start": None, "mode": "off"}
        journal(root, row)
        save_state(root, state)
        return row
    if snapshot_fn is None:
        import dashboard
        def snapshot_fn() -> dict[str, Any]:  # noqa: E306
            d, _ = dashboard.data_cached(root)
            return {"limits": d.get("limits"), "queued": d.get("queued"), "running": d.get("running"),
                    "blocked_agents": (d.get("blocked") or {}).get("agents"), "gated_closed": d.get("gated_closed")}
    snap = snapshot_fn()
    items = {p["id"]: next_item(p, (state.get("projects") or {}).get(p["id"], {})) for p in cfg["projects"]}
    try:
        map_cands = [] if state.get("active") else map_candidate(root, cfg, state, now)
    except Exception as exc:  # noqa: BLE001 - the new source must never break the old rule
        map_cands = [{"id": "project_map", "ok": False, "reason": f"project map failed: {type(exc).__name__}: {str(exc)[:120]}"}]
    d = decide(snap, state, cfg, now, items, map_cands)
    d["mode"] = "live" if sw["live"] else "dry-run"
    from_map = bool(d["start"] and d["start"].get("source") == "project_map")
    map_dry = from_map and bool(cfg["project_map"].get("dry_run", True))
    if from_map:
        key = f"{d['start']['project']}|{d['start']['item']}"
        if not (sw["live"] and not map_dry) and state.get("last_map_preview") != key:      # a would-take is journaled once, not every 5 minutes
            offers_journal(root, _offer_row(d, now, "dry-run"))
            state["last_map_preview"] = key
    if d["start"] and (not sw["live"] or map_dry):
        d["reason"] = "WOULD_START (project_map dry-run)" if map_dry and sw["live"] else "WOULD_START (dry-run)"
    elif d["start"]:
        if submit_fn is None:
            import executor
            submit_fn = lambda r, raw: executor.submit(r, raw, internal=True)  # noqa: E731
        try:
            rec = start_run(root, d, cfg, state, now, submit_fn)
            d["order_id"] = rec["order_id"]
            if from_map:
                offers_journal(root, {**_offer_row(d, now, "live"), "order_id": rec["order_id"]})
        except Exception as exc:  # noqa: BLE001 - a failed start must never break the supervisor
            d["start_error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
            d["reason"] = "START_FAILED"
    d["outreach"] = _outreach(root, cfg, d, now)
    journal(root, d)
    try:
        d["bug_id"] = watch_stuck(root, state, d, cfg, now)
    except Exception:  # noqa: BLE001 - the watch must never break the tick
        pass
    save_state(root, state)
    return d


def _outreach(root: Path, cfg: dict[str, Any], d: dict[str, Any], now: float) -> dict[str, Any] | None:
    """Step 4: write first to the chats the hub worked with, while a non-Claude provider is idle. Off by default; never breaks the tick."""
    if not (cfg.get("outreach") or {}).get("enabled"):
        return None
    try:
        import hub_outreach
        good = sorted((x for x in d.get("providers") or [] if x.get("ok") and x.get("provider") != "claude"), key=lambda x: -x.get("headroom", 0))
        hours = None
        if good:
            hs = [w.get("hours_to_reset") for w in good[0].get("windows") or [] if w.get("qualifies") and w.get("hours_to_reset") is not None]
            hours = min(hs) if hs else None
        return hub_outreach.run(root, cfg, provider=good[0]["provider"] if good else None, provider_hours=hours, now=now)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}


def resume_project(root: Path, project_id: str) -> None:
    st = load_state(root)
    ps = st.setdefault("projects", {}).setdefault(project_id, {})
    ps["paused"] = False
    ps["empty_streak"] = 0
    save_state(root, st)
