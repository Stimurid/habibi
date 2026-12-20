"""Read-only card of one hub job for the dashboard: who sent it, what it belongs to, why this model, what it linked to, how it ended.

Everything comes from files the executor already keeps in <root>/jobs/<id>/ (spec.json, receipt.json or status.json, report.md, prompt.txt, logs)
and from the plan/order the job belongs to. Nothing is written. Sensitive jobs never expose prompt or logs.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

ID_RE = re.compile(r"^jx-[0-9a-f]{6,32}$")
TIER_RU = {"cheap": "дешёвый", "standard": "стандартный", "premium": "топ", "extra": "экстра-топ", "explicit": "задан явно", "rule": "по правилу", "default": "родной дефолт CLI"}
URGENCY_RU = {"now": "срочно", "by_morning": "к утру", "whenever": "когда-нибудь"}
_children_cache: tuple[float, dict[str, list[str]]] = (0.0, {})


def _read(path: Path) -> dict[str, Any]:
    try:
        v = json.loads(path.read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def _tail(path: Path, n: int) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-n:].strip()
    except OSError:
        return ""


def _head(path: Path, n: int) -> str:
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            return f.read(n).strip()
    except OSError:
        return ""


def _children(root: Path) -> dict[str, list[str]]:
    """parent/after -> job ids; one scan of the job specs, cached for 20 s."""
    global _children_cache
    now = time.monotonic()
    if now - _children_cache[0] < 20:
        return _children_cache[1]
    idx: dict[str, list[str]] = {}
    jobs = Path(root) / "jobs"
    for d in jobs.iterdir() if jobs.is_dir() else []:
        spec = _read(d / "spec.json")
        for key in ("parent", "after"):
            if spec.get(key):
                idx.setdefault(str(spec[key]), []).append(d.name)
    _children_cache = (now, idx)
    return idx


def why_model(spec: dict[str, Any]) -> list[str]:
    """The model choice in plain words, from the fields resolve_model() left on the spec."""
    src, tier, role, urg = str(spec.get("model_source") or ""), spec.get("model_tier"), spec.get("role"), spec.get("urgency")
    base, _, plus = src.partition("+")
    out: list[str] = []
    reason = {
        "explicit_model": "модель названа прямо в запросе — хаб её не выбирал",
        "explicit_tier": f"в запросе задан уровень «{TIER_RU.get(str(tier), tier)}», модель взята из таблицы уровней этого агента",
        "explicit_default": "в запросе прямо сказано: взять родную модель CLI",
        "cli_default": "оставлена родная модель CLI (keep_cli_default)",
        "routing_rule": "модель дало правило маршрутизации",
        "role": f"по роли «{role}»: уровень «{TIER_RU.get(str(tier), tier)}»",
        "role_inferred": f"роль «{role}» хаб угадал сам, по ней уровень «{TIER_RU.get(str(tier), tier)}»",
        "kind": f"по виду задачи (kind={spec.get('kind')}): уровень «{TIER_RU.get(str(tier), tier)}»",
    }.get(base)
    out.append(reason or (f"источник выбора: {src}" if src else "источник выбора не записан (старая задача)"))
    if plus == "urgency":
        out.append(f"срочность «{URGENCY_RU.get(str(urg), urg)}» сдвинула уровень вниз: работа может подождать, топ-модель на неё не тратим")
    if spec.get("agent_locked"):
        out.append("исполнитель закреплён запросом, планировщик его не менял")
    if spec.get("escalation_reason"):
        out.append(f"эскалация: {spec['escalation_reason']}")
    if spec.get("routing"):
        out.append("решение планировщика: " + json.dumps(spec["routing"], ensure_ascii=False)[:300])
    if spec.get("advice"):
        out.append("совет хаба: " + str(spec["advice"])[:300])
    return out


def _belongs(root: Path, spec: dict[str, Any]) -> dict[str, Any] | None:
    oid = str(spec.get("order_id") or "")
    if not re.fullmatch(r"(pl|od)-[0-9a-f]{6,32}", oid):
        return None
    folder = "plans" if oid.startswith("pl-") else "orders"
    doc = _read(Path(root) / folder / f"{oid}.json")
    if not doc:
        return {"id": oid, "kind": "пайплайн" if folder == "plans" else "заказ", "missing": True, "step": spec.get("step_id")}
    siblings = doc.get("jobs") if isinstance(doc.get("jobs"), dict) else {}
    out: dict[str, Any] = {
        "id": oid, "kind": "пайплайн (план)" if folder == "plans" else "заказ", "step": spec.get("step_id"), "state": doc.get("state"),
        "ticket": doc.get("ticket"), "goal": str(doc.get("goal") or "")[:500], "outcome": str(doc.get("outcome") or "")[:300],
        "repo": doc.get("repo"), "steps": {str(k): str(v) for k, v in siblings.items()},
        "planner_job": doc.get("planner_job"), "created_at": doc.get("created_at")}
    if folder == "plans":
        loop = _read(Path(root) / "state" / "plan_loops" / f"{oid}.json")
        asm = loop.get("assembly") if isinstance(loop.get("assembly"), dict) else None
        if asm is not None:
            out["assembly"] = {"pass": int(asm.get("pass") or 0), "fail": int(asm.get("fail") or 0),
                               "criteria": asm.get("criteria") if isinstance(asm.get("criteria"), dict) else {}}
    return out


def card(root: Path, jid: str) -> dict[str, Any]:
    if not ID_RE.match(jid or ""):
        raise ValueError("bad job id")
    d = Path(root) / "jobs" / jid
    spec = _read(d / "spec.json")
    if not spec:
        raise FileNotFoundError(jid)
    rcpt = _read(d / "receipt.json") or _read(d / "status.json")
    sens = bool(spec.get("sensitive"))
    kids = _children(root).get(jid, [])
    report = _head(d / "report.md", 1400)
    summary = {m.group(1): m.group(2).strip() for m in re.finditer(r"^\*\*(Итог|Дальше|Состояние):\*\*\s*(.+)$", report, re.M)}
    pf = spec.get("ecology_preflight") or {}
    outcome = rcpt.get("outcome") or {}
    return {
        "id": jid, "state": rcpt.get("state") or "QUEUED/RUNNING", "quality": rcpt.get("quality"), "reason": rcpt.get("reason"),
        "who": {"client": spec.get("client"), "agent": spec.get("agent"), "role": spec.get("role"), "role_source": spec.get("role_source"),
                "mode": spec.get("mode"), "kind": spec.get("kind"), "created_at": spec.get("created_at"),
                # the chat that sent it (callerinfo.py); None on jobs created before it was recorded: said honestly, never guessed
                "caller": spec.get("caller"), "chat_recorded": bool(spec.get("caller"))},
        "work": {"ticket": spec.get("ticket"), "ticket_source": spec.get("ticket_source"), "repo": spec.get("repo"),
                 "project_target": spec.get("project_target"), "purpose": spec.get("purpose"), "experiment": spec.get("experiment"),
                 "attempt": spec.get("attempt"), "retry_of": spec.get("retry_of"), "max_seconds": spec.get("max_seconds"),
                 "allow_edits": spec.get("allow_edits"), "run_tests": spec.get("run_tests")},
        "belongs": _belongs(root, spec),
        "model": {"model": spec.get("model"), "tier": spec.get("model_tier"), "source": spec.get("model_source"), "urgency": spec.get("urgency"),
                  "why": why_model(spec)},
        "links": {"parent": spec.get("parent"), "after": spec.get("after"), "also_after": spec.get("also_after"), "depth": spec.get("depth"),
                  "children": kids[:12], "children_total": len(kids),
                  "note": "Здесь только задачи, которые породил или чьим результатом ждёт сам хаб. Субагенты внутри CLI модели (codex, cursor, claude) хаб не видит."},
        "turns": {"used": rcpt.get("turns_used"), "max": rcpt.get("max_turns") if rcpt.get("max_turns") is not None else spec.get("max_turns"),
                  "loop_suspect": bool(rcpt.get("loop_suspect"))},
        "result": {"started_at": rcpt.get("started_at"), "ended_at": rcpt.get("ended_at"), "exit_code": rcpt.get("exit_code"),
                   "error_class": rcpt.get("error_class"), "diagnosis": rcpt.get("diagnosis"), "evidence": outcome.get("evidence"),
                   "files_modified": outcome.get("files_modified"), "commits": outcome.get("commits"), "tests": rcpt.get("tests"),
                   "publish": {k: (v or {}).get("status") for k, v in (rcpt.get("publish") or {}).items() if isinstance(v, dict)},
                   "summary": summary},
        "gates": {"ecology": pf.get("verdict"), "blocks": pf.get("blocks"), "write_authorized": (pf.get("permission") or {}).get("write_authorized"),
                  "mount": (pf.get("mount") or {}).get("status")},
        "sensitive": sens,
        "prompt_head": "" if sens else _head(d / "prompt.txt", 900),
        "stdout_tail": "" if sens else _tail(d / "stdout.log", 1500),
        "stderr_tail": "" if sens else _tail(d / "stderr.log", 700),
    }
