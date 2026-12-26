"""Hub self-watch: every 20 minutes the hub itself collects a short control summary of its executors.

Why: ChatGPT automations run at most once an hour and direct access to AORUS (Desktop Commander) is paid and capped.
The owner wants control more often than hourly, done by the hub, with no new paid service.

What it is: one more thread of the supervisor (`executor.watch_worker`), not a daemon. Every `interval_minutes` it runs `collect`
(read-only: job folders, supervisor heartbeat, the two ports; provider limits only as the information field `limits_exhausted`, never an anomaly), writes
    <root>/state/watch/latest.json   the summary (schema AIYE_HUB_WATCH_v1) with `line` (one readable string)
    <root>/state/watch/latest.txt    the same line
    <root>/state/watch/journal-YYYY-MM-DD.jsonl   one row per tick
and, when an anomaly is NEW (not notified in the last `renotify_hours`), tells the owner: `WATCH_ANOMALY` event, `ALERT.txt`
(HUMAN: lines, also shown by `executor.py doctor`) and, when `telegram` is on, the owner's existing Telegram bot (the OpenClaw bot that
already carries the backup alerts). No new service.

Reading: `read_latest` (facade tool `executor_watch`, dashboard `/watch.json`, `executor.py watch --status`) never trusts the supervisor to
say it is alive: it computes the age itself, and a summary older than `stale_after_minutes` (40) is the separate signal
`CONTROL_NOT_RUNNING`. So a dead watch is visible to anyone who reads the summary, with no reliance on the hub.

Config (optional, <root>/state/watch/config.json): enabled, telegram, interval_minutes, stale_after_minutes, queue_wait_minutes,
running_silent_minutes, failure_lookback_minutes, renotify_hours, ports.
"""
from __future__ import annotations

import contextlib
import json
import os
import socket
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

SCHEMA = "AIYE_HUB_WATCH_v1"
CLIENT = "WATCH"

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": True,
    "telegram": True,
    "interval_minutes": 20,
    "stale_after_minutes": 40,
    "queue_wait_minutes": 60,          # a QUEUED job (not waiting on --after) older than this is stuck
    "organ_health_wait_minutes": 15,
    "notification_retry_minutes": 5,
    "running_silent_minutes": 30,      # RUNNING with no new stdout/stderr for this long
    "failure_lookback_minutes": 60,    # failed / empty results that ended within this window
    "renotify_hours": 24,
    "ports": {"dashboard": 8765, "remote_facade": 8766},
}

