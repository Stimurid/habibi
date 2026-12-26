"""Писатель файла живого оверлея Пантеона (pantheon:live-overlay/v1). Только наблюдения, без права управления.

P1 machines/services: хосты и сервисы; P2 carriers: репозитории; P5 work: задачи планировщика AIYE*.
Файл лежит вне репозитория; панель читает его, когда в её конфиге задан live_overlay_path (шаг 2, ждёт владельца).
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = "pantheon:live-overlay/v1"
DEFAULT_PATH = Path(r"C:\Users\<user>\.aiye\ecology-workbench\live-overlay.json")


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


def build_overlay(view: dict, now: float) -> dict | None:
    """view = server.build_view(...). None, если ни один источник ещё не прочитан."""
    srcs = [s for s in view.get("sources", []) if s.get("read_at")]
    if not srcs:
        return None
    observed = min(s["read_at"] for s in srcs)
    machines, services, carriers, work = [], [], [], []

    for h in view["hosts"]:
        t, p = h["tailnet"], h.get("probe") or {}
        if t.get("online") is False:
            status = "OFFLINE_IN_TAILNET"
        elif p.get("ok"):
            status = "ONLINE_PROBED"
        elif t.get("online"):
            status = "ONLINE_IN_TAILNET_PROBE_FAILED"
        else:
            status = "UNKNOWN"
        machines.append({
            "id": "host:" + h["id"], "space": "P1", "label": h["label"], "status": status,
            "evidence": {"tailnet_online": t.get("online"), "tailscale_read_at": iso(t["read_at"]) if t.get("read_at") else None,
                         "probe_source": p.get("source"), "probe_ok": p.get("ok"), "probe_error": p.get("error"),
                         "probe_read_at": iso(p["read_at"]) if p.get("read_at") else None,
                         "listening_ports": len(p.get("ports") or []), "recognized_in_proteus": h["recognized"]["value"]}})

    for s in view["services"]:
        l = s.get("live")
        if not l:
            continue
        status = "NOT_CHECKED" if l.get("value") is None else ("LISTENING_AND_ANSWERS" if l["value"] else "NOT_ANSWERING")
        services.append({
            "id": "svc:%s:%s" % (s["host"], s["port"]), "space": "P1", "label": s["name"], "status": status,
            "evidence": {"host": s["host"], "port": s["port"], "listener_process": l.get("listener"),
                         "source": l.get("source"), "read_at": iso(l["read_at"]) if l.get("read_at") else None,
                         "recognized_in_proteus": s["recognized"]["value"]}})

    pj_src = next((x for x in view["sources"] if x["key"] == "projects"), None)
    for r in view["projects"]:
        bits = []
        if r.get("dirty"):
            bits.append("DIRTY")
        if r.get("ahead"):
            bits.append("AHEAD")
        if r.get("behind"):
            bits.append("BEHIND")
        carriers.append({
            "id": "repo:" + r["name"], "space": "P2", "label": r["name"], "status": "+".join(bits) or "CLEAN",
            "evidence": {"branch": r.get("branch"), "ahead": r.get("ahead"), "behind": r.get("behind"), "dirty_files": r.get("dirty"),
                         "last_commit": r.get("last_commit"), "last_subject": r.get("last_subject"), "github": r.get("gh"),
                         "open_prs": [{"number": p["number"], "title": p["title"]} for p in (r.get("prs") or [])] if r.get("prs") is not None else None,
                         "source": "git status/log + gh pr list (read-only)", "read_at": iso(pj_src["read_at"]) if pj_src else None,
                         "recognized_in_proteus": r["recognized"]["value"]}})

    tasks_src = next((x for x in view["sources"] if x["key"] == "aorus_tasks"), None)
    aorus = next((h for h in view["hosts"] if h["id"] == "aorus"), None)
    for tk in ((aorus or {}).get("probe") or {}).get("tasks") or []:
        work.append({"id": "task:aorus:" + tk["name"], "space": "P5", "label": tk["name"], "status": tk["state"].upper(),
                     "evidence": {"source": "Get-ScheduledTask AIYE*/Aiye*", "read_at": iso(tasks_src["read_at"]) if tasks_src else None,
                                  "note": "состояние задачи планировщика, не результат работы"}})

    return {"schema": SCHEMA, "observed_at": iso(observed), "written_at": iso(now),
            "machines": machines, "services": services, "carriers": carriers, "work": work}


def write_atomic(doc: dict, path: Path = DEFAULT_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".live-overlay.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        finally:
            raise
