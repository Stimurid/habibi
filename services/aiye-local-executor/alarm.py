"""One alarm lamp for the hub panel (owner 2026-11-26): «Ц» when any check below fires, «ЗСЬ» otherwise.

Why: on 2026-11-26 the hub wrote 11-13 TB/day to the system SSD (opencode.db copied to %TEMP% every 2 min), a "repair"
session disabled the AIYE-Executor-Watchdog task for 5.5 h, and the ChatGPT facade Funnel hung for an hour. Nobody saw
any of it on the panel. Proteus: entity.aorus 775bb0317213 / 8686e901ef0e / 7b869fe5dc5d, entity.service.aiye_local_executor
faf14ce2d493 / d5e0ef26680e / 815841244732.

Shape: a background sampler (started by the dashboard server, never by tests or snapshots) measures the costly things every
minute (one hidden PowerShell call, `tailscale funnel status`, the facade's /health) and SMART + the %TEMP% size every 30 min;
`view(root)` reads only the supervisor heartbeat and the last sample, so the panel's 5-s snapshot stays cheap. `evaluate()`
is a pure function of a measurement dict: the unit tests drive it directly. The only file written is alarm-state.json
(SMART history, facade start time): a few KB every 30 min.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Every threshold in one place. Change a number here, not in the code below.
T: dict[str, Any] = {
    # 1. local NVMe drives (C: physical disk 0, D: physical disk 1)
    "disk_write_mb_s": 35.0,            # average write over the last hour; 35 MB/s ~ 3 TB/day (norm ~1 TB/day, incident 11-13 TB/day)
    "disk_window_s": 3600,              # averaging window
    "disk_min_span_s": 600,             # judge only once at least 10 min of samples exist (fresh hub start)
    "smart_tb_per_day": 3.0,            # SMART Data Units Written over the last >= 20 h, TB/day (survives hub restarts)
    "smart_pct_used_per_day": 0.2,      # Percentage Used growth, p.p./day; SMART reports whole percents, so one step is discounted
    "smart_min_span_h": 20,             # rates need at least this much SMART history
    "smart_spare_min_pct": 100,         # Available Spare below this = the drive has started using spare blocks
    "smart_media_errors_max": 0,        # Media and Data Integrity Errors above this
    # 2. supervisor heartbeat (supervisor.json)
    "supervisor_stale_s": 60,
    # 3. scheduled tasks that must never be left disabled
    "tasks_enabled": ("AIYE-Executor-Watchdog", "AIYE-Remote-MCP"),
    # 4. ChatGPT facade (mcp_remote.py on :8766 behind tailscale Funnel)
    "facade_health_url": "http://127.0.0.1:8766/health",
    "facade_funnel_target": "127.0.0.1:8766",
    "facade_restart_hold_s": 1800,      # the hub never restarts the facade itself: a new start time stays red this long
    # 5. mass interruptions
    "mass_fail_count": 3,               # this many INTERRUPTED/FAILED jobs ...
    "mass_fail_window_s": 600,          # ... within this window
    "mass_fail_states": ("INTERRUPTED", "FAILED"),
    # 6. runtime root must stay a real folder (a junction/symlink there once pointed the hub at another tree)
    "runtime_root": r"C:\AI\llm\aiye-executor",
    # 7. space
    "c_free_gb_min": 50.0,
    "d_free_gb_min": 100.0,
    "temp_gb_max": 20.0,
    # 8. process / memory pressure
    "procs_max": 400,                   # python + pythonw + node. Was 150, an agent number without owner words (219 were normal on 2026-12-25 and the lamp stood red); a real leak shows in free commit memory, this is only a far tripwire
    "commit_free_gb_min": 4.0,          # free commit (Win32_OperatingSystem.FreeVirtualMemory)
    # cadence of the sampler
    "fast_every_s": 60,
    "slow_every_s": 86400,              # SMART: once a day (owner 2026-12-26; a drive wears over days, rates need >= 20 h of history anyway)
    "temp_every_s": 86400,              # %TEMP% size: at most one walk a day (owner 2026-12-24), last value kept in alarm-state.json
    "temp_check_s": 3600,               # how often the temp thread checks whether a day has passed
    "temp_red_check_s": 60,             # while the %TEMP% lamp is on: look at free disk space (one cheap call) this often ...
    "temp_freed_gb": 1.0,               # ... and walk again out of schedule once this much was freed since the last walk ...
    "temp_settled_gb": 0.2,             # ... and the cleanup has stopped freeing (less than this since the previous look)
    "temp_red_every_s": 1800,           # out-of-schedule walks are at least this far apart
    "stale_sample_s": 300,              # a sample older than this is reported as "measurement stale", itself a reason
}

# Verified on AORUS 2026-12-10: C: = disk 0 = /dev/sda, D: = disk 1 = /dev/sdb.
# Keeping this small map explicit makes the panel fail legibly if the machine layout changes.
DRIVES: dict[str, dict[str, Any]] = {
    "C": {"disk_number": 0, "smart_device": "/dev/sda", "free_gb_min": "c_free_gb_min"},
    "D": {"disk_number": 1, "smart_device": "/dev/sdb", "free_gb_min": "d_free_gb_min"},
}

SMARTCTL = r"C:\Program Files\smartmontools\bin\smartctl.exe"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
SMART_UNIT_BYTES = 512_000            # NVMe "Data Units": 1000 x 512 bytes

_PS = r"""
$ErrorActionPreference='SilentlyContinue'
$disk=@{}
foreach($n in @(%DISK_NUMBERS%)){
  $d=Get-CimInstance Win32_PerfRawData_PerfDisk_PhysicalDisk | Where-Object { $_.Name -like "$n *" } | Select-Object -First 1
  if($d){$disk[[string]$n]=[ordered]@{bytes=[double]$d.DiskWriteBytesPersec; ts=[double]$d.Timestamp_Sys100NS; freq=[double]$d.Frequency_Sys100NS}}
}
$t=@{}; foreach($n in @(%TASKS%)){ $x=Get-ScheduledTask -TaskName $n; $t[$n]= if($x){ [string]$x.State } else { 'Missing' } }
$link=(Get-Item -LiteralPath '%ROOT%' -Force).LinkType
$procs=@(Get-Process -Name python,pythonw,node).Count
$os=Get-CimInstance Win32_OperatingSystem
$fac=@(Get-CimInstance Win32_Process -Filter "Name like 'python%'" | Where-Object { $_.CommandLine -match 'mcp_remote\.py' } | ForEach-Object { $_.CreationDate.ToUniversalTime().ToString('o') }) | Sort-Object | Select-Object -First 1
[pscustomobject]@{disks=$disk;
  tasks=$t; link=[string]$link; procs=$procs; commit_free_kb=[double]$os.FreeVirtualMemory; facade_started=$fac} | ConvertTo-Json -Compress -Depth 3
