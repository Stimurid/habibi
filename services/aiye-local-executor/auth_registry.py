"""Registry of the owner's logins, sessions and tokens that the hub depends on (owner request 2026-12-14).

Why: the Telegram session on AORUS was logged out on 2026-11-25 and nobody noticed until a chat had to be read; Indago learns about a lost
Academia login in the middle of a research run. The hub now CHECKS each login by itself, on a schedule, and shows the broken ones on the panel.
The owner is not the one who re-checks.

Every probe is read-only and never returns a secret: it answers ok / broken / unknown plus a short human sentence.
State lives only in the runtime folder: <root>/auth_registry.json (never in git). `tick(root)` is called from the supervisor loop; it starts due probes
in a background thread so dispatch is never blocked. `view(root)` is what /data.json carries as `auth_registry`.
Item in the view: {id, name, status (ok|broken|unknown), detail, checked_at, ok_at, broken_since, period_s, stale, restore, probe (bool)}.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

FILE = "auth_registry.json"
STALE_FACTOR = 3  # a result older than 3 periods means the checker itself went quiet
H = 3600
PY = sys.executable or "python"
_lock = threading.Lock()
_running = threading.Event()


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


def _cli(cmd: list[str], timeout: int = 40) -> tuple[int, str]:
    exe = shutil.which(cmd[0])  # Windows shims (codex.cmd) are not found by a bare name
    if exe:
        cmd = [exe, *cmd[1:]]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except FileNotFoundError:
        return 127, "программа не найдена"
    except subprocess.TimeoutExpired:
        return 124, "проверка не уложилась во время"


# ---- probes: each returns (status, detail) ---------------------------------------------------------------------------------------------

_TG_SCRIPT = r"""
import asyncio, json, os, shutil, sys, tempfile
from telethon import TelegramClient
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
tmp = tempfile.mkdtemp(prefix="tgauth")
try:
    shutil.copyfile(cfg["session"], os.path.join(tmp, "s.session"))
    async def main():
        c = TelegramClient(os.path.join(tmp, "s"), int(cfg["api_id"]), cfg["api_hash"])
        await c.connect()
        try:
            if await c.is_user_authorized():
                print("AUTH=True"); return
        finally:
            await c.disconnect()
        # the file session is dead: the hub's Telegram tools fall back to the owner's Downloads login (tg_intake._client_from_desktop)
        sys.path.append(os.environ.get("TG_TDATA_LIB", r"C:\projects\zeitgeist\.runtime\telegram"))
        try:
            from pathlib import Path
            from opentele2.api import API, UseCurrentSession
            from opentele2.td import TDesktop
            from telethon.sessions import MemorySession
            accs = TDesktop(str(Path(os.environ["APPDATA"]) / "Downloads" / "tdata")).accounts
            d = await accs[0].ToTelethon(MemorySession(), UseCurrentSession, api=API.TelegramDesktop) if len(accs) == 1 else None
            if d is not None:
                await asyncio.wait_for(d.connect(), 40)
                try:
                    print("AUTH=" + ("DESKTOP" if await d.is_user_authorized() else "False"))
                finally:
                    await d.disconnect()
                return
        except Exception as exc:
            print("DESKTOP_ERR=" + type(exc).__name__)
        print("AUTH=False")
    asyncio.run(main())
finally:
    shutil.rmtree(tmp, ignore_errors=True)
