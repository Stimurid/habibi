"""Queue of things that need the owner (owner request 2026-12-24: a Windows widget for logins, captchas, messages).

One place that answers «what is the hub waiting on a person for?». Nothing here is a new source of truth: cards are DERIVED on every read
from what the hub already knows, so a card closes by itself the moment its cause is gone (no stale list to clean):
  * login   - auth_registry items with status `broken` (Telegram on AORUS, Codex, GitHub, Claude, ...);
  * captcha - the LAST job of a free web chat agent (qwen_web / deepseek_web / zai_web / gemini_web) ended on its own `HUMAN:` line
              (captcha / usage limit / tripwire / missing login). A later job of that agent that did not stop that way closes the card;
  * bug     - open reports of the hub bug inbox (bugreports.py), never blocking;
  * alert   - Harpagon / daily-cap / order-pause `HUMAN:` lines of the panel and the supervisor watch anomalies.
State kept in <root>/owner_queue.json is only the owner's own reaction per card id: when it was first seen, «snooze until», «done (check now)».
«Сделал» never closes a card: it hides it for CHECK_GRACE_S and, if the cause is still there afterwards, the card comes back marked
«хаб ещё видит проблему». The captcha is never solved or bypassed here; no password or code passes through this module.

Card: {id, kind (captcha|login|alert|bug), source, title, do (one action), why, severity (blocks_work|attention), opened_at, age_s,
       open: {type: window|panel|url|none, match, url}, state (open|checking|still_broken)}.
Read: GET /owner_queue.json (dashboard.py). Act: POST /api/owner-queue {id, action: snooze|done|ignore (bug cards), hours?}.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA = "AIYE_OWNER_QUEUE_v1"
FILE = "owner_queue.json"
CHECK_GRACE_S = 600           # «Сделал» hides a card this long while the hub re-checks
DEFAULT_SNOOZE_H = 1.0
MAX_SNOOZE_H = 24.0
JOB_SCAN = 80                 # newest job folders looked at for web-chat stops
HUMAN_STOP_MAX_AGE_S = 24 * 3600
WEB_CHAT_AGENTS = ("gemini_web", "deepseek_web", "qwen_web", "zai_web")
_HUMAN = re.compile(r"HUMAN:\s*(\w+)\s+(\w+):\s*(.*)")
_lock = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime | None = None) -> str:
    return (t or _now()).isoformat(timespec="seconds")


def _parse(s: Any) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ---- derivation: what is the hub waiting on a person for -------------------------------------------------------------------------------------

def _from_auth(snap: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for it in ((snap.get("auth_registry") or {}).get("items") or []):
        if it.get("status") != "broken":
            continue
        name = str(it.get("name") or it.get("id"))
        is_tg = "telegram" in str(it.get("id"))
        detail, restore = str(it.get("detail") or ""), str(it.get("restore") or "")
        if str(it.get("id")).startswith("lane_"):          # a source whose mirrors do not answer is an outage, not a login: nobody can «войти» there (owner 2026-12-26)
            out.append({"id": f"login:{it.get('id')}", "kind": "alert", "source": str(it.get("id")), "title": name,
                        "do": f"Не отвечает источник: {name.split(' (')[0]}", "why": (detail.split("; ")[0] + ". " + restore)[:200],
                        "severity": "attention", "since": it.get("broken_since") or "", "open": {"type": "panel", "match": "", "url": ""}})
            continue
        out.append({"id": f"login:{it.get('id')}", "kind": "login", "source": str(it.get("id")), "title": name,
                    "do": f"Войди: {name}", "why": (detail + (". Как войти: " + restore if restore else ""))[:200],
                    "severity": "blocks_work", "since": it.get("broken_since") or "",
                    "open": {"type": "window", "match": "Telegram", "url": ""} if is_tg else {"type": "panel", "match": "", "url": ""}})
    return out


def _web_chat_stops(root: Path) -> list[dict[str, Any]]:
    """Latest job per web-chat agent; a card only while that latest job ended on the agent's own HUMAN: line."""
    jobs = Path(root) / "jobs"
    try:
        dirs = sorted((e for e in os.scandir(jobs) if e.name.startswith("jx-") and e.is_dir()), key=lambda e: e.stat().st_mtime, reverse=True)[:JOB_SCAN]
    except OSError:
        return []
    latest: dict[str, tuple[Path, float]] = {}
    for e in dirs:
        spec = _read(Path(e.path) / "spec.json")
        agent = (spec or {}).get("agent")
        if agent in WEB_CHAT_AGENTS and agent not in latest:
            latest[agent] = (Path(e.path), e.stat().st_mtime)
    labels = {}
    try:
        import chat_web
        labels = {a: s for a, s in chat_web.AGENTS.items()}
    except Exception:  # noqa: BLE001 - the queue must work even if chat_web cannot be imported
        pass
    out = []
    for agent, (folder, mtime) in latest.items():
        if time.time() - mtime > HUMAN_STOP_MAX_AGE_S:
            continue
        try:
            text = (folder / "stderr.log").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m = _HUMAN.search(text)
        if not m or m.group(1) != agent:
            continue
        kind_raw, detail = m.group(2), m.group(3).strip()
        spec = labels.get(agent) or {}
        label = spec.get("label") or agent
        if kind_raw == "login_required":
            kind, do = "login", f"Войди в {label} в окне {spec.get('profile', agent)}"
        elif kind_raw in ("rate_limited",):
            kind, do = "alert", f"{label}: лимит чата, ждать или открыть окно"
        else:
            kind, do = "captcha", f"Реши капчу или проверь окно {spec.get('profile', agent)}"
        out.append({"id": f"{kind}:{agent}", "kind": kind, "source": agent, "title": f"{label} web", "do": do,
                    "why": f"{kind_raw}: {detail}"[:160] + f" (задача {folder.name})", "severity": "blocks_work",
                    "since": datetime.fromtimestamp(mtime, timezone.utc).isoformat(timespec="seconds"),
                    "open": {"type": "window", "match": str(spec.get("profile") or ""), "url": str(spec.get("site") or "")}})
    return out