"""


def _utc(value: str | None) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt and dt.tzinfo else (dt.replace(tzinfo=timezone.utc) if dt else None)


# ---------------------------------------------------------------- pure logic (unit-tested)

def disk_rate_mb_s(samples: list[tuple[float, float]], window_s: float = T["disk_window_s"]) -> tuple[float | None, float]:
    """(average MB/s, span seconds) from (seconds, cumulative bytes) samples, over at most the last ``window_s``."""
    if len(samples) < 2:
        return None, 0.0
    last_t, last_b = samples[-1]
    first = next(((t, b) for t, b in samples if last_t - t <= window_s), samples[-1])
    span = last_t - first[0]
    if span <= 0 or last_b < first[1]:
        return None, span
    return (last_b - first[1]) / span / 1e6, span


def smart_rates(history: list[dict[str, Any]], now: datetime, min_span_h: float = T["smart_min_span_h"]) -> dict[str, Any]:
    """TB/day written and p.p./day of Percentage Used, over the longest SMART history span (>= min_span_h)."""
    pts = [(at, h) for h in history if (at := _utc(h.get("at")))]
    if len(pts) < 2:
        return {}
    pts.sort(key=lambda p: p[0])
    (t0, h0), (t1, h1) = pts[0], pts[-1]
    days = (t1 - t0).total_seconds() / 86400
    if days * 24 < min_span_h:
        return {"span_h": round(days * 24, 1)}
    out: dict[str, Any] = {"span_h": round(days * 24, 1)}
    if h0.get("duw") is not None and h1.get("duw") is not None:
        out["tb_per_day"] = (h1["duw"] - h0["duw"]) * SMART_UNIT_BYTES / 1e12 / days
    if h0.get("pct_used") is not None and h1.get("pct_used") is not None:
        delta = h1["pct_used"] - h0["pct_used"]
        out["pct_delta"] = delta
        out["pct_per_day"] = max(0, delta - 1) / days    # whole-percent quantisation: one step is free
    return out


def evaluate(m: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """{ok, reasons:[{code, text}]} from one measurement dict. Missing measurements are not alarms, a stale sampler is."""
    now = now or datetime.now(timezone.utc)
    r: list[dict[str, str]] = []

    def add(code: str, text: str, do: str = "") -> None:   # text: what happened; do: what the owner should do (plain words)
        r.append({"code": code, "text": text, "do": do})

    # 1. disks. Legacy C-only fields stay accepted so old snapshots/tests remain readable.
    rates = m.get("disk_rates") if isinstance(m.get("disk_rates"), dict) else {
        "C": {"mb_s": m.get("disk_mb_s"), "span_s": m.get("disk_span_s") or 0}}
    smarts = m.get("smart_by_drive") if isinstance(m.get("smart_by_drive"), dict) else {"C": m.get("smart") or {}}
    smart_rate_map = m.get("smart_rates_by_drive") if isinstance(m.get("smart_rates_by_drive"), dict) else {"C": m.get("smart_rates") or {}}
    free_map = m.get("free_gb") if isinstance(m.get("free_gb"), dict) else {"C": m.get("c_free_gb")}
    for letter in DRIVES:
        suffix = "" if letter == "C" else letter.lower() + "_"
        rate_rec = rates.get(letter) or {}
        rate, span = rate_rec.get("mb_s"), rate_rec.get("span_s") or 0
        if rate is not None and span >= T["disk_min_span_s"] and rate > T["disk_write_mb_s"]:
            add(suffix + "disk_write", f"Диск {letter}: что-то без остановки пишет: {rate:.0f} МБ/с уже {span / 60:.0f} мин (≈{rate * 86400 / 1e6:.1f} ТБ/сут). Диск изнашивается.", "Напиши агенту: «найди, кто пишет на диск, и останови».")
        s = smarts.get(letter) or {}
        if s:
            if (s.get("crit") or 0) != 0:
                add(suffix + "smart_critical", f"Диск {letter}: сообщает о критической неисправности (код 0x{int(s['crit']):02x}).", "Сегодня же скопируй важное с этого диска: он может отказать.")
            if s.get("media_err") is not None and s["media_err"] > T["smart_media_errors_max"]:
                add(suffix + "smart_media", f"Диск {letter}: появились ошибки данных ({s['media_err']}).", "Сегодня же скопируй важное с этого диска: он начал портиться.")
            if s.get("spare") is not None and s["spare"] < T["smart_spare_min_pct"]:
                add(suffix + "smart_spare", f"Диск {letter}: начал тратить запасные ячейки, осталось {s['spare']}%.", "Проверь, что важное с диска есть в копии. Диск пора планировать на замену.")
        sr = smart_rate_map.get(letter) or {}
        if sr.get("tb_per_day") is not None and sr["tb_per_day"] > T["smart_tb_per_day"]:
            add(suffix + "smart_write", f"Диск {letter}: за {sr['span_h']:.0f} ч на него записывали по {sr['tb_per_day']:.1f} ТБ в сутки. Диск изнашивается.", "Напиши агенту: «найди, кто пишет на диск, и останови».")
        if sr.get("pct_per_day") is not None and sr["pct_per_day"] > T["smart_pct_used_per_day"]:
            add(suffix + "smart_wear", f"Диск {letter}: быстро изнашивается, +{sr['pct_delta']}% ресурса за {sr['span_h']:.0f} ч (всего израсходовано {s.get('pct_used', '?')}%).", "Напиши агенту: «найди, кто пишет на диск, и останови».")
    # 2. supervisor
    sup = m.get("supervisor") or {}
    if sup:
        upd = _utc(sup.get("updated_at"))
        age = (now - upd).total_seconds() if upd else None
        if sup.get("status") != "RUNNING":
            add("supervisor", f"Хаб не работает (состояние {sup.get('status') or 'неизвестно'}): задачи агентам не выполняются.", "Напиши агенту: «разберись с тревогой на панели».")
        elif age is None or age > T["supervisor_stale_s"]:
            add("supervisor_stale", f"Хаб завис: молчит {'?' if age is None else int(age)} с. Задачи агентам могут не выполняться.", "Подожди пару минут. Если не прошло, напиши агенту: «перезапусти хаб».")
    # 3. tasks
    for name, state in (m.get("tasks") or {}).items():
        if state in ("Disabled", "Missing"):
            add("task_" + name, f"Выключен автозапуск {name}: после сбоя он сам не поднимется.", "Напиши агенту: «разберись с тревогой на панели».")
    # 4. facade
    if m.get("facade_health") is not None and m["facade_health"] != 200:
        add("facade_health", f"Вход в хаб из ChatGPT не отвечает (ответ: {m['facade_health'] or 'нет'}).", "Напиши агенту: «разберись с тревогой на панели».")
    if m.get("funnel_ok") is False:
        add("facade_funnel", "ChatGPT не может достучаться до хаба снаружи: нет канала Tailscale.", "Напиши агенту: «разберись с тревогой на панели».")
    ch = _utc(m.get("facade_restarted_at"))
    if ch and (now - ch).total_seconds() < T["facade_restart_hold_s"]:
        add("facade_restart", f"Вход из ChatGPT перезапустил кто-то помимо хаба в {ch.astimezone().strftime('%H:%M')}.", "Делать ничего не нужно.")
    if m.get("facade_running") is False:
        add("facade_down", "Вход в хаб из ChatGPT выключен.", "Напиши агенту: «разберись с тревогой на панели».")
    # 5. mass interruptions
    bad = m.get("recent_bad") or []
    if len(bad) >= T["mass_fail_count"]:
        why = m.get("recent_bad_why") or {}
        causes: dict[str, int] = {}
        for j in bad:
            if why.get(j):
                causes[why[j]] = causes.get(why[j], 0) + 1
        cause = "; причины: " + ", ".join(f"{c} ×{n}" for c, n in sorted(causes.items(), key=lambda kv: -kv[1])[:3]) if causes else ""
        add("mass_fail", f"Сразу {len(bad)} задач агентов оборвались за {T['mass_fail_window_s'] // 60} мин: " + ", ".join(bad[:5]) + cause, "Напиши агенту: «разбери, почему оборвались задачи».")
    # 6. junction
    if m.get("root_link"):
        add("root_link", f"Рабочую папку хаба подменили ссылкой: {T['runtime_root']} ведёт в {m['root_link']}.", "Напиши агенту: «разберись с тревогой на панели».")
    # 7. space
    for letter, cfg in DRIVES.items():
        value, threshold = free_map.get(letter), T[cfg["free_gb_min"]]
        if value is not None and value < threshold:
            add(("c_free" if letter == "C" else letter.lower() + "_free"),
                f"Мало места на диске {letter}: свободно {value:.0f} ГБ, тревога ниже {threshold:.0f}.", "Напиши агенту: «освободи место на диске».")
    if m.get("temp_gb") is not None and m["temp_gb"] > T["temp_gb_max"]:
        add("temp_size", f"Временные файлы разрослись: {m['temp_gb']:.0f} ГБ.", "Напиши агенту: «почисти временные файлы».")
    # 8. pressure
    if m.get("procs") is not None and m["procs"] > T["procs_max"]:
        add("procs", f"Запущено много программ агентов: {m['procs']} (обычно меньше {T['procs_max']}).", "Делать ничего не нужно. Если компьютер тормозит, напиши агенту: «найди зависшие процессы».")
    if m.get("commit_free_gb") is not None and m["commit_free_gb"] < T["commit_free_gb_min"]:
        add("commit", f"Заканчивается память: осталось {m['commit_free_gb']:.1f} ГБ.", "Делать ничего не нужно, хаб сам запускает меньше задач. Если что-то вылетает, закрой лишние вкладки Chrome.")
    # the lamp must not stay green because the sampler died
    at = _utc(m.get("sampled_at"))
    started_at = _utc(m.get("sampler_started_at"))
    stale = at and (now - at).total_seconds() > T["stale_sample_s"]
    never_started = not at and started_at and (now - started_at).total_seconds() > T["stale_sample_s"]
    if m.get("sampler_started") and (stale or never_started):
        add("sampler_stale", "Панель не проверяет компьютер: замеры " + ("ни разу не пришли" if not at else f"не обновлялись {int((now - at).total_seconds() // 60)} мин") + ". Показаниям ниже верить нельзя.", "Напиши агенту: «разберись с тревогой на панели».")
    return {"ok": not r, "reasons": r}


def parse_smart(text: str) -> dict[str, Any]:
    """Fields of `smartctl -A` for an NVMe drive; digits only (the Windows build prints locale group separators)."""
    def num(label: str) -> int | None:
        mt = re.search(rf"^{re.escape(label)}:\s*([^\[\r\n]+)", text, re.M)
        if not mt:
            return None
        raw = mt.group(1).strip()
        if raw.lower().startswith("0x"):
            return int(raw.split()[0], 16)
        digits = re.sub(r"\D", "", raw)
        return int(digits) if digits else None
    return {"crit": num("Critical Warning"), "spare": num("Available Spare"), "pct_used": num("Percentage Used"),
            "duw": num("Data Units Written"), "media_err": num("Media and Data Integrity Errors")}


def recent_bad_jobs(jobs_dir: Path, now: datetime, window_s: float = T["mass_fail_window_s"]) -> list[str]:
    """Job ids that went INTERRUPTED/FAILED within the window (status.json mtime pre-filter, then its updated_at)."""
    out, edge = [], now.timestamp() - window_s
    for st in jobs_dir.glob("jx-*/status.json"):
        try:
            if st.stat().st_mtime < edge:
                continue
            rec = json.loads(st.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        at = _utc(rec.get("updated_at"))
        if rec.get("state") in T["mass_fail_states"] and (at is None or at.timestamp() >= edge):
            out.append(str(rec.get("job_id") or st.parent.name))
    return sorted(out)


def bad_job_why(jobs_dir: Path, job_ids: list[str]) -> dict[str, str]:
    """One short cause per failed job (agent + the reason the hub wrote in status.json), so the lamp says WHY, not just how many."""
    out: dict[str, str] = {}
    for j in job_ids[:20]:
        try:
            rec = json.loads((jobs_dir / j / "status.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        reason = re.sub(r"\s+", " ", str(rec.get("reason") or "")).strip()
        if not reason:
            try:
                rc = json.loads((jobs_dir / j / "receipt.json").read_text(encoding="utf-8-sig"))
                reason = str((rc.get("diagnosis") or {}).get("class") or "")
            except (OSError, ValueError):
                pass
        if reason:
            out[j] = f"{rec.get('agent') or '?'}: {reason[:50]}"
    return out


# ---------------------------------------------------------------- sampler (live only)

_M: dict[str, Any] = {}
_DISKS: dict[str, deque[tuple[float, float]]] = {letter: deque(maxlen=90) for letter in DRIVES}
_lock = threading.Lock()
_started = threading.Event()
_started_at: datetime | None = None


def _run(cmd: list[str], timeout: float) -> str:
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=NO_WINDOW, check=False)
        return p.stdout.decode("utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""


def _state_path(root: Path) -> Path:
    return root / "alarm-state.json"


def _load_state(root: Path) -> dict[str, Any]:
    try:
        return json.loads(_state_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


_state_lock = threading.Lock()


def _save_state(root: Path, state: dict[str, Any]) -> None:
    with _state_lock:   # both sampler threads share one state dict and one file
        tmp = _state_path(root).with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, _state_path(root))


def _dir_size(path: Path, cache: dict[str, tuple[int, int, list[str]]] | None = None) -> int:
    """Total size of the files under `path`. With `cache` ({dir: (mtime_ns, size of its own files, subdirs)}) a directory whose mtime did not
    change is not listed again (2026-12-02: %TEMP% had ~112k top-level entries and the walk took minutes of a core every round). A file that
    grows in place does not touch its directory's mtime: a cache must be dropped now and then (the sampler walks without one, once a day, see _temp_round)."""
    total, stack, fresh = 0, [str(path)], {}
    while stack:
        d = stack.pop()
        mtime = None
        if cache is not None:
            try:
                mtime = os.stat(d).st_mtime_ns
            except OSError:
                continue
            hit = cache.get(d)
            if hit is not None and hit[0] == mtime:
                fresh[d] = hit
                total += hit[1]
                stack.extend(hit[2])
                continue
        own, subs = 0, []
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            subs.append(e.path)
                        else:
                            own += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
        if mtime is not None:
            fresh[d] = (mtime, own, subs)
        total += own
        stack.extend(subs)
    if cache is not None:
        cache.clear()                  # directories gone from the tree drop out
        cache.update(fresh)
    return total