"""


def probe_telegram() -> tuple[str, str]:
    cfg = Path(r"D:\library\tools\tg\client.json")
    if not cfg.exists():
        return "unknown", "нет client.json с ключами Telegram"
    with tempfile.TemporaryDirectory() as d:
        script = Path(d) / "chk.py"
        script.write_text(_TG_SCRIPT, encoding="utf-8")
        rc, out = _cli([PY, "-I", str(script), str(cfg)], 60)
    if "AUTH=True" in out:
        return "ok", "сессия Telegram на AORUS жива"
    if "AUTH=DESKTOP" in out:
        return "ok", "Telegram: файловая сессия мертва, хаб берёт вход из Downloads на AORUS (он должен оставаться залогинен)"
    if "AUTH=False" in out:
        return "broken", "Telegram на AORUS разлогинен (и файловая сессия, и Downloads): чаты и голосовые не читаются"
    return "unknown", "проверка Telegram не дала ответа (сеть или Telethon)"


def probe_codex() -> tuple[str, str]:
    rc, out = _cli(["codex", "login", "status"], 30)
    if rc == 127 or rc == 124:
        return "unknown", out.strip()[:120]
    return ("ok", "Codex: вход выполнен") if rc == 0 and "logged in" in out.lower() else ("broken", "Codex: вход слетел")


def probe_github() -> tuple[str, str]:
    rc, out = _cli(["gh", "auth", "status"], 30)
    if rc == 127 or rc == 124:
        return "unknown", out.strip()[:120]
    return ("ok", "GitHub: вход выполнен") if rc == 0 else ("broken", "GitHub: токен не принят")


def probe_claude() -> tuple[str, str]:
    rc, out = _cli(["claude", "auth", "status"], 30)
    if rc == 127 or rc == 124:
        return "unknown", out.strip()[:120]
    try:
        logged = bool(json.loads(out[out.index("{"):out.rindex("}") + 1]).get("loggedIn"))
    except (ValueError, json.JSONDecodeError):
        return "unknown", "Claude: ответ не разобран"
    return ("ok", "Claude: вход выполнен") if logged else ("broken", "Claude: вход слетел, всё остановится")


def probe_academia(log: Path = Path(r"C:\AI\llm\indago-browser\keepalive.log")) -> tuple[str, str]:
    """Indago itself checks Academia in the owner's Chrome every 6 h and writes one line per run; the hub reads that, it does not repeat the model run."""
    try:
        lines = [x for x in log.read_text(encoding="utf-8", errors="replace").splitlines() if "provider=academia" in x]
    except OSError:
        return "unknown", "журнала проверок Индаго нет"
    if not lines:
        return "unknown", "Индаго ещё не проверял Academia"
    m = re.match(r"(\S+)\s+provider=academia status=(\w+)", lines[-1])
    if not m:
        return "unknown", "последняя строка журнала Индаго не разобрана"
    when, status = _parse(m.group(1)), m.group(2)
    age = (_now() - when).total_seconds() / H if when else None
    if age is not None and age > 13:
        return "unknown", f"Индаго не проверял Academia {age:.0f} ч (должен раз в 6 ч)"
    if status == "AUTH_OK":
        return "ok", "Academia: вход в Chrome владельца жив"
    if status == "AUTH_REQUIRED":
        return "broken", "Academia: вход слетел, исследование Индаго упрётся в это"
    return "unknown", "Academia: сайт не ответил, вход не определён"


# Source lanes Indago hunts through (indago_port/senses/exact_work.py INSTANCES). They need no login: what can go wrong is that EVERY mirror of
# a lane stops answering (DNS, block, dead domain). Reachable-but-captcha counts as reachable; the lane is broken only when nothing answers.
LANES = {"scihub": ("Sci-Hub", ("https://sci-hub.st", "https://sci-hub.ru", "https://sci-hub.se")),
         "libgen": ("LibGen", ("https://libgen.li", "https://libgen.is", "https://libgen.rs")),
         "flibusta": ("Флибуста", ("https://flibusta.site", "https://flibusta.is"))}


def _http_status(url: str, timeout: float = 12.0) -> int | None:
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:  # noqa: BLE001 - DNS failure, timeout, TLS error: the mirror did not answer
        return None