FAILED_STATES = {"FAILED", "TIMED_OUT", "INTERRUPTED"}
EMPTY_QUALITY = {"SUSPECT_EMPTY", "NO_CODE_DELIVERABLE"}
SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def parse(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        s = str(value).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _read(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def _write(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + os.urandom(4).hex() + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def state_dir(root: Path) -> Path:
    return Path(root) / "state" / "watch"


def request_tick(root: Path) -> None:
    """Wake the existing watcher on its next minute check; never send from the scheduler."""
    _write(state_dir(root) / "urgent.request", {"at": iso(utc_now())})


def config(root: Path) -> dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    own = _read(state_dir(root) / "config.json", {}) or {}
    for k, v in own.items():
        if k in cfg:
            cfg[k] = {**cfg[k], **v} if isinstance(cfg[k], dict) and isinstance(v, dict) else v
    return cfg


def set_config(root: Path, key: str, value: Any) -> dict[str, Any]:
    if key not in DEFAULT_CONFIG:
        raise ValueError(f"unknown watch setting {key!r}; known: {sorted(DEFAULT_CONFIG)}")
    path = state_dir(root) / "config.json"
    own = _read(path, {}) or {}
    own[key] = value
    _write(path, own)
    return config(root)


def _port_open(port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _pid_alive(pid: Any) -> bool:
    try:
        import executor
        return bool(executor.pid_alive(pid))
    except Exception:  # noqa: BLE001
        return True  # unknown is not an anomaly


def _anomaly(kind: str, severity: str, key: str, text: str, **extra: Any) -> dict[str, Any]:
    return {"kind": kind, "severity": severity, "key": key, "text": text, **extra}


def _newest_log_mtime(folder: Path) -> float:
    best = 0.0
    for name in ("stdout.log", "stderr.log"):
        try:
            best = max(best, (folder / name).stat().st_mtime)
        except OSError:
            pass
    return best


def _vpn_guard_section(now: datetime) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Read-only check that AI-VPN-Guard (vpn/vpn-guard.ps1) is alive.

    Guards against the 2026-12-23 incident: AmneziaVPN disconnect during profile switch
    let Claude/ChatGPT see real RU IP because the guard was never installed. Supervisor is
    the one place that always runs on this box, so missing/dead guard is an anomaly here.
    """
    import subprocess  # local: Windows-only path, safe-fail on other OS
    state: dict[str, Any] = {"platform": sys.platform}
    anomalies: list[dict[str, Any]] = []
    if not sys.platform.startswith("win"):
        state["skipped"] = "non-windows host"
        return state, anomalies

    # Primary signal: is a powershell.exe process actually running vpn-guard.ps1 right now.
    # The guard writes to guard.log only on state changes (OPEN↔BLOCK) and on 5-min IP refresh,
    # so log age is NOT a liveness signal. Process presence is.
    proc_alive = False
    proc_pid: int | None = None
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command",
                            "@(Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | "
                            "Where-Object {$_.CommandLine -like '*vpn-guard.ps1*'} | "
                            "Select-Object -First 1 -ExpandProperty ProcessId)"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
        if r.returncode == 0 and r.stdout.strip().isdigit():
            proc_pid = int(r.stdout.strip())
            proc_alive = True
    except (OSError, subprocess.TimeoutExpired):
        pass
    state["process"] = {"alive": proc_alive, "pid": proc_pid}

    log_path = Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "AiyeVpnGuard" / "guard.log"
    log_exists = log_path.exists()
    last_state: str | None = None
    log_age_s: float | None = None
    if log_exists:
        with contextlib.suppress(OSError):
            log_age_s = max(0.0, (now - datetime.fromtimestamp(log_path.stat().st_mtime, tz=timezone.utc)).total_seconds())
            tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-10:]
            for line in reversed(tail):
                if " OPEN " in line or " BLOCK " in line:
                    last_state = "OPEN" if " OPEN " in line else "BLOCK"
                    break
    state["log_age_s"] = None if log_age_s is None else round(log_age_s)
    state["last_state"] = last_state

    if not log_exists:
        anomalies.append(_anomaly("vpn_guard_not_installed", "critical", "vpn_guard:install",
                                  "AI-VPN-Guard не установлен (нет C:\\ProgramData\\AiyeVpnGuard\\guard.log) — запусти vpn/install-vpn-guard.ps1 (admin)"))
    elif not proc_alive:
        anomalies.append(_anomaly("vpn_guard_dead", "critical", "vpn_guard:process",
                                  "AI-VPN-Guard процесс не бежит — AI endpoints не защищены при обрыве VPN; перезапусти Scheduled Task AI-VPN-Guard"))

    # Secondary: firewall rule group must exist as an object (Enabled is toggled by the guard itself,
    # so we check existence, not Enabled state). Zero rules = someone removed them.
    rule_object_count = 0
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command",
                            "@(Get-NetFirewallRule -Group 'AI-VPN-Guard' -ErrorAction SilentlyContinue).Count"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
        if r.returncode == 0 and r.stdout.strip().isdigit():
            rule_object_count = int(r.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    state["firewall_rule_objects"] = rule_object_count
    if rule_object_count == 0 and log_age_s is not None:
        # guard is logging but has no rule to flip: broken state.
        anomalies.append(_anomaly("vpn_guard_firewall_empty", "critical", "vpn_guard:firewall",
                                  "guard крутится, но в группе AI-VPN-Guard нет ни одного правила брандмауэра"))

    state["ok"] = not anomalies
    return state, anomalies


def _jobs_section(root: Path, now: datetime, cfg: dict[str, Any], pid_alive: Callable[[Any], bool]) -> tuple[dict, list]:
    counts: dict[str, int] = {}
    anomalies: list[dict[str, Any]] = []
    lookback = now - timedelta(minutes=cfg["failure_lookback_minutes"])
    retried = 0
    for folder in (Path(root) / "jobs").glob("jx-*"):
        st = _read(folder / "status.json")
        if not isinstance(st, dict):
            continue
        state = str(st.get("state") or "?")
        counts[state] = counts.get(state, 0) + 1
        jid = folder.name
        updated = parse(st.get("updated_at"))
        if state == "RUNNING":
            started = parse(st.get("started_at")) or updated
            deadline = float(st.get("deadline_seconds") or 0)
            if started and deadline and (now - started).total_seconds() > deadline * 1.5 + 300:
                anomalies.append(_anomaly("running_over_deadline", "warning", f"over:{jid}",
                                          f"{jid} ({st.get('agent')}) идёт {int((now - started).total_seconds() // 60)} мин при лимите {int(deadline // 60)} мин",
                                          job_id=jid))
            elif started:
                last_out = max(_newest_log_mtime(folder), started.timestamp())
                silent_min = (now.timestamp() - last_out) / 60
                if silent_min > cfg["running_silent_minutes"] and (now - started).total_seconds() / 60 > cfg["running_silent_minutes"]:
                    anomalies.append(_anomaly("running_silent", "warning", f"silent:{jid}",
                                              f"{jid} ({st.get('agent')}) {int(silent_min)} мин без вывода", job_id=jid))
            pid = st.get("pid")
            if pid and not pid_alive(pid) and st.get("supervisor_pid") and not pid_alive(st.get("supervisor_pid")):
                anomalies.append(_anomaly("running_orphan", "warning", f"orphan:{jid}",
                                          f"{jid}: RUNNING, но процесс и его супервизор мертвы", job_id=jid))
        elif state == "QUEUED":
            spec = _read(folder / "spec.json", {}) or {}
            health_since = parse(st.get("organ_wait_since"))
            if spec.get("after") and not health_since:
                continue                                         # waits for its predecessor on purpose
            since = health_since or parse(st.get("queued_at")) or parse(spec.get("created_at")) or updated
            threshold = cfg["organ_health_wait_minutes"] if health_since else cfg["queue_wait_minutes"]
            if since and (now - since).total_seconds() / 60 > threshold:
                anomalies.append(_anomaly("queued_too_long", "warning", f"queued:{jid}",
                                          f"{jid} ({spec.get('ticket') or spec.get('agent')}) в очереди "
                                          f"{int((now - since).total_seconds() // 60)} мин: "
                                          + str(st.get("wait_reason") or st.get("reason") or "нет свободного исполнителя")[:220], job_id=jid))
        elif state in FAILED_STATES and updated and updated >= lookback:
            cont = _read(folder / "continuation.json", {}) or {}
            if cont.get("retry_job") or cont.get("settled"):
                retried += 1                                      # the hub already took it over
                continue
            rec = _read(folder / "receipt.json", {}) or {}
            anomalies.append(_anomaly("job_failed", "warning", f"failed:{jid}",
                                      f"{jid} ({rec.get('agent') or st.get('agent')}) {state}: {str(rec.get('reason') or st.get('reason') or '')[:100]}",
                                      job_id=jid))
        elif state == "SUCCEEDED" and updated and updated >= lookback:
            rec = _read(folder / "receipt.json", {}) or {}
            if rec.get("quality") in EMPTY_QUALITY:
                anomalies.append(_anomaly("empty_result", "warning", f"empty:{jid}",
                                          f"{jid} ({rec.get('agent')}) завершён, но результат пустой ({rec.get('quality')})", job_id=jid))
    return {"by_state": counts, "retried_by_hub_in_window": retried}, anomalies


def _limits_section(now: datetime) -> tuple[dict, list]:
    """Provider limits are INFORMATION only (owner 2026-11-23): never an anomaly, never a notice. Returns (per-provider state, exhausted list)."""
    out: dict[str, Any] = {}
    exhausted: list[dict[str, Any]] = []
    try:
        from aorus_llm import budget
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {str(exc)[:100]}"}, []
    for provider in budget.WINDOWS:
        try:
            a = budget.assess(provider)
        except Exception as exc:  # noqa: BLE001
            out[provider] = {"error": f"{type(exc).__name__}"}
            continue
        state = getattr(a, "state", None)
        out[provider] = {"state": state, "used": getattr(a, "used_fraction", None)}
        if state == budget.EXHAUSTED:
            detail = str(getattr(a, "detail", "") or "EXHAUSTED")
            exhausted.append({"provider": provider, "reason": detail[:200], "resets_at": getattr(a, "resets_at", None)})
    return out, exhausted


def collect(root: Path, now: datetime | None = None, cfg: dict[str, Any] | None = None,
            pid_alive: Callable[[Any], bool] | None = None, port_open: Callable[[int], bool] | None = None,
            limits: bool = True, branch_repo: Any = "live") -> dict[str, Any]:
    """Read-only. Safe in any process; the supervisor persists it, the CLI and the facade may call it live.

    branch_repo: the checkout the branch guard watches ("live" = this repository; None = skip, used by hermetic tests)."""
    now = now or utc_now()
    cfg = cfg or config(root)
    pid_alive = pid_alive or _pid_alive
    port_open = port_open or _port_open
    anomalies: list[dict[str, Any]] = []

    sup = _read(Path(root) / "supervisor.json", {}) or {}
    hb = parse(sup.get("updated_at"))
    hb_age = None if hb is None else max(0.0, (now - hb).total_seconds())
    sup_ok = bool(sup.get("status") in ("RUNNING", "DRAINING") and hb_age is not None and hb_age <= 90 and pid_alive(sup.get("pid")))
    supervisor = {"status": sup.get("status"), "pid": sup.get("pid"), "heartbeat_age_s": None if hb_age is None else round(hb_age),
                  "source_sha": sup.get("source_sha"), "alive": sup_ok}
    if not sup_ok:
        anomalies.append(_anomaly("supervisor_down", "critical", "supervisor_down",
                                  f"супервизор хаба не жив (status={sup.get('status')}, пульс {supervisor['heartbeat_age_s']} с назад)"))

    ports = {}
    for name, port in (cfg.get("ports") or {}).items():
        ok = port_open(port)
        ports[name] = {"port": port, "listening": ok}
        if not ok:
            anomalies.append(_anomaly("port_down", "critical", f"port:{name}", f"порт {port} ({name}) не отвечает"))

    jobs, job_anoms = _jobs_section(root, now, cfg, pid_alive)
    anomalies += job_anoms
    vpn_guard, vpn_anoms = _vpn_guard_section(now)
    anomalies += vpn_anoms
    branch_state: dict[str, Any] = {"skipped": True}
    if branch_repo:
        import branch_guard
        repo_path = Path(__file__).resolve().parents[2] if branch_repo == "live" else Path(branch_repo)
        repos = branch_guard.default_repos(repo_path) if branch_repo == "live" else [repo_path]
        try:
            branch_state, branch_anoms = branch_guard.check_all(repos, now)
        except Exception as exc:  # noqa: BLE001  the guard must never break the watch tick
            branch_state, branch_anoms = {"error": f"{type(exc).__name__}: {str(exc)[:100]}"}, []
        anomalies += branch_anoms
    registry_state: dict[str, Any] = {"skipped": True}
    if branch_repo:   # hermetic tests pass branch_repo=None; they must not scan GitHub or the real world
        try:
            import registry_sync
            registry_state, registry_anoms = registry_sync.tick(root, now)
        except Exception as exc:  # noqa: BLE001  never breaks the watch tick
            registry_state, registry_anoms = {"error": f"{type(exc).__name__}: {str(exc)[:100]}"}, []
        anomalies += registry_anoms
    lim: dict[str, Any] = {}
    exhausted: list[dict[str, Any]] = []
    if limits:
        lim, exhausted = _limits_section(now)
    anomalies.sort(key=lambda a: (SEVERITY_ORDER.get(a["severity"], 9), a["key"]))

    by_state = jobs["by_state"]
    head = (f"идёт {by_state.get('RUNNING', 0)}, в очереди {by_state.get('QUEUED', 0)}, "
            f"провалов в окне без подхвата {sum(1 for a in anomalies if a['kind'] == 'job_failed')}")
    if anomalies:
        line = f"КОНТРОЛЬ {iso(now)}: АНОМАЛИЙ {len(anomalies)} | {head} | " + "; ".join(a["text"] for a in anomalies[:4])
    else:
        line = f"КОНТРОЛЬ {iso(now)}: ОК | {head}"
    if exhausted:
        line += " | лимиты исчерпаны (инфо): " + ", ".join(e["provider"] for e in exhausted)
    catalog: dict[str, Any] = {}
    if limits:
        with contextlib.suppress(Exception):
            import provider_catalog
            catalog = provider_catalog.summary(root)
    changes = [f"{p}: +{','.join(c['last_change']['added']) or '-'} -{','.join(c['last_change']['removed']) or '-'}"
               for p, c in catalog.items() if c.get("last_change") and (now - (parse(c["last_change"]["at"]) or now)).total_seconds() < 3 * 86400]
    if changes:
        line += " | набор моделей провайдеров изменился (инфо): " + "; ".join(changes)
    return {"schema": SCHEMA, "generated_at": iso(now), "interval_minutes": cfg["interval_minutes"],
            "verdict": "ANOMALY" if anomalies else "OK", "line": line, "anomalies": anomalies,
            "supervisor": supervisor, "ports": ports, "jobs": jobs, "limits": limits and lim or {}, "limits_exhausted": exhausted,
            "provider_catalog": catalog, "vpn_guard": vpn_guard, "branch_guard": branch_state, "registry_sync": registry_state}


def read_latest(root: Path, now: datetime | None = None) -> dict[str, Any]:
    """The persisted summary plus an honest age. A summary older than stale_after_minutes is CONTROL_NOT_RUNNING."""
    now = now or utc_now()
    cfg = config(root)
    summary = _read(state_dir(root) / "latest.json")
    if not isinstance(summary, dict):
        return {"ok": True, "signal": "CONTROL_NOT_RUNNING", "reason": "нет ни одной сводки контроля",
                "stale_after_minutes": cfg["stale_after_minutes"], "summary": None}
    gen = parse(summary.get("generated_at"))
    age = None if gen is None else max(0.0, (now - gen).total_seconds() / 60)
    stale = age is None or age > cfg["stale_after_minutes"]
    return {"ok": True, "signal": "CONTROL_NOT_RUNNING" if stale else "CONTROL_RUNNING",
            "age_minutes": None if age is None else round(age, 1), "stale_after_minutes": cfg["stale_after_minutes"],
            "expected_every_minutes": cfg["interval_minutes"], "enabled": cfg["enabled"],
            "reason": (f"последняя сводка {round(age)} мин назад, порог {cfg['stale_after_minutes']}" if stale and age is not None else
                       ("у сводки нет времени" if stale else "")),
            "summary": summary}


def human_lines(root: Path, now: datetime | None = None) -> list[str]:
    """Doctor's HUMAN: lines: a dead watch and the anomalies of the last summary."""
    r = read_latest(root, now)
    lines = []
    if r["signal"] == "CONTROL_NOT_RUNNING" and r.get("enabled", True):
        lines.append(f"HUMAN: CONTROL_NOT_RUNNING - {r['reason']}")
    for a in ((r.get("summary") or {}).get("anomalies") or [])[:10]:
        lines.append(f"HUMAN: watch {a['kind']}: {a['text']}"[:320])
    return lines


def _telegram_send(text: str) -> dict[str, Any]:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    import backup_alert_lib as lib
    token, chat = lib.load_openclaw_telegram(lib.DEFAULT_OPENCLAW)
    result = lib.send_telegram(token, chat, text)
    if result.get("ok") is not True:
        raise RuntimeError("Telegram did not confirm sendMessage")
    return {"message_id": (result.get("result") or {}).get("message_id")}


def tick(root: Path, now: datetime | None = None, emit: Callable[..., None] | None = None,
         send_fn: Callable[[str], Any] | None = None, force: bool = False, **collect_kw: Any) -> dict[str, Any] | None:
    """Persist one summary when due (or forced). Returns the summary, or None when not due / disabled."""
    now = now or utc_now()
    cfg = config(root)
    if not cfg["enabled"] and not force:
        return None
    sdir = state_dir(root)
    prev = _read(sdir / "latest.json")
    prev_gen = parse((prev or {}).get("generated_at"))
    urgent = _read(sdir / "urgent.request")
    previous_notice = (prev or {}).get("notification") or {}
    retry_due = (previous_notice.get("status") == "FAILED" or previous_notice.get("pending_count", 0) > 0)
    interval = cfg["notification_retry_minutes"] if retry_due else cfg["interval_minutes"]
    if not force and not urgent and prev_gen and (now - prev_gen).total_seconds() < interval * 60:
        return None
    summary = collect(root, now, cfg, **collect_kw)
    gap = None if prev_gen is None else (now - prev_gen).total_seconds() / 60
    if gap is not None and gap > cfg["stale_after_minutes"]:
        summary["gap_minutes"] = round(gap)
        summary["anomalies"].append(_anomaly("watch_gap", "warning", "watch_gap",
                                             f"контроль не работал {round(gap)} мин (с {iso(prev_gen)})"))
        summary["verdict"] = "ANOMALY"
    notified = _read(sdir / "notified.json", {}) or {}
    horizon = now - timedelta(hours=cfg["renotify_hours"])
    notified = {k: v for k, v in notified.items() if (parse(v) or now) >= horizon}
    fresh = [a for a in summary["anomalies"] if a["key"] not in notified]
    summary["new_anomalies"] = [a["key"] for a in fresh]
    summary["notification"] = {"status": "PENDING" if fresh else "NOT_REQUIRED", "pending_count": len(fresh)}
    _write(sdir / "latest.json", summary)
    (sdir / "latest.txt").write_text(summary["line"] + "\n", encoding="utf-8")
    journal = sdir / f"journal-{iso(now)[:10]}.jsonl"
    with journal.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": summary["generated_at"], "verdict": summary["verdict"], "anomalies": [a["key"] for a in summary["anomalies"]],
                            "jobs": summary["jobs"]["by_state"]}, ensure_ascii=False, sort_keys=True) + "\n")
    alert = sdir / "ALERT.txt"
    if summary["anomalies"]:
        alert.write_text("\n".join(f"HUMAN: {a['text']}" for a in summary["anomalies"]) + f"\n(сводка {summary['generated_at']})\n", encoding="utf-8")
    else:
        alert.unlink(missing_ok=True)
    if fresh:
        if emit:
            emit("WATCH_ANOMALY", count=len(fresh), keys=[a["key"] for a in fresh][:20])
        if cfg["telegram"]:
            batch = fresh[:8]
            keys = [a["key"] for a in batch]
            text = "[Хаб AORUS, контроль] новые аномалии:\n" + "\n".join(f"- {a['text'][:360]}" for a in batch)
            summary["notification"].update(attempted_at=iso(now), keys=keys)
            try:
                result = (send_fn or _telegram_send)(text)
                if isinstance(result, dict) and result.get("ok") is False:
                    raise RuntimeError("Notification channel rejected the message")
            except Exception as exc:  # noqa: BLE001 - the owner channel failing never stops the watch
                summary["notification"].update(status="FAILED", error_type=type(exc).__name__)
                if emit:
                    emit("WATCH_NOTIFY_ERROR", error_type=type(exc).__name__, keys=keys)
            else:
                for key in keys:
                    notified[key] = iso(now)
                summary["notification"].update(status="SENT", pending_count=len(fresh) - len(batch))
                if isinstance(result, dict) and result.get("message_id") is not None:
                    summary["notification"]["message_id"] = result["message_id"]
                if emit:
                    emit("WATCH_NOTIFIED", keys=keys, message_id=summary["notification"].get("message_id"))
        else:
            summary["notification"].update(status="DISABLED", pending_count=0)
    _write(sdir / "notified.json", notified)
    _write(sdir / "latest.json", summary)
    if urgent and _read(sdir / "urgent.request") == urgent:
        (sdir / "urgent.request").unlink(missing_ok=True)
    return summary


def worker(root: Path, stop: Any, emit: Callable[..., None], check_every: float = 60.0) -> None:
    """Thread body for the supervisor: checks every minute whether a tick is due."""
    while not stop.is_set():
        try:
            tick(root, emit=emit)
        except Exception as exc:  # noqa: BLE001
            emit("WATCH_ERROR", error=f"{type(exc).__name__}: {str(exc)[:160]}")
        stop.wait(check_every)