def _last_temp(state: dict[str, Any]) -> dict[str, Any]:
    """The last %TEMP% size kept in alarm-state.json, so a restarted supervisor shows it at once instead of walking."""
    t = state.get("temp") if isinstance(state.get("temp"), dict) else {}
    if isinstance(t.get("gb"), (int, float)) and t.get("at"):
        return {"temp_gb": float(t["gb"]), "temp_gb_at": str(t["at"])}
    return {}


def _background_priority() -> None:
    """Lowest CPU and I/O priority for the calling thread (Windows THREAD_MODE_BACKGROUND_BEGIN); no-op elsewhere."""
    if os.name != "nt":
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        k32.SetThreadPriority(k32.GetCurrentThread(), 0x00010000)
    except Exception:  # noqa: BLE001 - a normal-priority walk is still correct
        pass


def _temp_freed(state: dict[str, Any], age_s: float, free_gb: float | None, prev_free_gb: float | None) -> bool:
    """True when a red %TEMP% value is worth measuring before its daily turn: a cleanup freed disk space and has finished (2026-12-24: the
    owner cleaned 7.5 GB and the lamp would have stayed on until the next day). Keeps the lowest free space seen since the walk in `state`."""
    t = state["temp"]
    if t["gb"] <= T["temp_gb_max"] or free_gb is None:
        return False
    if "free_gb" not in t:             # saved before free space was recorded: nothing to compare with, measure once
        return True
    low = t["free_gb"] = free_gb if t["free_gb"] is None else min(t["free_gb"], free_gb)
    return (age_s >= T["temp_red_every_s"] and free_gb - low >= T["temp_freed_gb"]
            and prev_free_gb is not None and free_gb - prev_free_gb < T["temp_settled_gb"])