def probe_lane(lane: str, fetch: Callable[[str], int | None] = _http_status) -> tuple[str, str]:
    label, bases = LANES[lane]
    answered, dead = [], []
    for base in bases:
        code = fetch(base)
        (answered if code is not None and code < 500 else dead).append(base.split("//", 1)[1])
    if answered:
        tail = f"; не отвечают: {', '.join(dead)}" if dead else ""
        return "ok", f"{label}: отвечает {', '.join(answered)}{tail}"
    return "broken", f"{label}: не отвечает ни одно зеркало ({', '.join(dead)}); Индаго не найдёт тексты по этой линии"


def probe_nisaba() -> tuple[str, str]:
    try:
        import nisaba_control
        accounts = nisaba_control.status().get("accounts") or []
    except Exception as exc:  # noqa: BLE001 - a broken status source is "unknown", not "broken login"
        return "unknown", f"состояние Нисабы не прочитано: {type(exc).__name__}"
    bad = [a for a in accounts if (a.get("archive_state") or a.get("state")) in ("BLOCKED_AUTH", "NEEDS_TOKEN")]
    if bad:
        names = ", ".join("Аккаунт A" if a.get("account") == "primary" else "Аккаунт B" for a in bad)
        return "broken", f"Нисаба: нужна авторизация ({names})"
    return ("ok", "Нисаба: обе авторизации живы") if accounts else ("unknown", "Нисаба: аккаунтов в состоянии нет")


# id, name, period_s, restore sentence for the owner, probe function (None = checker not written yet)
PROBES: list[dict[str, Any]] = [
    {"id": "telegram_aorus", "name": "Telegram на AORUS", "period_s": 4 * H, "fn": probe_telegram,
     "restore": "Войти в Downloads на AORUS (хаб берёт вход оттуда); my.telegram.org и QR с публичным ключом не работают"},
    {"id": "nisaba", "name": "Нисаба: Аккаунт A и Аккаунт B", "period_s": 1 * H, "fn": probe_nisaba,
     "restore": "Страница восстановления /nisaba на панели"},
    {"id": "academia", "name": "Academia (Индаго)", "period_s": 3 * H, "fn": probe_academia,
     "restore": "Войти в Academia в своём Chrome; Индаго перепроверит сам"},
    {"id": "claude_cli", "name": "Claude CLI", "period_s": 2 * H, "fn": probe_claude,
     "restore": "claude auth login (только через VPN)"},
    {"id": "codex_cli", "name": "Codex CLI", "period_s": 2 * H, "fn": probe_codex, "restore": "codex login"},
    {"id": "github", "name": "GitHub", "period_s": 2 * H, "fn": probe_github, "restore": "gh auth login"},
    {"id": "lane_scihub", "name": "Sci-Hub (источник Индаго)", "period_s": 2 * H, "fn": lambda: probe_lane("scihub"),
     "restore": "Найти живое зеркало и добавить в INSTANCES (indago_port/senses/exact_work.py)"},
    {"id": "lane_libgen", "name": "LibGen (источник Индаго)", "period_s": 2 * H, "fn": lambda: probe_lane("libgen"),
     "restore": "Найти живое зеркало и добавить в INSTANCES (indago_port/senses/exact_work.py)"},
    {"id": "lane_flibusta", "name": "Флибуста (источник Индаго)", "period_s": 2 * H, "fn": lambda: probe_lane("flibusta"),
     "restore": "Найти живое зеркало и добавить в INSTANCES (indago_port/senses/exact_work.py)"},
    # Logins without a checker yet: listed so they are not forgotten; the registry says so openly instead of staying silent.
    {"id": "ozon", "name": "Озон", "period_s": 6 * H, "fn": None, "restore": "Войти в Озон в браузере"},
    {"id": "google_drive", "name": "Google Диск (OAuth хаба)", "period_s": 6 * H, "fn": None, "restore": "Повторить OAuth drive-fetch"},
    {"id": "yandex_disk", "name": "Яндекс.Диск (токен)", "period_s": 6 * H, "fn": None, "restore": "Обновить токен %USERPROFILE%\\.yadisk"},
    {"id": "phone", "name": "Телефон", "period_s": 6 * H, "fn": None, "restore": "Уточнить у владельца, какой вход имеется в виду"},
]


