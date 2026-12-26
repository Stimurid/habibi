"""Windows widget of the hub: «Задачи» (owner_widget_tasks.py, the start screen since 2026-12-26) and «Нужен человек» (2026-12-24). stdlib tkinter, no install, no new port.

Polls GET http://127.0.0.1:8765/owner_queue.json (owner_queue.py in the supervisor) and shows the cards the hub is waiting on a person for:
logins, captchas, alerts. Always on top, bottom-right of the screen. No sound, no scroll.
Layout (owner 2026-12-25: «the height jumps, no button is ever in the same place»): the expanded window has ONE size in every state. Header, three tabs,
PAGE rows with ‹ › paging, details of the selected row, and a bottom bar of four fixed slots (the main action is always bottom-left; an unavailable
action is greyed, never removed). «Решить» and «Добавить пароль» are modes of the same window. It is all drawn on one Canvas at fixed coordinates.
The widget never solves a captcha; a password typed into the password mode goes straight to Credential Manager in this process (credential_form.py).
«Открыть» only brings the needed window (the Chrome profile of the chat, Downloads) to the front.
«Отдать агенту» (owner_solvers.py) opens Claude / Codex / Cursor / the hub in the card's folder with the problem. Tabs: logins+captchas / bugs / hub signals.
Starts as a small pill (click = expand; ✕ closes; right click = menu); a NEW blocking card opens it once. Start: pythonw owner_widget.py   (autostart: scripts/install-owner-widget.ps1). Pure view model: build_view(), tested in test_owner_widget.py.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from types import SimpleNamespace
from typing import Any

from pathlib import Path

import owner_solvers as _S

import owner_widget_tasks as tasks_model

BASE = os.environ.get("HABIBI_WIDGET_BASE", "http://127.0.0.1:8765")
POLL_S = 15
LINK_LOST_S = 90               # no answer this long = the hub itself is down, not «nobody is waited for»
PAGE = 6
WIDTH, HEIGHT = 440, 600       # the one size of the expanded window, in 96-dpi pixels
SNOOZE_HOURS = 1
TAGS = {"captcha": "капча", "login": "вход", "alert": "хаб", "bug": "баг"}
# tabs (owner 2026-12-25): what it is and where it comes from, in plain words; an unknown kind goes to «Сигналы хаба»
CATS = [("auth", "Входы и капчи", "Где нужен ты, чтобы веб-чат или сервис заработал", ("login", "captcha")),
        ("bug", "Баги", "Жалобы агентов на хаб (инбокс багрепортов)", ("bug",)),
        ("hub", "Сигналы хаба", "Лимиты, паузы, тревоги сторожа", ("alert",))]


def cat_of(kind: Any) -> str:
    return next((k for k, _l, _h, kinds in CATS if kind in kinds), "hub")


def age_text(seconds: int) -> str:
    s = int(seconds or 0)
    if s < 90:
        return "сейчас"
    if s < 5400:
        return f"{round(s / 60)} мин"
    if s < 172800:
        return f"{round(s / 3600)} ч"
    return f"{round(s / 86400)} дн"


def texts(c: dict[str, Any]) -> tuple[str, str, str]:
    """(headline, body, who) of a card in the words shown to the owner: what it is, good or bad, then the facts."""
    kind, do, why = c.get("kind"), str(c.get("do") or ""), str(c.get("why") or "")
    what, verdict = _S.explain(c)
    if kind == "bug":
        return str(c.get("title") or ""), f"{what} {verdict}", str(c.get("source") or "агент")
    if kind == "alert":
        return do.split(". ")[0].rstrip("."), " ".join(x for x in (what, verdict, why) if x), "хаб"
    return do, " ".join(x for x in (what, verdict, why) if x), str(c.get("title") or "")


HINTS = {
    "open_url": "Открыть страницу этого бага в браузере: текст жалобы целиком.",
    "open_window": "Показать окно, где ждут тебя: вход в сервис или капча.",
    "open_panel": "Открыть панель хаба на нужном месте.",
    "solve": "Откроется заказ: готовый текст, кому он уйдёт и куда. Останется нажать «Отправить».",
    "snooze": "Убрать из списка на 1 час; потом карточка вернётся.",
    "snooze24": "Убрать из списка на сутки; потом карточка вернётся.",
    "done": "Ты сделал сам: хаб перепроверит, и если проблема осталась, карточка вернётся.",
    "ignore": "Это не баг или не нужен: закрыть навсегда (баг получит статус «не чиним»).",
}


def slots(c: dict[str, Any]) -> list[dict[str, str]]:
    """The four fixed buttons of a card: [{key, label, hint}], words by what the button DOES (owner 2026-12-26). Pure."""
    kind, otype = c.get("kind"), (c.get("open") or {}).get("type")
    first = {"url": ("open", "Прочитать", "open_url"), "window": ("open", "Открыть окно", "open_window"), "panel": ("open", "Панель хаба", "open_panel")}.get(otype, ("open", "Открыть", "open_panel"))
    last = {"bug": ("ignore", "Игнорировать", "ignore"), "alert": ("snooze24", "Скрыть сутки", "snooze24")}.get(kind, ("done", "Я сделал", "done"))
    return [dict(zip(("key", "label", "hint"), first)), {"key": "solve", "label": "Отдать агенту", "hint": HINTS["solve"]},
            {"key": "snooze", "label": f"Скрыть {SNOOZE_HOURS} ч", "hint": HINTS["snooze"]}, dict(zip(("key", "label", "hint"), last))]


def build_view(queue: dict[str, Any] | None, last_ok: float | None, now: float, last_cards: int = 0, tab: str | None = None,
               page: int = 0, sel: str | None = None) -> dict[str, Any]:
    """What to draw. state: empty | cards | lost. Pure: no Tk, no network."""
    tabs = [{"key": key, "label": label, "hint": hint, "count": 0, "blocking": False} for key, label, hint, _kinds in CATS]
    base = {"tabs": tabs, "tab": tab if tab in [t["key"] for t in tabs] else tabs[0]["key"], "cards": [], "sel": None, "page": 0, "pages": 1,
            "total": 0, "count": 0, "blocking": False, "hint": tabs[0]["hint"]}
    if last_ok is None or now - last_ok >= LINK_LOST_S:
        return {**base, "state": "lost", "title": "Хаб не отвечает", "lost_for_s": int(now - last_ok) if last_ok else None, "last_cards": last_cards}
    queue = queue or {"cards": []}                  # a short blip keeps the last known queue
    cards = list(queue.get("cards") or [])
    if not cards:
        return {**base, "state": "empty", "title": "Хаб: людей не ждёт", "hint": next(t["hint"] for t in tabs if t["key"] == base["tab"])}

    def card(c: dict[str, Any]) -> dict[str, Any]:
        head, body, who = texts(c)
        out = {"id": c["id"], "kind": c.get("kind"), "tag": TAGS.get(c.get("kind"), "хаб"), "title": c.get("title", ""), "age": age_text(c.get("age_s", 0)),
               "do": c.get("do", ""), "why": c.get("why", ""), "source": c.get("source", ""), "blocking": c.get("severity") == "blocks_work",
               "open": c.get("open") or {"type": "none"}, "consent": c.get("consent"), "still": c.get("state") == "still_broken",
               "head": head, "body": body, "who": who, "important": bool(c.get("important"))}
        out["can_solve"] = out["kind"] != "captcha" and not out["consent"]
        return out
    allc = [card(c) for c in cards]
    for t in tabs:
        mine = [c for c in allc if cat_of(c["kind"]) == t["key"]]
        t["count"], t["blocking"] = len(mine), any(c["blocking"] for c in mine)
    keys = [t["key"] for t in tabs]
    active = tab if tab in keys else next((t["key"] for t in tabs if t["blocking"]), next((t["key"] for t in tabs if t["count"]), keys[0]))
    mine = [c for c in allc if cat_of(c["kind"]) == active]
    pages = max(1, (len(mine) + PAGE - 1) // PAGE)
    page = min(max(page, 0), pages - 1)
    shown = mine[page * PAGE:(page + 1) * PAGE]
    picked = next((c["id"] for c in shown if c["id"] == sel), shown[0]["id"] if shown else None)
    return {"state": "cards", "title": "Нужен человек", "count": len(cards), "blocking": any(c["blocking"] for c in allc), "tabs": tabs, "tab": active,
            "hint": next(t["hint"] for t in tabs if t["key"] == active), "cards": shown, "sel": picked, "page": page, "pages": pages, "total": len(mine)}


def fetch() -> dict[str, Any] | None:
    demo = os.environ.get("OWNER_WIDGET_QUEUE_FILE")      # demo/test hook: draw a queue from a file instead of the hub
    if demo:
        try:
            return json.loads(open(demo, encoding="utf-8").read())
        except (OSError, ValueError):
            return None
    try:
        with urllib.request.urlopen(BASE + "/owner_queue.json", timeout=6) as r:
            return json.loads(r.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None


def fetch_job_state(job: str) -> str | None:
    """State of one hub order (QUEUED|RUNNING|SUCCEEDED|FAILED|CANCELLED) or None when the hub does not answer."""
    try:
        with urllib.request.urlopen(BASE + "/api/job?id=" + job, timeout=6) as r:
            return str(json.loads(r.read().decode("utf-8")).get("state") or "") or None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def post_consent(action: str) -> bool:
    req = urllib.request.Request(BASE + "/api/google-consent", json.dumps({"action": action}).encode(),
                                 {"Content-Type": "application/json", "X-AIYE-Dashboard": "1", "Origin": BASE}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10):
            return True
    except (urllib.error.URLError, OSError):
        return False


def post(card_id: str, action: str, hours: float = SNOOZE_HOURS) -> bool:
    body = json.dumps({"id": card_id, "action": action, "hours": hours}).encode()
    req = urllib.request.Request(BASE + "/api/owner-queue", body, {"Content-Type": "application/json", "X-AIYE-Dashboard": "1", "Origin": BASE}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=6):
            return True
    except (urllib.error.URLError, OSError):
        return False


_FOCUS_PS = r"""
$m = $args[0]
Add-Type -Namespace W -Name U -MemberDefinition '[DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h,int c); [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);'
$ids = @(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like ("*" + $m + "*") -or $_.Name -like ($m + "*") } | ForEach-Object { $_.ProcessId })
foreach ($id in $ids) { $p = Get-Process -Id $id -ErrorAction SilentlyContinue; if ($p -and $p.MainWindowHandle -ne 0) { [W.U]::ShowWindow($p.MainWindowHandle, 9) | Out-Null; [W.U]::SetForegroundWindow($p.MainWindowHandle) | Out-Null; Write-Output 'OK'; exit 0 } }
Write-Output 'NOWINDOW'
"""


def open_target(target: dict[str, Any]) -> str:
    """Bring the needed window to the front. Returns a short note for the card («» = done)."""
    kind = (target or {}).get("type")
    if kind == "panel":
        webbrowser.open(BASE + "/")
        return ""
    if kind == "url" and target.get("url"):
        webbrowser.open(str(target["url"]))
        return ""
    if kind == "window" and target.get("match"):
        try:
            p = subprocess.run(["powershell", "-NoProfile", "-Command", _FOCUS_PS, str(target["match"])], capture_output=True, text=True, timeout=25,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if "OK" in p.stdout:
                return ""
        except (OSError, subprocess.TimeoutExpired):
            pass
        return "окно не найдено: открой его сам"
    return ""


def _print_window_png(root: Any, path: str) -> None:
    """Render the window's own pixels to a PNG with Win32 PrintWindow, so a screenshot run shows nothing on the desktop (the window is fully transparent)."""
    import ctypes
    from ctypes import wintypes
    from PIL import Image
    u, g = ctypes.windll.user32, ctypes.windll.gdi32
    hwnd = u.GetParent(root.winfo_id()) or root.winfo_id()
    w, h = root.winfo_width(), root.winfo_height()
    hdc = u.GetDC(0)
    mem, bmp = g.CreateCompatibleDC(hdc), g.CreateCompatibleBitmap(hdc, w, h)
    old = g.SelectObject(mem, bmp)
    u.PrintWindow(hwnd, mem, 2)                       # PW_RENDERFULLCONTENT

    class BMI(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long), ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
                    ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD), ("x", ctypes.c_long), ("y", ctypes.c_long), ("c", wintypes.DWORD), ("i", wintypes.DWORD)]
    bi = BMI(ctypes.sizeof(BMI), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
    buf = ctypes.create_string_buffer(w * h * 4)
    g.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bi), 0)
    g.SelectObject(mem, old)
    g.DeleteObject(bmp)
    g.DeleteDC(mem)
    u.ReleaseDC(0, hdc)
    Image.frombuffer("RGBA", (w, h), buf, "raw", "BGRA", 0, 1).convert("RGB").save(path)