def _temp_round(root: Path, state: dict[str, Any], path: Path, now: datetime | None = None,
                free_gb: float | None = None, prev_free_gb: float | None = None) -> dict[str, Any]:
    """%TEMP% size at most once per T["temp_every_s"] (2026-12-24: a cold walk of ~700k directories after every supervisor restart burned a
    full core for minutes, twice that morning). A younger saved value is returned as is, unless a cleanup made a red one
    out of date (_temp_freed); otherwise one walk, saved with its time and the free disk space at its start."""
    now = now or datetime.now(timezone.utc)
    last = _last_temp(state)
    at = _utc(last.get("temp_gb_at")) if last else None
    if at:
        age = (now - at).total_seconds()
        if age < T["temp_every_s"] and not _temp_freed(state, age, free_gb, prev_free_gb):
            return last
    gb = _dir_size(path) / 1e9
    state["temp"] = {"gb": gb, "at": now.isoformat(), "free_gb": free_gb}
    _save_state(root, state)
    return {"temp_gb": gb, "temp_gb_at": now.isoformat()}


def _temp_loop(root: Path, state: dict[str, Any]) -> None:
    _background_priority()
    path = Path(os.environ.get("TEMP") or r"C:\Windows\Temp")
    prev = None
    while True:
        try:
            free = shutil.disk_usage(path).free / 1e9
        except OSError:
            free = None
        try:
            m = _temp_round(root, state, path, free_gb=free, prev_free_gb=prev)
            with _lock:
                _M.update(m)
        except Exception:  # noqa: BLE001 - the panel keeps the last value with its age
            pass
        prev = free
        red = _last_temp(state).get("temp_gb", 0) > T["temp_gb_max"]
        time.sleep(T["temp_red_check_s"] if red else T["temp_check_s"])