# ---- state, scheduling, view -----------------------------------------------------------------------------------------------------------

def load(root: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads((Path(root) / FILE).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data.get("items", {}) if isinstance(data, dict) and isinstance(data.get("items"), dict) else {}


def _save(root: Path, items: dict[str, dict[str, Any]]) -> None:
    p = Path(root) / FILE
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"items": items, "saved_at": _iso()}, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def run_due(root: Path, probes: list[dict[str, Any]] | None = None, now: datetime | None = None, force: bool = False) -> list[str]:
    """Run every probe whose last check is older than its period. Returns the ids checked."""
    now = now or _now()
    probes = PROBES if probes is None else probes
    items = load(root)
    done: list[str] = []
    for p in probes:
        fn = p.get("fn")
        if fn is None:
            continue
        old = items.get(p["id"], {})
        last = _parse(old.get("checked_at"))
        if not force and last and (now - last).total_seconds() < p["period_s"]:
            continue
        try:
            status, detail = fn()
        except Exception as exc:  # noqa: BLE001 - a crashing probe is "unknown", never a false "broken"
            status, detail = "unknown", f"проверка упала: {type(exc).__name__}"
        rec = {"status": status, "detail": detail, "checked_at": _iso(now),
               "ok_at": _iso(now) if status == "ok" else old.get("ok_at", ""),
               "broken_since": (old.get("broken_since") or _iso(now)) if status == "broken" else ""}
        items[p["id"]] = rec
        done.append(p["id"])
        _save(root, items)  # after each probe: a slow later probe must not hold back an early answer
    return done


def tick(root: Path) -> list[str]:
    """Supervisor hook: start due probes in a background thread (once at a time) and return at once."""
    if _running.is_set():
        return []
    root = Path(root)
    items = load(root)
    now = _now()
    due = [p["id"] for p in PROBES if p.get("fn") and (not (t := _parse(items.get(p["id"], {}).get("checked_at"))) or (now - t).total_seconds() >= p["period_s"])]
    if not due:
        return []

    def work() -> None:
        _running.set()
        try:
            with _lock:
                run_due(root)
        except Exception:  # noqa: BLE001 - never raise into the supervisor
            pass
        finally:
            _running.clear()

    threading.Thread(target=work, name="auth-registry", daemon=True).start()
    return due


def view(root: Path, probes: list[dict[str, Any]] | None = None, now: datetime | None = None) -> dict[str, Any]:
    now = now or _now()
    probes = PROBES if probes is None else probes
    items = load(root)
    out: list[dict[str, Any]] = []
    for p in probes:
        rec = items.get(p["id"], {})
        has = p.get("fn") is not None
        checked = _parse(rec.get("checked_at"))
        stale = bool(has and checked and (now - checked).total_seconds() > p["period_s"] * STALE_FACTOR)
        status = rec.get("status") or "unknown"
        detail = rec.get("detail") or ("проверка ещё не написана" if not has else "ещё не проверялось")
        if stale and status == "ok":
            status, detail = "unknown", "проверка молчит дольше трёх периодов: " + detail
        out.append({"id": p["id"], "name": p["name"], "status": status, "detail": detail, "checked_at": rec.get("checked_at", ""),
                    "ok_at": rec.get("ok_at", ""), "broken_since": rec.get("broken_since", ""), "period_s": p["period_s"],
                    "stale": stale, "restore": p.get("restore", ""), "probe": has})
    return {"items": out, "broken": [i["id"] for i in out if i["status"] == "broken"],
            "unknown": [i["id"] for i in out if i["status"] == "unknown" and i["probe"]],
            "no_probe": [i["id"] for i in out if not i["probe"]], "generated": _iso(now)}