def _from_alerts(root: Path, snap: dict[str, Any]) -> list[dict[str, Any]]:
    lines = list((snap.get("treasurer") or {}).get("human_lines") or [])
    try:
        import watch
        for a in ((watch.read_latest(Path(root)).get("summary") or {}).get("anomalies") or [])[:10]:
            lines.append(f"HUMAN: {a.get('text')}")
    except Exception:  # noqa: BLE001
        pass
    out = []
    for line in lines:
        text = re.sub(r"^HUMAN:\s*", "", str(line)).strip()
        key = re.sub(r"\d+", "#", text)[:60]          # counters change every minute: the id must not
        out.append({"id": "alert:" + re.sub(r"\W+", "-", key).strip("-").lower(), "kind": "alert", "source": "hub", "title": "Хаб",
                    "do": text[:400], "why": "", "severity": "attention", "since": "", "open": {"type": "panel", "match": "", "url": ""}})
    return out


def _from_google(root: Path) -> list[dict[str, Any]]:
    try:
        import google_consent
        c = google_consent.card(root)
    except Exception:  # noqa: BLE001
        return []
    return [c] if c else []


BUG_CARDS_MAX = 12


def _who(frm: Any) -> str:
    """`from` of a bug report is a dict (label/project/channel/session/cwd/client) or a string: one short human label."""
    if isinstance(frm, dict):
        parts = [str(frm.get(k)) for k in ("label", "client", "channel") if frm.get(k)]
        return " / ".join(dict.fromkeys(parts)) or "агент"
    return str(frm or "агент")


def _from_bugs(root: Path) -> list[dict[str, Any]]:
    """Open bug reports of the hub inbox (bugreports.py) as non-blocking cards; the card closes when the bug leaves status `open`."""
    try:
        import bugreports
        rows = [r for r in bugreports._fold(root).values() if r.get("status", "open") == "open"]
        rows.sort(key=lambda r: r.get("received_at", ""), reverse=True)
        return [{"id": f"bug:{r['id']}", "kind": "bug", "source": _who(r.get("from")), "title": str(r.get("title") or "без названия")[:200],
                 "important": r.get("severity") in ("high", "critical"),
                 "do": "Разобрать багрепорт", "why": f"тип {r.get('kind', 'other')}, severity {r.get('severity', 'normal')}, от {_who(r.get('from'))}",
                 "severity": "attention", "since": str(r.get("received_at") or ""),
                 "open": {"type": "url", "match": "", "url": bugreports.viewer_url(r["id"])}} for r in rows[:BUG_CARDS_MAX]]
    except Exception:  # noqa: BLE001 - bugs must never break the logins/captchas
        return []