def _fast(root: Path, state: dict[str, Any]) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    ps = (_PS.replace("%TASKS%", ",".join(f"'{t}'" for t in T["tasks_enabled"]))
          .replace("%DISK_NUMBERS%", ",".join(str(v["disk_number"]) for v in DRIVES.values()))
          .replace("%ROOT%", T["runtime_root"]))
    raw = _run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps], 60)
    m: dict[str, Any] = {}
    try:
        j = json.loads(raw.strip().splitlines()[-1]) if raw.strip() else {}
    except (ValueError, IndexError):
        j = {}
    rates: dict[str, dict[str, float | None]] = {}
    for letter, cfg in DRIVES.items():
        d = (j.get("disks") or {}).get(str(cfg["disk_number"])) or {}
        if d.get("bytes") is not None and d.get("freq"):
            _DISKS[letter].append((d["ts"] / d["freq"], d["bytes"]))
            rate, span = disk_rate_mb_s(list(_DISKS[letter]))
            rates[letter] = {"mb_s": rate, "span_s": span, "disk_number": cfg["disk_number"]}
    if rates:
        m["disk_rates"] = rates
        if "C" in rates:  # compatibility for existing snapshots and clients
            m["disk_mb_s"], m["disk_span_s"] = rates["C"]["mb_s"], rates["C"]["span_s"]
    if isinstance(j.get("tasks"), dict):
        m["tasks"] = j["tasks"]
    if "link" in j:
        m["root_link"] = j.get("link") or ""
    if j.get("procs") is not None:
        m["procs"] = int(j["procs"])
    if j.get("commit_free_kb"):
        m["commit_free_gb"] = j["commit_free_kb"] / 1024 / 1024
    fac = j.get("facade_started") if j else None
    if j:
        m["facade_running"] = bool(fac)
        prev = (state.get("facade") or {}).get("started")
        if fac and fac != prev:
            state["facade"] = {"started": fac, "changed_at": now.isoformat() if prev else None}
            _save_state(root, state)
        m["facade_restarted_at"] = (state.get("facade") or {}).get("changed_at")
    try:
        with urllib.request.urlopen(T["facade_health_url"], timeout=5) as resp:
            m["facade_health"] = resp.status
    except Exception as exc:  # noqa: BLE001 - an HTTPError carries the code, anything else is "no answer"
        m["facade_health"] = getattr(exc, "code", 0) or 0
    fun = _run(["tailscale", "funnel", "status"], 15)
    if fun:
        m["funnel_ok"] = "Funnel on" in fun and T["facade_funnel_target"] in fun
    m["recent_bad"] = recent_bad_jobs(root / "jobs", now)
    m["recent_bad_why"] = bad_job_why(root / "jobs", m["recent_bad"])
    free: dict[str, float] = {}
    for letter in DRIVES:
        try:
            free[letter] = shutil.disk_usage(letter + ":\\").free / 1e9
        except OSError:
            pass
    m["free_gb"] = free
    m["c_free_gb"] = free.get("C")
    m["sampled_at"] = now.isoformat()
    return m