def run() -> None:
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)      # crisp text on a high-DPI screen (without it Windows stretches the bitmap: blurry)
    except (AttributeError, OSError):
        pass
    import tkinter as tk
    import tkinter.font as tkfont
    import credential_form as cred
    import owner_solvers as solvers

    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    S = min(max(1.0, root.winfo_fpixels("1i") / 96.0), max(1.0, (root.winfo_screenheight() - 80) / HEIGHT))
    P = lambda x: int(round(x * S))           # noqa: E731 - pixel sizes follow the screen scale
    BG, HD, FG, MUTED, BLUE, BTN = "#262b36", "#2d3340", "#e8ecf2", "#9aa4b6", "#3b82f6", "#3a4256"
    LINE, DARK, OFF, FIELD, SEL = "#39404f", "#1f232c", "#5d6678", "#1b2030", "#33405c"
    cv = tk.Canvas(root, width=P(WIDTH), height=P(HEIGHT), bg=BG, highlightthickness=0, bd=0)
    cv.pack()
    state: dict[str, Any] = {"last_ok": None, "queue": None, "cards": 0, "seen": set(), "rowcmd": {}, "dbl": set(), "hint_card": None, "primed": False, "pos": None, "drag": None, "moved": False,
                             "collapsed": not os.environ.get("OWNER_WIDGET_START_EXPANDED"), "tab": None, "page": 0, "sel": None, "mode": "list",
                             "notes": {}, "solve_card": None, "who": solvers.DEFAULT_SOLVER, "solve_note": None, "pw_note": None, "pw_replace": False,
                             "pw_done": False, "widgets": [], "screen": "tasks", "order_card": None, "rcpt": solvers.DEFAULT_RECIPIENT, "order_note": None, "order_repo": "", "order_ref": "",
                             "orders": solvers.orders(), "order_states": {}}
    fields = {k: tk.StringVar() for k in ("folder", "task", "res", "login", "pw")}
    fonts: dict[tuple[int, bool, str], Any] = {}

    def font(size: int, bold: bool = False, family: str = "Segoe UI") -> Any:
        key = (size, bold, family)
        if key not in fonts:
            fonts[key] = tkfont.Font(family=family, size=-P(size), weight="bold" if bold else "normal")
        return fonts[key]

    def cut(s: str, f: Any, width: int) -> str:
        if f.measure(s) <= P(width):
            return s
        while s and f.measure(s + "…") > P(width):
            s = s[:-1]
        return s.rstrip() + "…"

    def wrap(s: str, f: Any, width: int, lines: int) -> list[str]:
        out, cur = [], ""
        for word in str(s).split():
            t = (cur + " " + word).strip()
            if f.measure(t) <= P(width) or not cur:
                cur = t
            else:
                out.append(cur)
                cur = word
        if cur:
            out.append(cur)
        if len(out) > lines:
            out = out[:lines]
            out[-1] += " …"
        return [cut(line, f, width) for line in out]

    def rect(x: int, y: int, w: int, h: int, fill: str, tag: str = "", outline: str = "") -> None:
        cv.create_rectangle(P(x), P(y), P(x + w), P(y + h), fill=fill, outline=outline, width=1 if outline else 0, tags=tag)

    def text(x: int, y: int, s: str, f: Any, fill: str = FG, anchor: str = "nw", tag: str = "") -> None:
        cv.create_text(P(x), P(y), text=s, font=f, fill=fill, anchor=anchor, tags=tag)

    def paragraph(x: int, y: int, s: str, f: Any, fill: str, width: int, lines: int, step: int, tag: str = "") -> int:
        for line in wrap(s, f, width, lines):
            text(x, y, line, f, fill, tag=tag)
            y += step
        return y

    bound: set[str] = set()

    def click(tag: str, cmd: Any) -> None:
        bound.add(tag)
        cv.tag_bind(tag, "<ButtonRelease-1>", lambda _e: cmd())
        cv.tag_bind(tag, "<Enter>", lambda _e: cv.config(cursor="hand2"))
        cv.tag_bind(tag, "<Leave>", lambda _e: cv.config(cursor=""))

    def place(w: int, h: int) -> None:
        cv.config(width=w, height=h)
        x, y = state["pos"] or (root.winfo_screenwidth() - w - P(16), root.winfo_screenheight() - h - P(56))
        root.geometry(f"{w}x{h}+{x}+{y}")

    def view() -> dict[str, Any]:
        v = build_view(state["queue"], state["last_ok"], time.time(), state["cards"], state["tab"], state["page"], state["sel"])
        state["page"], state["sel"] = v["page"], v["sel"]
        return v

    def go(**changes: Any) -> None:
        state.update(changes)
        render()

    def act(card_id: str, action: str, hours: float = SNOOZE_HOURS) -> None:
        post(card_id, action, hours)
        tick(once=True)

    def consent(action: str) -> None:
        post_consent(action)
        tick(once=True)

    def primary(card: dict[str, Any]) -> None:
        """Double click on a row: the card's first button (consent cards: «Войти»)."""
        cs = card["consent"]
        if cs in ("need", "refused"):
            consent("start")
        elif card["open"].get("type") != "none" and cs not in ("waiting", "done"):
            do_open(card)

    def do_open(card: dict[str, Any]) -> None:
        state["notes"][card["id"]] = open_target(card["open"])
        render()

    def start_order(card: dict[str, Any]) -> None:
        repo, ref = solvers.target(card)
        fields["task"].set(solvers.default_task(card))
        go(mode="order", order_card=card, rcpt=solvers.DEFAULT_RECIPIENT, order_note=None, order_repo=repo, order_ref=ref)

    def do_send() -> None:
        c = state["order_card"]
        r = solvers.submit(c, state["rcpt"], fields["task"].get(), state["order_repo"], state["order_ref"])
        if not r["ok"]:
            go(order_note=(False, r["note"]))
            return
        state["orders"][c["id"]] = {"job": r["job"], "agent": state["rcpt"], "at": int(time.time())}
        state["order_states"][r["job"]] = "QUEUED"
        state["notes"][c["id"]] = ""
        go(mode="list", order_note=None)

    def start_solve(card: dict[str, Any]) -> None:
        fields["folder"].set(solvers.default_folder(card))
        fields["task"].set(solvers.default_task(card))
        go(mode="solve", solve_card=card, who=solvers.DEFAULT_SOLVER, solve_note=None)

    def do_solve() -> None:
        r = solvers.launch(state["solve_card"], state["who"], fields["folder"].get().strip(), fields["task"].get())
        if r.get("clipboard"):
            root.clipboard_clear()
            root.clipboard_append(r["clipboard"])
        go(solve_note=(r["ok"], r["note"]))

    def start_password() -> None:
        if state["mode"] != "password":
            for k in ("res", "login", "pw"):
                fields[k].set("")
            go(screen="human", mode="password", collapsed=False, pw_note=None, pw_replace=False, pw_done=False)

    def do_save() -> None:
        if state["pw_done"]:                       # the slot reads «Ещё одну» after a save
            state["mode"] = "list"
            start_password()
            return
        login = fields["login"].get().strip()
        r = cred.save(fields["res"].get(), login, fields["pw"].get(), replace=state["pw_replace"])
        if r["status"] == "ok":
            fields["pw"].set("")
            go(pw_done=True, pw_replace=False, pw_note=("ok", f"Сохранено: {r['target'].split('web/', 1)[1][:-len(login) - 1]} / {login}. Проверено чтением, поле пароля очищено."))
        elif r["status"] == "exists":
            go(pw_replace=True, pw_note=("warn", r["message"] + ". Кнопка «Заменить» сотрёт старый пароль, вернуть его будет нельзя."))
        else:
            go(pw_note=("bad", r["message"]))

    def target_changed(*_a: Any) -> None:          # another resource or login: a pending «Заменить» no longer applies
        if state["pw_replace"]:
            go(pw_replace=False, pw_note=None)
    fields["res"].trace_add("write", target_changed)
    fields["login"].trace_add("write", target_changed)

    def entry(name: str, y: int, label: str, on_enter: Any) -> Any:
        text(16, y, label, font(12), MUTED)
        rect(16, y + 18, WIDTH - 32, 32, FIELD, outline=LINE)
        e = tk.Entry(cv, textvariable=fields[name], bg=FIELD, fg=FG, insertbackground=FG, relief="flat", bd=0, highlightthickness=0, font=font(13))
        e.bind("<Control-KeyPress>", cred._clipboard_keys)
        e.bind("<Return>", lambda _e: on_enter())
        e.bind("<Button-1>", lambda _e: e.focus_force())
        cv.create_window(P(24), P(y + 34), window=e, anchor="w", width=P(WIDTH - 48))
        state["widgets"].append(e)
        return e

    # ---- the fixed frame: header, tabs, bottom bar ---------------------------------------------------------------------------------------
    def header(title: str, dot: str, count: str) -> None:
        rect(0, 0, WIDTH, 40, HD)
        cv.create_oval(P(14), P(16), P(22), P(24), fill=dot, outline="")
        text(32, 20, title, font(14, True), anchor="w")
        for x, glyph, f, cmd, tag in ((WIDTH - 20, "✕", font(14), root.destroy, "close"), (WIDTH - 56, "—", font(14, True), lambda: set_collapsed(True), "fold"),
                                      (WIDTH - 92, "🔑", font(15, family="Segoe UI Emoji"), start_password, "key")):
            rect(x - 17, 4, 34, 32, HD, tag)
            text(x, 20, glyph, f, MUTED, "center", tag)
            click(tag, cmd)
        rect(WIDTH - 143, 4, 34, 32, HD, "hubdash")            # the dashboard «Хаб агентов» (owner 2026-12-26): four tiles, drawn, no emoji
        for i in range(4):
            cv.create_rectangle(P(WIDTH - 134 + (i % 2) * 11), P(12 + (i // 2) * 11), P(WIDTH - 126 + (i % 2) * 11), P(20 + (i // 2) * 11), fill=MUTED, outline="", tags="hubdash")
        click("hubdash", lambda: webbrowser.open(BASE + "/"))
        text(WIDTH - 164, 20, count, font(12), MUTED, "center")
        rect(WIDTH - 262, 4, 76, 32, HD, "totasks")
        text(WIDTH - 224, 20, "‹ Задачи", font(12), MUTED, "center", "totasks")
        click("totasks", lambda: show_screen("tasks"))

    def show_screen(name: str) -> None:
        go(screen=name, mode="list", collapsed=False)

    def tab_row(v: dict[str, Any]) -> None:
        rect(0, 40, WIDTH, 36, HD)
        third = WIDTH / 3
        for i, t in enumerate(v["tabs"]):
            on, tag, x = t["key"] == v["tab"] and state["mode"] != "password", f"tab{i}", int(i * third)
            rect(x, 40, int(third), 36, BG if on else HD, tag)
            if on:
                rect(x, 73, int(third), 3, BLUE, tag)
            fill = ("#ff8a8f" if t["blocking"] else FG) if t["count"] else OFF
            text(int(x + third / 2), 57, f"{t['label']}  {t['count']}", font(12, on), fill, "center", tag)
            click(tag, lambda k=t["key"]: go(tab=k, page=0, sel=None, mode="list"))

    def bar(slot_list: list[tuple[Any, ...]]) -> None:
        """Four slots at fixed places: (label, command or None = greyed, main[, hint shown above the bar while the pointer is on it])."""
        rect(0, 548, WIDTH, 52, HD)
        bw = (WIDTH - 24 - 24) / 4
        for i, slot in enumerate(slot_list):
            label, cmd, main = slot[:3]
            if not label:
                continue
            x, tag = int(12 + i * (bw + 8)), f"slot{i}"
            rect(x, 558, int(bw), 32, "#2f3543" if cmd is None else (BLUE if main else BTN), tag)
            text(int(x + bw / 2), 574, label, font(11, main and cmd is not None), OFF if cmd is None else ("#ffffff" if main else FG), "center", tag)
            if cmd is not None:
                click(tag, cmd)
            if len(slot) > 3 and slot[3]:
                cv.tag_bind(tag, "<Enter>", lambda _e, h=slot[3], t=tag: (cv.config(cursor="hand2" if cmd is not None else ""), show_hint(h)))
                cv.tag_bind(tag, "<Leave>", lambda _e: (cv.config(cursor=""), show_hint(None)))
                bound.add(tag)

    def show_hint(h: str | None) -> None:
        """What the button under the pointer does: replaces the grey line above the bar, restored when the pointer leaves."""
        cv.delete("hint")
        c = state.get("hint_card")
        lines = wrap(h or " · ".join(dict.fromkeys([c["tag"], c["who"], "висит " + c["age"]])) if c else "", font(11), WIDTH - 32, 2)
        for i, line in enumerate(lines):
            cv.create_text(P(16), P(515 + i * 16), text=line, font=font(11), fill="#e8d9a8" if h else MUTED, anchor="nw", tags="hint")

    # ---- bodies ----------------------------------------------------------------------------------------------------------------------
    def body_list(v: dict[str, Any]) -> None:
        for i, c in enumerate(v["cards"]):
            y, tag, on = 76 + i * 52, f"row{i}", c["id"] == v["sel"]
            rect(0, y, WIDTH, 52, SEL if on else BG, tag)
            if on:
                rect(0, y, 4, 52, BLUE, tag)
            rect(0, y + 51, WIDTH, 1, LINE, tag)
            text(16, y + 7, cut(c["head"], font(13, True), WIDTH - 32), font(13, True), tag=tag)
            meta = f"{c['who']} · {c['age']}" + (" · важный" if c["important"] else "")
            text(16, y + 28, cut(meta, font(11), WIDTH - 32), font(11), "#ff9ca1" if c["important"] or c["blocking"] else MUTED, tag=tag)
            click(tag, lambda k=c["id"]: go(sel=k))
            state["rowcmd"][tag] = lambda c=c: primary(c)
            if tag not in state["dbl"]:          # double click = the first button of the card (owner 2026-12-26); the binding outlives re-draws, the command is looked up
                state["dbl"].add(tag)
                cv.tag_bind(tag, "<Double-Button-1>", lambda _e, t=tag: state["rowcmd"][t]())
        if not v["cards"]:
            text(WIDTH // 2, 230, {"auth": "Входов и капч нет", "bug": "Багов нет", "hub": "Сигналов нет"}[v["tab"]], font(15, True), anchor="center")
            text(WIDTH // 2, 258, cut(v["hint"], font(11), WIDTH - 32), font(11), MUTED, "center")
        rect(0, 388, WIDTH, 30, DARK)
        first = v["page"] * PAGE
        label = f"{first + 1}–{first + len(v['cards'])} из {v['total']}" if v["cards"] else "0 из 0"
        text(WIDTH // 2, 403, label, font(11), MUTED, "center")
        for x, glyph, ok, step, tag in ((28, "‹", v["page"] > 0, -1, "prev"), (WIDTH - 28, "›", v["page"] < v["pages"] - 1, 1, "next")):
            rect(x - 28, 388, 56, 30, DARK, tag)
            text(x, 402, glyph, font(20, True), FG if ok else OFF, "center", tag)
            if ok:
                click(tag, lambda s=step: go(page=state["page"] + s, sel=None))
        c = next((c for c in v["cards"] if c["id"] == v["sel"]), None)
        state["hint_card"] = c
        if not c:
            bar([("Открыть", None, True), ("Отдать агенту", None, False), (f"Скрыть {SNOOZE_HOURS} ч", None, False), ("Я сделал", None, False)])
            return
        y = paragraph(16, 424, c["head"], font(13, True), FG, WIDTH - 32, 3, 18)
        note = state["notes"].get(c["id"])
        o = state["orders"].get(c["id"])
        paragraph(16, y + 4, note or c["body"], font(12), "#ffb4b8" if note or c["still"] else "#c9d1de", WIDTH - 32, max(1, ((486 if o else 508) - y - 4) // 17), 17)
        if o:              # where the order is worked: one click to the hub's page of it (owner 2026-12-26)
            word = solvers.state_word(state["order_states"].get(o["job"]))
            who = dict(solvers.RECIPIENTS).get(o["agent"], o["agent"])
            text(16, 490, cut(f"▶ Заказ {o['job']} · {who} · {word}  ·  открыть", font(12, True), WIDTH - 32), font(12, True), "#7fb2ff", tag="ordl")
            click("ordl", lambda j=o["job"]: webbrowser.open(BASE + "/api/job?id=" + j))
        state["hint_card"] = c
        show_hint(None)
        cs = c["consent"]
        busy = cs in ("waiting", "done")
        sl = {s["key"]: s for s in slots(c)}
        first_slot = {"need": ("Войти", lambda: consent("start")), "refused": ("Войти снова", lambda: consent("start")),
                      "waiting": ("Отмена", lambda: consent("cancel")), "done": ("Закрыть", lambda: act(c["id"], "snooze"))}.get(
                          cs, ("Открыть", (lambda: do_open(c)) if c["open"].get("type") != "none" else None))
        last = sl.get("ignore") or sl.get("snooze24") or sl["done"]
        last_cmd = {"ignore": lambda: act(c["id"], "ignore"), "snooze24": lambda: act(c["id"], "snooze", 24), "done": lambda: act(c["id"], "done")}[last["key"]]
        mend = (sl["solve"]["label"], (lambda: start_order(c)) if c["can_solve"] else None, not cs and _S.fixable(c), sl["solve"]["hint"])
        look = (first_slot[0] if cs else sl["open"]["label"], first_slot[1], not (not cs and _S.fixable(c)), sl["open"]["hint"] if not cs else "")
        bar([*((mend, look) if not cs and _S.fixable(c) else (look, mend)),
             (sl["snooze"]["label"], None if busy else lambda: act(c["id"], "snooze"), False, sl["snooze"]["hint"]),
             (last["label"], None if cs else last_cmd, False, last["hint"])])

    def body_order() -> None:
        c = state["order_card"]
        paragraph(16, 86, c["head"], font(13, True), FG, WIDTH - 32, 2, 18)
        paragraph(16, 126, c["body"], font(11), "#c9d1de", WIDTH - 32, 4, 15)
        where = Path(state["order_repo"]).name + (f" · ветка {state['order_ref']}: заказ пойдёт прямо в неё" if state["order_ref"] else " · основная ветка")
        text(16, 192, cut("Куда: " + where, font(11), WIDTH - 32), font(11), "#9fd0ff")
        text(16, 214, "Кому", font(12), MUTED)
        for i, (key, label) in enumerate(solvers.RECIPIENTS):
            x, y, tag = 16 + (i % 4) * 103, 232 + (i // 4) * 36, f"rc{i}"
            ready, on = key not in solvers.NOT_READY, state["rcpt"] == key
            rect(x, y, 95, 30, BLUE if on else (BTN if ready else "#2f3543"), tag)
            text(x + 47, y + 15, label, font(11, on), FG if ready else OFF, "center", tag)
            click(tag, lambda k=key: go(rcpt=k, order_note=None))
        text(16, 308, "Текст заказа", font(12), MUTED)
        rect(16, 326, WIDTH - 32, 118, FIELD, outline=LINE)
        task = tk.Text(cv, bg=FIELD, fg=FG, insertbackground=FG, relief="flat", bd=0, highlightthickness=0, font=font(12), wrap="word")
        task.insert("1.0", fields["task"].get())
        task.bind("<KeyRelease>", lambda _e: fields["task"].set(task.get("1.0", "end-1c")))
        task.bind("<Button-1>", lambda _e: task.focus_force())
        task.bind("<Control-KeyPress>", cred._clipboard_keys)
        cv.create_window(P(24), P(332), window=task, anchor="nw", width=P(WIDTH - 48), height=P(106))
        state["widgets"].append(task)
        note = state["order_note"]
        if note:
            paragraph(16, 452, note[1], font(12, True), "#7ee2a8" if note[0] else "#ffb4b8", WIDTH - 32, 3, 18)
        elif state["rcpt"] in solvers.NOT_READY:
            paragraph(16, 452, solvers.NOT_READY[state["rcpt"]], font(12), "#ffd08a", WIDTH - 32, 2, 18)
        else:
            paragraph(16, 452, "Факты карточки и правила (VPN не трогать, пароли не вводить) приложатся сами. «Живая сессия» откроет окно Claude, Codex или Cursor вместо заказа в хабе.", font(11), MUTED, WIDTH - 32, 4, 15)
        ok = state["rcpt"] not in solvers.NOT_READY
        bar([("Отправить", do_send if ok else None, True), ("Живая сессия", lambda: start_solve(c), False), ("", None, False), ("Назад", lambda: go(mode="list"), False)])

    def body_solve() -> None:
        y = paragraph(16, 90, state["solve_card"]["head"], font(13, True), FG, WIDTH - 32, 2, 18)
        text(16, 132, "Кому отдать", font(12), MUTED)
        for i, (key, label) in enumerate(solvers.SOLVERS):
            x, tag, on = 16 + i * 103, f"who{i}", state["who"] == key
            rect(x, 150, 95, 32, BLUE if on else BTN, tag)
            text(x + 47, 166, "Хаб" if key == "hub" else label, font(12, on), FG, "center", tag)
            click(tag, lambda k=key: go(who=k, solve_note=None))
        entry("folder", 198, "Папка", do_solve)
        text(16, 262, "Задача", font(12), MUTED)
        rect(16, 280, WIDTH - 32, 120, FIELD, outline=LINE)
        task = tk.Text(cv, bg=FIELD, fg=FG, insertbackground=FG, relief="flat", bd=0, highlightthickness=0, font=font(13), wrap="word")
        task.insert("1.0", fields["task"].get())
        task.bind("<KeyRelease>", lambda _e: fields["task"].set(task.get("1.0", "end-1c")))
        task.bind("<Button-1>", lambda _e: task.focus_force())
        task.bind("<Control-KeyPress>", cred._clipboard_keys)
        cv.create_window(P(24), P(286), window=task, anchor="nw", width=P(WIDTH - 48), height=P(108))
        state["widgets"].append(task)
        if state["solve_note"]:
            ok, note = state["solve_note"]
            paragraph(16, 416, note, font(12, True), "#7ee2a8" if ok else "#ffb4b8", WIDTH - 32, 6, 18)
        bar([("Запустить", do_solve, True), ("", None, False), ("", None, False), ("Назад", lambda: go(mode="list"), False)])

    def body_password() -> None:
        first = entry("res", 90, "Ресурс (адрес или хост)", do_save)
        entry("login", 158, "Логин", do_save)
        entry("pw", 226, "Пароль (виден, вводится один раз)", do_save)     # deliberately visible: owner rule
        kind, note = state["pw_note"] or ("", "Сохраняется в хранилище паролей Windows. Хаб, логи и чат пароль не видят.")
        paragraph(16, 298, note, font(12, bool(kind)), {"ok": "#7ee2a8", "bad": "#ffb4b8", "warn": "#ffd08a"}.get(kind, MUTED), WIDTH - 32, 6, 18)
        label = "Ещё одну" if state["pw_done"] else ("Заменить" if state["pw_replace"] else "Сохранить")
        bar([(label, do_save, True), ("", None, False), ("", None, False), ("Назад", lambda: go(mode="list"), False)])
        if not state["pw_note"]:
            first.focus_force()

    def body_lost(v: dict[str, Any]) -> None:
        lost = f"{v['lost_for_s'] // 60} мин" if v.get("lost_for_s") else "с запуска"
        rect(0, 76, WIDTH, 342, "#3a1f22")
        text(WIDTH // 2, 210, f"Хаб не отвечает ({lost})", font(15, True), "#ffb4b8", "center")
        text(WIDTH // 2, 240, "Это не «никто не ждёт»: хаб остановлен.", font(12), "#ffb4b8", "center")
        bar([("Открыть", lambda: webbrowser.open(BASE + "/"), True), ("Повторить", lambda: tick(once=True), False), ("", None, False), ("", None, False)])

    def set_collapsed(flag: bool) -> None:
        go(collapsed=flag, pos=None, mode="list")   # the corner is the home of both forms

    def render() -> None:
        for w in state["widgets"]:
            w.destroy()
        state["widgets"].clear()
        cv.delete("all")
        for tag in bound:          # tag bindings outlive the items: without this a greyed button keeps the previous screen's action
            for event in ("<ButtonRelease-1>", "<Enter>", "<Leave>"):
                cv.tag_unbind(tag, event)
        bound.clear()
        cv.config(cursor="")
        v = view()
        dot = {"empty": "#4cc38a", "cards": "#e5484d" if v["blocking"] else "#f0b429", "lost": "#6b7486"}[v["state"]]
        if state["collapsed"]:                       # the pill: always findable, one click opens it, right click = menu
            urgent, waiting = tasks_model.counts(tasks.tasks)
            short = f"Задачи · срочно {urgent} · ждут тебя {waiting}"
            if v["state"] == "lost":
                short, dot = "Хаб не отвечает", "#6b7486"
            else:
                short += f" · входы {v['count']}" if v["count"] else ""
                dot = "#e5484d" if v["blocking"] or urgent else "#f0b429" if v["count"] or waiting else "#4cc38a"
            w, h = font(13, True).measure(short) + P(44), P(32)
            cv.create_rectangle(0, 0, w, h, fill=HD, outline=LINE)
            cv.create_oval(P(12), P(12), P(20), P(20), fill=dot, outline="")
            text(28, 16, short, font(13, True), anchor="w")
            place(w, h)
            return
        if state["screen"] == "tasks":
            tasks.draw()
            cv.create_rectangle(0, 0, P(WIDTH) - 1, P(HEIGHT) - 1, outline=LINE)
            place(P(WIDTH), P(HEIGHT))
            return
        if state["mode"] == "password":
            header("Добавить пароль", BLUE, "")
        else:
            header({"solve": "Живая сессия", "order": "Заказ"}.get(state["mode"], v["title"]), dot, str(v["count"]) if v["count"] else "")
        tab_row(v)
        if state["mode"] == "password":
            body_password()
        elif state["mode"] == "order":
            body_order()
        elif state["mode"] == "solve":
            body_solve()
        elif v["state"] == "lost":
            body_lost(v)
        else:
            body_list(v)
        cv.create_rectangle(0, 0, P(WIDTH) - 1, P(HEIGHT) - 1, outline=LINE)
        place(P(WIDTH), P(HEIGHT))

    def menu(event: Any) -> None:
        m = tk.Menu(root, tearoff=0)
        m.add_command(label="Задачи", command=lambda: show_screen("tasks"))
        m.add_command(label="Входы и капчи", command=lambda: show_screen("human"))
        m.add_command(label="Открыть панель хаба", command=lambda: webbrowser.open(BASE + "/"))
        m.add_command(label="Добавить пароль…", command=start_password)
        m.add_command(label="Развернуть" if state["collapsed"] else "Свернуть в пилюлю", command=lambda: set_collapsed(not state["collapsed"]))
        m.add_separator()
        m.add_command(label="Закрыть виджет (вернётся при следующем входе в Windows)", command=root.destroy)
        m.tk_popup(event.x_root, event.y_root)

    def down(e: Any) -> None:            # the header (or the whole pill) moves the window
        grab = state["collapsed"] or (e.y < P(40) and e.x < P(120 if state["screen"] == "tasks" else WIDTH - 230))
        state.update(drag=(e.x_root - root.winfo_x(), e.y_root - root.winfo_y()) if grab else None, moved=False)

    def move(e: Any) -> None:
        if state["drag"]:
            state["moved"] = True
            state["pos"] = (e.x_root - state["drag"][0], e.y_root - state["drag"][1])
            root.geometry(f"+{state['pos'][0]}+{state['pos'][1]}")

    def up(_e: Any) -> None:
        if state["collapsed"] and state["drag"] and not state["moved"]:
            set_collapsed(False)
        state["drag"] = None
    tasks = tasks_model.TasksScreen(SimpleNamespace(
        tk=tk, root=root, cv=cv, P=P, scale=S, width=WIDTH, base=BASE, BG=BG, HD=HD, FG=FG, MUTED=MUTED, BLUE=BLUE, BTN=BTN, LINE=LINE,
        DARK=DARK, OFF=OFF, FIELD=FIELD, SEL=SEL, rect=rect, text=text, paragraph=paragraph, click=click, cut=cut, font=font, bar=bar,
        render=render, widgets=state["widgets"], clipboard_keys=cred._clipboard_keys, human=lambda: show_screen("human"), human_count=lambda: (view()["count"], view()["blocking"]),
        fold=lambda: set_collapsed(True)))
    cv.bind("<ButtonPress-1>", down)
    cv.bind("<B1-Motion>", move)
    cv.bind("<ButtonRelease-1>", up)
    cv.bind("<Button-3>", menu)

    def tick(once: bool = False) -> None:
        q = fetch()
        if q is not None:      # a failed poll keeps the last known queue; build_view turns a long silence into «Хаб не отвечает»
            state["last_ok"], state["queue"], state["cards"] = time.time(), q, len(q.get("cards") or [])
            new_blocking = [c["id"] for c in q.get("cards") or [] if c.get("severity") == "blocks_work" and c["id"] not in state["seen"]]
            state["seen"].update(c["id"] for c in q.get("cards") or [])
            if new_blocking and state["collapsed"] and state["primed"]:      # a NEW blocking card opens the pill once; otherwise the pill only turns red
                state["collapsed"], state["pos"], state["screen"] = False, None, "human"
            state["primed"] = True        # the first poll only learns what already exists
        for o in sorted(state["orders"].values(), key=lambda x: -x.get("at", 0))[:8]:
            if state["order_states"].get(o["job"]) not in ("SUCCEEDED", "FAILED", "CANCELLED"):
                got = fetch_job_state(o["job"])
                if got:
                    state["order_states"][o["job"]] = got
        tasks.fetch()
        typing = state["mode"] != "list" if state["screen"] == "human" else tasks.mode != "list"
        if not typing or state["collapsed"] or not cv.find_all():   # a poll never wipes a field being typed in
            render()
        if not once:
            root.after(POLL_S * 1000, tick)

    demo = os.environ.get("OWNER_WIDGET_DEMO")        # screenshots: {"tab": "bug", "mode": "solve"|"password", "page": 1, "pos": [x, y]}
    demo_cfg = json.loads(demo) if demo else {}
    state["tab"], state["page"] = demo_cfg.get("tab"), demo_cfg.get("page", 0)
    if demo_cfg.get("tab") or demo_cfg.get("mode") in ("solve", "password", "order"):
        state["screen"] = "human"
    if demo_cfg.get("pos"):
        state["pos"] = tuple(demo_cfg["pos"])
    dev_run = bool(os.environ.get("OWNER_WIDGET_SHOT") or os.environ.get("OWNER_WIDGET_DEMO") or os.environ.get("OWNER_WIDGET_QUEUE_FILE")
                   or not os.path.basename(sys.executable).lower().startswith("pythonw"))
    if dev_run and not os.environ.get("OWNER_WIDGET_VISIBLE"):     # only the autostart (pythonw) widget is ever visible; any agent's test/demo run is invisible and exits by itself
        root.after(90000, root.destroy)
    if dev_run and not os.environ.get("OWNER_WIDGET_VISIBLE") or os.environ.get("OWNER_WIDGET_SHOT"):           # headless screenshots (owner 2026-12-26): the window is fully transparent, nothing flashes on the owner's desktop
        root.attributes("-alpha", 0.0)                # fully transparent: not visible, yet Windows still paints it (off-screen windows are not painted: black PNG)
    tick()
    if demo_cfg.get("tasks") is not None:          # screenshots of the task screen: {"tasks": {"tab": "un", "mode": "continue", "new": true}}
        cfg = dict(demo_cfg["tasks"])
        if cfg.pop("new", False):
            tasks.new_form()
        tasks.__dict__.update(cfg)
        render()
    if demo_cfg.get("intake") is not None:           # screenshots: {"intake": {"text": "...", "project": "HYDRA", "note": [false, "..."], "busy": false}}
        tasks.new_intake()
        tasks.intake.update({k: (tuple(v) if k == "note" and v else v) for k, v in demo_cfg["intake"].items()})
        render()
    if demo_cfg.get("fake_order"):                   # screenshots: {"fake_order": {"job": "jx-demo", "agent": "auto", "state": "RUNNING"}} on the selected card
        v = view()
        fo = demo_cfg["fake_order"]
        state["orders"][v["sel"]] = {"job": fo["job"], "agent": fo["agent"], "at": 1}
        state["order_states"][fo["job"]] = fo["state"]
        render()
    if demo_cfg.get("mode") == "order":
        v = view()
        start_order(next(c for c in v["cards"] if c["id"] == v["sel"]))
        if demo_cfg.get("rcpt"):
            state["rcpt"] = demo_cfg["rcpt"]
        if demo_cfg.get("order_note"):
            state["order_note"] = tuple(demo_cfg["order_note"])
        render()
    if demo_cfg.get("mode") == "solve":
        v = view()
        start_solve(next(c for c in v["cards"] if c["id"] == v["sel"]))
    elif demo_cfg.get("mode") == "password":
        start_password()
    if demo_cfg.get("hover") is not None:            # screenshots: {"hover": 1} = the pointer rests on the 2nd button, its hint is shown
        v = view()
        show_hint(slots(next(c for c in v["cards"] if c["id"] == v["sel"]))[demo_cfg["hover"]]["hint"])
    if demo_cfg.get("dblclick") is not None:          # self-test of the double click on a row: prints what «Открыть» got, opens nothing
        globals()["open_target"] = lambda t: print("OPENED", json.dumps(t, ensure_ascii=False)) or ""
        def dbl() -> None:
            x, y = P(60), P(76 + demo_cfg["dblclick"] * 52 + 20)
            for ev in ("<ButtonPress-1>", "<ButtonRelease-1>", "<ButtonPress-1>", "<Double-Button-1>", "<ButtonRelease-1>"):
                cv.event_generate(ev, x=x, y=y)
            root.update()
        root.after(400, dbl)
    shot = os.environ.get("OWNER_WIDGET_SHOT")         # screenshots: grab own window to a PNG and exit
    if shot:
        def grab_png() -> None:
            root.update_idletasks()
            _print_window_png(root, shot)             # PrintWindow of the transparent window, no screen grab
            root.destroy()
        root.after(900, grab_png)
    root.mainloop()


if __name__ == "__main__":
    if "--once" in sys.argv:
        print(json.dumps(build_view(fetch(), time.time(), time.time()), ensure_ascii=False, indent=1))
    else:
        run()