def derive(root: Path, snap: dict[str, Any]) -> list[dict[str, Any]]:
    cards: dict[str, dict[str, Any]] = {}
    for src in (_from_auth(snap), _web_chat_stops(root), _from_alerts(root, snap), _from_google(root), _from_bugs(root)):
        for c in src:
            cards.setdefault(c["id"], c)
    return list(cards.values())


# ---- the owner's reactions ------------------------------------------------------------------------------------------------------------------

def _load(root: Path) -> dict[str, Any]:
    d = _read(Path(root) / FILE)
    return d if isinstance(d, dict) and isinstance(d.get("cards"), dict) else {"cards": {}}


def _save(root: Path, state: dict[str, Any]) -> None:
    p = Path(root) / FILE
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def act(root: Path, card_id: str, action: str, hours: float | None = None, now: datetime | None = None) -> dict[str, Any]:
    """snooze: hide for `hours`; done: hide for CHECK_GRACE_S while the hub checks again. Never closes the card by itself."""
    now = now or _now()
    if action not in ("snooze", "done", "ignore"):
        raise ValueError("unknown action")
    if not re.fullmatch(r"[\w:.\-]{1,80}", card_id or ""):
        raise ValueError("bad id")
    if action == "ignore":                  # bug cards only: the report gets status wont_fix and leaves the queue for good (owner 2026-12-26)
        if not card_id.startswith("bug:"):
            raise ValueError("ignore is for bug cards")
        import bugreports
        bugreports.set_status(root, card_id[4:], "wont_fix", ignored_by="owner-widget", ignored_at=_iso(now))
        return {"id": card_id, "action": action}
    with _lock:
        st = _load(root)
        rec = st["cards"].setdefault(card_id, {"first_seen": _iso(now)})
        if action == "snooze":
            h = min(max(float(hours or DEFAULT_SNOOZE_H), 0.1), MAX_SNOOZE_H)
            rec["snooze_until"] = _iso(now + timedelta(hours=h))
        else:
            rec["ack_at"] = _iso(now)
        _save(root, st)
    return {"id": card_id, "action": action}


def view(root: Path, snap: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    now = now or _now()
    derived = derive(Path(root), snap or {})
    with _lock:
        st = _load(root)
        known = st["cards"]
        changed = False
        cards: list[dict[str, Any]] = []
        hidden = 0
        for c in derived:
            rec = known.setdefault(c["id"], {})
            if not rec.get("first_seen"):
                rec["first_seen"] = c.get("since") or _iso(now)
                changed = True
            opened = _parse(rec["first_seen"]) or now
            c["opened_at"], c["age_s"] = rec["first_seen"], max(0, int((now - opened).total_seconds()))
            c.pop("since", None)
            c["state"] = "open"
            snooze, ack = _parse(rec.get("snooze_until")), _parse(rec.get("ack_at"))
            if snooze and snooze > now:
                hidden += 1
                continue
            if ack:
                if (now - ack).total_seconds() < CHECK_GRACE_S:
                    hidden += 1
                    continue
                c["state"] = "still_broken"
                c["why"] = ("хаб ещё видит проблему. " + c.get("why", "")).strip()
            cards.append(c)
        live_ids = {c["id"] for c in derived}
        for gone in [k for k in known if k not in live_ids]:   # cause gone: the card closed itself, forget the reaction
            del known[gone]
            changed = True
        if changed:
            _save(root, st)
    cards.sort(key=lambda c: (c["severity"] != "blocks_work", -c["age_s"]))
    return {"schema": SCHEMA, "generated": _iso(now), "count": len(cards), "blocking": sum(c["severity"] == "blocks_work" for c in cards),
            "hidden": hidden, "cards": cards}


_sum_cache: dict[str, Any] = {"at": 0.0, "val": None}


def summary(root: Path, snap: dict[str, Any], max_age: float = 10.0) -> dict[str, Any]:
    """Compact form for the panel pill (/data.json `owner_queue`): count, blocking, card titles. Cached: the panel polls often, the job scan is not free."""
    if _sum_cache["val"] is not None and time.monotonic() - _sum_cache["at"] < max_age:
        return _sum_cache["val"]
    try:
        v = view(root, snap)
        val = {"count": v["count"], "blocking": v["blocking"], "titles": [f"{c['title']}: {c['do']}"[:100] for c in v["cards"][:5]]}
    except Exception:  # noqa: BLE001 - the panel must never break because of this block
        val = {"count": 0, "blocking": 0, "titles": [], "error": True}
    _sum_cache.update(at=time.monotonic(), val=val)
    return val