def _slow(root: Path, state: dict[str, Any]) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    m: dict[str, Any] = {}
    # SMART comes first: a cold %TEMP% walk can take minutes and must not hide drive health after a restart.
    if Path(SMARTCTL).is_file():
        smarts, rates = {}, {}
        state_by_drive = state.setdefault("smart_by_drive", {})
        for letter, cfg in DRIVES.items():
            s = parse_smart(_run([SMARTCTL, "-A", cfg["smart_device"]], 30))
            if s.get("duw") is None:
                continue
            smarts[letter] = s
            source = state_by_drive.get(letter, state.get("smart", []) if letter == "C" else [])
            hist = [h for h in source if (at := _utc(h.get("at"))) and now - at < timedelta(days=8)]
            # one point per hour is enough for daily rates: replace the last point when it is younger than an hour
            if hist and (now - _utc(hist[-1]["at"])).total_seconds() < 3600 and len(hist) > 1:
                hist[-1] = {"at": now.isoformat(), **s}
            else:
                hist.append({"at": now.isoformat(), **s})
            state_by_drive[letter] = hist
            rates[letter] = smart_rates(hist, now)
        if smarts:
            state["smart_by_drive"] = state_by_drive
            state["smart"] = state_by_drive.get("C", state.get("smart", []))  # old readers
            _save_state(root, state)
            m["smart_by_drive"], m["smart_rates_by_drive"] = smarts, rates
            if "C" in smarts:
                m["smart"], m["smart_rates"] = smarts["C"], rates.get("C", {})
    return m                       # %TEMP% size: its own daily background thread (_temp_loop)


def _loop(root: Path, state: dict[str, Any], part: Any, every: float) -> None:
    while True:
        try:
            m = part(root, state)
            with _lock:
                _M.update(m)
        except Exception:  # noqa: BLE001 - a failed round shows up as "sampler_stale", it never ends the loop
            pass
        time.sleep(every)


def start(root: Path) -> None:
    """Start the sampler once per process (called by the dashboard server). Two threads: the %TEMP% walk alone took
    ~5 min on 2026-11-26, it must not hold up the one-minute checks."""
    global _started_at
    if _started.is_set():
        return
    _started.set()
    _started_at = datetime.now(timezone.utc)
    state = _load_state(root)   # shared: the fast part owns "facade", the slow part owns "smart", the temp part owns "temp"
    with _lock:
        _M.update(_last_temp(state))   # the last %TEMP% size is on the panel at once, no walk after a restart
    threading.Thread(target=_loop, args=(root, state, _fast, T["fast_every_s"]), name="alarm-sampler", daemon=True).start()
    threading.Thread(target=_loop, args=(root, state, _slow, T["slow_every_s"]), name="alarm-sampler-slow", daemon=True).start()
    threading.Thread(target=_temp_loop, args=(root, state), name="alarm-temp-size", daemon=True).start()


def view(root: Path) -> dict[str, Any]:
    """The panel's block: cheap (one small file read plus the last sample)."""
    try:
        with _lock:
            m = dict(_M)
        m["sampler_started"] = _started.is_set()
        m["sampler_started_at"] = _started_at.isoformat() if _started_at else None
        try:
            m["supervisor"] = json.loads((root / "supervisor.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            m["supervisor"] = {"status": None}
        out = evaluate(m)
        out["measured"] = {k: m.get(k) for k in ("sampled_at", "disk_rates", "free_gb", "smart_by_drive", "smart_rates_by_drive",
                                                        "disk_mb_s", "disk_span_s", "c_free_gb", "temp_gb", "temp_gb_at", "procs",
                                                        "commit_free_gb", "facade_health", "funnel_ok", "smart", "smart_rates")}
        out["thresholds"] = {k: v for k, v in T.items() if isinstance(v, (int, float))}
        return out
    except Exception as exc:  # noqa: BLE001 - the panel must not break because of the lamp
        return {"ok": False, "reasons": [{"code": "alarm_error", "text": f"проверка аварии упала: {str(exc)[:120]}"}]}
