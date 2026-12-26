"""The «Задачи» screen of the hub widget (mockup accepted by the owner 2026-12-26: projecth/data/work-map/widget/maket.html).

Same window and grid as «Нужен человек»: 440x600, six rows with ‹ › paging, details below, four fixed slots at the bottom, no scrolling.
The list lives in the hub (tasks_store.py); this module only shows it and posts changes. build_tasks() is the pure view model.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

import task_intake
from tasks_store import CHAT_RE, DEFAULT_TITLE

STATE_WORDS = {"wait": "ждёт меня", "stuck": "встало", "work": "в работе", "plan": "задумано"}
ORDER = list(STATE_WORDS)
DOTS = {"wait": "#e5484d", "stuck": "#f0b429", "work": "#3b82f6", "plan": "#6b7486"}
TABS = (("now", "Сейчас"), ("projects", "Проекты"), ("un", "Не разобрано"))
BASE_PROJECTS = ["Артикль", "HYDRA"]
ROW_H = 52


def rank(t: dict[str, Any]) -> tuple[int, int]:
    return (0 if t.get("urgent") else 1, ORDER.index(t["state"]) if t.get("state") in ORDER else 9)


def live(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [t for t in tasks if not t.get("done")]


def counts(tasks: list[dict[str, Any]]) -> tuple[int, int]:
    """(urgent, waiting for the owner) among sorted tasks — the pill."""
    mine = [t for t in live(tasks) if t.get("project")]
    return sum(bool(t.get("urgent")) for t in mine), sum(t.get("state") == "wait" for t in mine)


def _group(tasks: list[dict[str, Any]], key: str, empty: str) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for t in tasks:
        groups.setdefault(t.get(key) or empty, []).append(t)
    return [{"group": name, "tasks": ts} for name, ts in sorted(groups.items(), key=lambda kv: min(rank(t) for t in kv[1]))]


NO_LINE = "без линии"


def build_tasks(tasks: list[dict[str, Any]], tab: str = "now", project: str = "", line: str = "", page: int = 0, sel: Any = None,
                per: int = 6) -> dict[str, Any]:
    alive = live(tasks)
    sorted_ = [t for t in alive if t.get("project")]
    unsorted = [t for t in alive if not t.get("project")]
    now = sorted((t for t in sorted_ if t.get("urgent") or t.get("state") != "plan"), key=rank)
    n = {"now": len(now), "projects": len({t["project"] for t in sorted_}), "un": len(unsorted)}
    if tab == "now":
        rows: list[dict[str, Any]] = now
    elif tab == "un":
        rows = unsorted
    elif not project:
        rows = _group(sorted_, "project", "")
    elif not line:
        rows = _group([t for t in sorted_ if t["project"] == project], "line", NO_LINE)
    else:
        rows = sorted((t for t in sorted_ if t["project"] == project and (t.get("line") or NO_LINE) == line), key=rank)
    pages = max(1, (len(rows) + per - 1) // per)
    at = next((i for i, r in enumerate(rows) if "id" in r and r["id"] == sel), None)
    if at is not None:                    # the picked task stays on screen when its urgency or state moves it
        page = at // per
    page = min(max(page, 0), pages - 1)
    shown = rows[page * per:(page + 1) * per]
    picked = sel if at is not None else (shown[0].get("id") if shown else None)
    return {"tabs": [(k, label, n[k]) for k, label in TABS], "rows": shown, "total": len(rows), "page": page, "pages": pages, "sel": picked}


def meta_of(t: dict[str, Any], tab: str) -> str:
    chat = t.get("chat")
    if tab == "un":
        return "чат, проект не назван" if t.get("title") == DEFAULT_TITLE else "проект не назван"
    where = f"{t['project']} › {t.get('line') or NO_LINE}" if tab == "now" else ""
    src = f"чат «{chat.get('title') or chat['id'][:8]}»" if chat else "без чата"
    return " · ".join(x for x in (STATE_WORDS.get(t.get("state"), ""), where, src) if x)


def title_of(t: dict[str, Any], tab: str) -> str:
    chat = t.get("chat")
    if chat and t.get("title") == DEFAULT_TITLE:
        return chat.get("title") or DEFAULT_TITLE
    return t.get("title") or DEFAULT_TITLE


def continue_prompt(t: dict[str, Any], target: str) -> str:
    """First message for a new chat that continues this one (same wording as HydraContinueElsewhere in HYDRA)."""
    chat = t["chat"]
    cid = chat["id"]
    read = (f"Прежде чем отвечать, прочитай его по id инструментом Тота: thoth_read_chat(chat_id=\"{cid}\", from_msg=0, to_msg=0) покажет "
            "messages_total, затем прочитай последние 40 сообщений, а раньше — сколько нужно.") if target == "agent" else (
            f"Прежде чем отвечать, прочитай его по id через коннектор хаба: hub_call executor_chat_get(chat_id=\"{cid}\", from_msg=0, to_msg=0) "
            "покажет messages_total, затем прочитай последние 40 сообщений, а раньше — сколько нужно. Если подключён Тот, а не хаб: "
            "thoth_read_chat с тем же chat_id.")
    head = f"Чат: «{chat.get('title') or cid}»\nid: {cid}" + (f"\nАккаунт: {chat['account']}" if chat.get("account") else "")
    task = "" if t.get("title") == DEFAULT_TITLE else f"Задача: {t['title']}"
    return "\n\n".join(x for x in ("Продолжаем работу из прошлого чата ChatGPT.", head, task, read,
                                   "Сначала коротко назови, на чём там закончилось, чтобы я проверил, что это не устаревшая версия.",
                                   "Если прочитать не вышло, так и скажи: не восстанавливай содержание по догадке.") if x)


def cache_file() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Habibi" / "tasks-cache.json"


class TasksScreen:
    """State and drawing of the screen. `ui` is the widget's toolbox (canvas helpers and callbacks)."""

    def __init__(self, ui: Any):
        self.ui = ui
        self.tasks: list[dict[str, Any]] = []
        self.got_at: float | None = None
        self.online = True
        self.note = ""
        self.mode = "list"                      # list | continue | result | form | extract | intake
        self.tab, self.project, self.line, self.page, self.sel = "now", "", "", 0, None
        self.undo: dict[str, Any] | None = None
        self.where = "gpt"
        self.draft: dict[str, Any] = {}
        self.found: dict[str, Any] | None = None     # None = the model is still reading
        self.ticks: list[bool] = []
        self.asked = 0
        self.intake: dict[str, Any] = {"text": "", "project": "", "note": None, "busy": False}
        tk = ui.tk
        self.vars = {k: tk.StringVar() for k in ("title", "chat", "project", "line")}
        try:
            cached = json.loads(cache_file().read_text(encoding="utf-8"))
            self.tasks, self.got_at = cached["tasks"], cached["at"]
        except (OSError, ValueError, KeyError):
            pass

    # ---- hub -------------------------------------------------------------------------------------------------------------------------
    def fetch(self) -> None:
        demo = os.environ.get("OWNER_WIDGET_TASKS_FILE")      # demo/test hook: draw tasks from a file instead of the hub
        try:
            if demo:
                data = json.loads(Path(demo).read_text(encoding="utf-8"))
            else:
                with urllib.request.urlopen(self.ui.base + "/tasks.json", timeout=6) as r:
                    data = json.loads(r.read().decode("utf-8"))
            self.tasks, self.got_at, self.online = list(data["tasks"]), time.time(), True
        except (urllib.error.URLError, OSError, ValueError, KeyError):
            self.online = False
            return
        if not demo:
            try:
                cache_file().parent.mkdir(parents=True, exist_ok=True)
                cache_file().write_text(json.dumps({"at": self.got_at, "tasks": self.tasks}, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass

    def call(self, body: dict[str, Any], timeout: int = 15) -> dict[str, Any]:
        req = urllib.request.Request(self.ui.base + "/api/tasks", json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                     {"Content-Type": "application/json", "X-AIYE-Dashboard": "1", "Origin": self.ui.base}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return json.loads(exc.read().decode("utf-8"))
            except ValueError:
                return {"ok": False, "error": f"хаб: {exc.code}"}
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return {"ok": False, "error": f"хаб не отвечает: {exc}"[:120]}

    def write(self, body: dict[str, Any]) -> dict[str, Any]:
        r = self.call(body)
        self.note = "" if r.get("ok") else str(r.get("error") or "не сохранено")
        self.fetch()
        return r

    # ---- actions ---------------------------------------------------------------------------------------------------------------------
    def go(self, **changes: Any) -> None:
        self.__dict__.update(changes)
        self.ui.render()

    def task(self, tid: Any = None) -> dict[str, Any] | None:
        tid = self.sel if tid is None else tid
        return next((t for t in self.tasks if t["id"] == tid), None)

    def update(self, tid: Any, **fields: Any) -> None:
        self.undo = None
        self.write({"action": "update", "id": tid, **fields})
        self.ui.render()

    def finish(self, t: dict[str, Any]) -> None:
        if self.write({"action": "update", "id": t["id"], "done": True}).get("ok"):
            self.undo, self.sel = t, None
        self.ui.render()

    def restore(self) -> None:
        t, self.undo = self.undo, None
        if t and self.write({"action": "update", "id": t["id"], "done": False}).get("ok"):
            self.sel = t["id"]
        self.ui.render()

    def send(self) -> None:
        t = self.task()
        root = self.ui.root
        root.clipboard_clear()
        root.clipboard_append(continue_prompt(t, self.where))
        root.update()
        if self.where == "gpt" and not os.environ.get("OWNER_WIDGET_SHOT"):
            webbrowser.open("https://chatgpt.com/")
        self.go(mode="result")

    def new_form(self, t: dict[str, Any] | None = None) -> None:
        d = dict(t) if t else {"id": None, "title": "", "project": self.project or BASE_PROJECTS[0], "line": self.line, "state": "work",
                                "urgent": False, "chat": None}
        d.update(new_project=False, new_line=False, chat_was=(d["chat"] or {}).get("url", ""))
        self.draft, self.note = d, ""
        self.vars["title"].set("" if d["title"] == DEFAULT_TITLE else d["title"])
        self.vars["chat"].set(d["chat_was"])
        self.vars["project"].set("")
        self.vars["line"].set("")
        self.go(mode="form")

    def draft_fields(self) -> dict[str, Any]:
        d = self.draft
        line = self.vars["line"].get().strip() if d["new_line"] else d["line"]
        return {"title": self.vars["title"].get().strip() or DEFAULT_TITLE,
                "project": self.vars["project"].get().strip() if d["new_project"] else d["project"],
                "line": "" if line == NO_LINE else line, "state": d["state"], "urgent": d["urgent"]}

    def save(self) -> None:
        d, fields = self.draft, self.draft_fields()
        link = self.vars["chat"].get().strip()
        if link != d["chat_was"]:                    # an untouched link keeps the chat object with its title
            fields["chat"] = link
        if d["id"] is None:
            r = self.write({"action": "add", "tasks": [{**fields, "src": "ввод руками"}]})
            if r.get("ok"):
                self.sel = r["ids"][0]
        else:
            r = self.write({"action": "update", "id": d["id"], **fields})
        self.go(mode="list" if r.get("ok") else "form")

    def extract(self) -> None:
        m = CHAT_RE.search(self.vars["chat"].get())
        if not m:
            self.note = "Вставь ссылку вида chatgpt.com/c/<id>."
            self.ui.render()
            return
        self.asked += 1
        ticket, cid, box = self.asked, m.group(1).lower(), []
        threading.Thread(target=lambda: box.append(self.call({"action": "suggest", "chat_id": cid}, 620)), daemon=True).start()

        def wait() -> None:
            if ticket != self.asked or self.mode != "extract":
                return
            if not box:
                self.ui.root.after(500, wait)
                return
            self.found = box[0]
            self.ticks = [True] * len(self.found.get("items") or [])
            self.ui.render()
        self.go(mode="extract", found=None, note="")
        self.ui.root.after(500, wait)

    def add_found(self) -> None:
        fields = self.draft_fields()
        link = self.vars["chat"].get().strip()
        chat = self.draft["chat"] if link == self.draft["chat_was"] and self.draft["chat"] else link
        items = [{**i, "project": fields["project"], "line": fields["line"], "chat": chat, "src": "из последнего поста"}
                 for i, on in zip(self.found["items"], self.ticks) if on]
        r = self.write({"action": "add", "tasks": items})
        self.go(mode="list" if r.get("ok") else "extract")

    # ---- drawing ---------------------------------------------------------------------------------------------------------------------
    def header(self) -> None:
        ui = self.ui
        ui.rect(0, 0, ui.width, 40, ui.HD)
        if self.tab == "projects" and self.project and self.mode == "list":
            where = f"‹ {self.project}" + (f" › {self.line}" if self.line else "")
            ui.text(16, 20, ui.cut(where, ui.font(14, True), 200), ui.font(14, True), anchor="w", tag="up")
            ui.click("up", lambda: self.go(line="", page=0, sel=None) if self.line else self.go(project="", page=0, sel=None))
        else:
            ui.text(16, 20, "Задачи", ui.font(14, True), anchor="w")
        n, blocking = ui.human_count() if getattr(ui, "human_count", None) else (0, False)
        sig = f"Сигналы {n} ›" if n else "Сигналы ›"          # the hub's signals/logins/bugs stay one click away and say how many wait (owner 2026-12-26)
        for x, w, label, cmd, tag in ((196, 84, "+ задача", self.new_intake if self.online else None, "new"),
                                      (284, 108, sig, ui.human, "human"), (396, 36, "—", ui.fold, "fold")):
            ui.rect(x, 4, w, 32, ui.HD, tag)
            hot = tag == "human" and n
            ui.text(x + w // 2, 20, label, ui.font(12, bool(hot)), ("#ff8a8f" if blocking else "#f0b429") if hot else ui.MUTED if cmd else ui.OFF, "center", tag)
            if cmd:
                ui.click(tag, cmd)

    def chips(self, x: int, y: int, items: list[tuple[str, str]], current: Any, cmd: Any, tag: str, wrap: bool = False) -> int:
        ui, f, left = self.ui, self.ui.font(12), x
        for i, (value, label) in enumerate(items):
            label = ui.cut(label, f, 150)
            w = int(f.measure(label) / ui.scale) + 20
            if x + w > ui.width - 12:
                if not wrap:
                    break
                x, y = left, y + 32
            name, on = f"{tag}{i}", value == current
            ui.rect(x, y, w, 26, ui.BLUE if on else ui.BTN, name)
            ui.text(x + w // 2, y + 13, label, ui.font(12, on), ui.FG, "center", name)
            if cmd:
                ui.click(name, lambda v=value: cmd(v))
            x += w + 6
        return y + 26

    def entry(self, var: str, y: int) -> None:
        ui = self.ui
        ui.rect(16, y, ui.width - 32, 30, ui.FIELD, outline=ui.LINE)
        e = ui.tk.Entry(ui.cv, textvariable=self.vars[var], bg=ui.FIELD, fg=ui.FG, insertbackground=ui.FG, relief="flat", bd=0,
                        highlightthickness=0, font=ui.font(13))
        e.bind("<Control-KeyPress>", ui.clipboard_keys)
        e.bind("<Button-1>", lambda _e: e.focus_force())
        ui.cv.create_window(ui.P(24), ui.P(y + 15), window=e, anchor="w", width=ui.P(ui.width - 48))
        ui.widgets.append(e)

    def draw(self) -> None:
        self.header()
        {"list": self.draw_list, "continue": self.draw_continue, "result": self.draw_result, "form": self.draw_form,
         "extract": self.draw_extract, "intake": self.draw_intake}[self.mode]()

    def draw_list(self) -> None:
        ui, W = self.ui, self.ui.width
        per, top = (6, 76) if self.online else (5, 128)
        v = build_tasks(self.tasks, self.tab, self.project, self.line, self.page, self.sel, per)
        self.page, self.sel = v["page"], v["sel"]
        ui.rect(0, 40, W, 36, ui.HD)
        for i, (key, label, n) in enumerate(v["tabs"]):
            on, tag, x = key == self.tab, f"ttab{i}", i * W // 3
            ui.rect(x, 40, W // 3, 36, ui.BG if on else ui.HD, tag)
            if on:
                ui.rect(x, 73, W // 3, 3, ui.BLUE, tag)
            ui.text(x + W // 6, 57, f"{label}  {n}", ui.font(12, on), ui.FG, "center", tag)
            ui.click(tag, lambda k=key: self.go(tab=k, project="", line="", page=0, sel=None, undo=None))
        if not self.online:
            when = time.strftime("%d.%m %H:%M", time.localtime(self.got_at)) if self.got_at else "—"
            ui.rect(0, 76, W, 52, "#3a1f22")
            ui.text(16, 84, f"Хаб не отвечает. Это список на {when}, менять задачи нельзя.", ui.font(12), "#ffb4b8")
            ui.text(16, 102, "Открыть чат по ссылке можно.", ui.font(12), "#ffb4b8")
        for i, r in enumerate(v["rows"]):
            y, tag = top + i * ROW_H, f"trow{i}"
            on = "id" in r and r["id"] == v["sel"]
            ui.rect(0, y, W, ROW_H, ui.SEL if on else ui.BG, tag)
            if on:
                ui.rect(0, y, 4, ROW_H, ui.BLUE, tag)
            ui.rect(0, y + ROW_H - 1, W, 1, ui.LINE, tag)
            if "group" in r:
                ts = r["tasks"]
                urgent = sum(bool(t.get("urgent")) for t in ts)
                parts = [f"срочно: {urgent}"] if urgent else []
                parts += [f"{sum(t['state'] == s for t in ts)} {STATE_WORDS[s]}" for s in ORDER if any(t["state"] == s for t in ts)]
                dot = next(s for s in ORDER if any(t["state"] == s for t in ts))
                head, meta, hot = r["group"] + " ›", " · ".join(parts), bool(urgent)
                ui.click(tag, lambda n=r["group"]: self.go(page=0, sel=None, **({"line": n} if self.project else {"project": n})))
            else:
                dot, head, hot = r["state"], title_of(r, self.tab), bool(r.get("urgent"))
                meta = ("срочно · " if hot else "") + meta_of(r, self.tab)
                ui.click(tag, lambda k=r["id"]: self.go(sel=k, undo=None))
            ui.cv.create_oval(ui.P(13), ui.P(y + 14), ui.P(22), ui.P(y + 23), fill=DOTS[dot], outline="", tags=tag)
            ui.text(30, y + 7, ui.cut(head, ui.font(13, True), W - 46), ui.font(13, True), tag=tag)
            ui.text(30, y + 28, ui.cut(meta, ui.font(11), W - 46), ui.font(11), "#ff9ca1" if hot else ui.MUTED, tag=tag)
        if not v["rows"]:
            done_all = self.tab == "un"
            ui.text(W // 2, 210, "Всё разобрано" if done_all else "Задач пока нет", ui.font(15, True), anchor="center")
            ui.text(W // 2, 238, "Новые чаты без проекта появятся здесь" if done_all else "Добавь кнопкой «+ задача»", ui.font(11), ui.MUTED, "center")
        ui.rect(0, 388, W, 30, ui.DARK)
        first = v["page"] * per
        label = f"{first + 1}–{first + len(v['rows'])} из {v['total']}" if v["rows"] else "0 из 0"
        if self.note:
            label = ui.cut(self.note, ui.font(11), 310)
        elif self.undo:
            label = "Готово: " + ui.cut(title_of(self.undo, "now"), ui.font(11), 180)
        ui.text(W // 2 - (30 if self.undo else 0), 403, label, ui.font(11), "#ffb4b8" if self.note else ui.MUTED, "center")
        if self.undo:
            ui.rect(300, 388, 80, 30, ui.DARK, "undo")
            ui.text(340, 403, "Вернуть", ui.font(12, True), "#7ee2a8", "center", "undo")
            ui.click("undo", self.restore)
        for x, glyph, ok, step, tag in ((28, "‹", v["page"] > 0, -1, "tprev"), (W - 28, "›", v["page"] < v["pages"] - 1, 1, "tnext")):
            ui.rect(x - 28, 388, 56, 30, ui.DARK, tag)
            ui.text(x, 402, glyph, ui.font(20, True), ui.FG if ok else ui.OFF, "center", tag)
            if ok:
                ui.click(tag, lambda s=step: self.go(page=self.page + s, sel=None))
        t = self.task() if v["sel"] is not None else None
        if not t:
            if v["rows"]:
                ui.text(16, 430, "Выбери линию работы." if self.project else "Проект берётся из названия чата или проекта в ChatGPT.",
                        ui.font(11), ui.MUTED)
            ui.bar([("Открыть чат", None, True), ("Продолжить в…", None, False), ("Срочно", None, False), ("Готово", None, False)])
            return
        chat = t.get("chat")
        ui.paragraph(16, 424, title_of(t, self.tab), ui.font(13, True), ui.FG, W - 32, 2, 18, "edit")   # the title opens «Изменить»
        if self.online:
            ui.click("edit", lambda: self.new_form(t))
        if self.tab == "un":
            about = " · ".join(x for x in (t["title"] if chat else "без чата", chat and chat.get("account")) if x)
            ui.text(16, 466, ui.cut(about, ui.font(12), W - 32), ui.font(12), "#c9d1de")
            ui.text(16, 486, "Отнести к проекту — одним нажатием:", ui.font(11), ui.MUTED)
            items = [(p, p) for p in self.projects()] + [("+", "другой…")]
            self.chips(16, 506, items[:3] + items[-1:] if len(items) > 4 else items, None,
                       (lambda p: self.new_form(t) if p == "+" else self.update(t["id"], project=p)) if self.online else None, "assign")
        else:
            prov = f"из чата «{chat.get('title') or chat['id'][:8]}»" if chat else "без чата" + (f" · {t['src']}" if t.get("src") else "")
            ui.text(16, 464, ui.cut(f"{t['project']} › {t.get('line') or NO_LINE}", ui.font(12), W - 32), ui.font(12), "#c9d1de")
            ui.text(16, 484, ui.cut(f"{prov} · {t.get('date', '')}".rstrip(" ·"), ui.font(11), W - 32), ui.font(11), ui.MUTED)
            self.chips(16, 506, list(STATE_WORDS.items()), t["state"],
                       (lambda s: self.update(t["id"], state=s)) if self.online else None, "state")
        on = self.online
        ui.bar([("Открыть чат", (lambda: webbrowser.open(chat["url"])) if chat else None, True),
                ("Продолжить в…", (lambda: self.go(mode="continue", where="gpt")) if chat else None, False),
                ("Не срочно" if t.get("urgent") else "Срочно", (lambda: self.update(t["id"], urgent=not t.get("urgent"))) if on else None, False),
                ("Готово", (lambda: self.finish(t)) if on else None, False)])

    def projects(self) -> list[str]:
        return list(dict.fromkeys(BASE_PROJECTS + [t["project"] for t in live(self.tasks) if t.get("project")]))

    def option(self, y: int, h: int, title: str, sub: str, on: bool, cmd: Any, tag: str) -> None:
        ui = self.ui
        ui.rect(16, y, ui.width - 32, h, ui.SEL if on else (ui.BTN if cmd else "#2a303d"), tag)
        if on:
            ui.rect(16, y, 4, h, ui.BLUE, tag)
        ui.paragraph(28, y + (3 if h >= 56 else 6), title, ui.font(13), ui.FG if cmd else ui.OFF, ui.width - 56, 2 if h >= 56 else 1, 16, tag)
        ui.text(28, y + h - 18, ui.cut(sub, ui.font(11), ui.width - 56), ui.font(11), ("#c9d1de" if on else ui.MUTED) if cmd else ui.OFF, tag=tag)
        if cmd:
            ui.click(tag, cmd)

    def draw_continue(self) -> None:
        ui, t = self.ui, self.task()
        if not t or not t.get("chat"):
            self.mode = "list"
            self.draw_list()
            return
        chat = t["chat"]
        ui.text(16, 52, "Продолжить где-то ещё", ui.font(13, True))
        ui.text(16, 80, ui.cut(f"Чат «{chat.get('title') or chat['id'][:8]}»", ui.font(12), ui.width - 32), ui.font(12), "#c9d1de")
        for i, (key, title, sub, ready) in enumerate((("gpt", "Другой ChatGPT", "Откроется ChatGPT, текст поручения будет в буфере", True),
                                                      ("agent", "Claude Code, Codex, Cursor", "Текст поручения в буфер: прочитать чат через Тота", True),
                                                      ("claude", "Claude в браузере", "пока не сделано", False),
                                                      ("anti", "Antigravity", "пока не сделано", False))):
            self.option(104 + i * 52, 46, title, sub, ready and self.where == key, (lambda k=key: self.go(where=k)) if ready else None, f"where{i}")
        ui.text(16, 322, "Задача останется в списке.", ui.font(12), "#c9d1de")
        ui.bar([("Перенести", self.send, True), ("", None, False), ("", None, False), ("Назад", lambda: self.go(mode="list"), False)])

    def draw_result(self) -> None:
        ui, t = self.ui, self.task()
        ui.paragraph(16, 52, title_of(t, self.tab) if t else "", ui.font(13, True), ui.FG, ui.width - 32, 2, 18)
        ui.text(16, 112, "Текст поручения скопирован", ui.font(15, True), "#7ee2a8")
        body = ("Открылся ChatGPT в браузере. Нажми «Новый чат», вставь (Ctrl+V) и отправь." if self.where == "gpt"
                else "Вставь его первым сообщением в Claude Code, Codex или Cursor.")
        ui.paragraph(16, 146, body, ui.font(12), "#c9d1de", ui.width - 32, 4, 18)
        ui.paragraph(16, 230, "Черновик, который HYDRA создаёт сама, в виджет ещё не подключён.", ui.font(12), ui.MUTED, ui.width - 32, 3, 18)
        ui.bar([("К задачам", lambda: self.go(mode="list"), True), ("Ещё раз", self.send, False), ("", None, False),
                ("Назад", lambda: self.go(mode="continue"), False)])

    # ---- «+ задача»: paste a text of any length, send it to be sorted (owner 2026-12-26) -----------------------------------------------------
    def new_intake(self) -> None:
        self.intake.update(text="", project="", note=None, busy=False)
        self.go(mode="intake")

    def send_intake(self) -> None:
        it = self.intake
        if it["busy"]:
            return
        it["busy"], it["note"] = True, None
        box: list[dict[str, Any]] = []
        text, project, names = it["text"], it["project"], self.projects()
        threading.Thread(target=lambda: box.append(task_intake.submit(text, project, names, self.call)), daemon=True).start()

        def wait() -> None:
            if self.mode != "intake":
                return
            if not box:
                self.ui.root.after(400, wait)
                return
            r = box[0]
            it["busy"] = False
            self.fetch()
            if r["ok"]:
                self.go(mode="list", tab="now" if project else "un", note="")
            else:
                it["note"] = (False, r["note"])
                self.ui.render()
        self.ui.render()
        self.ui.root.after(400, wait)

    def draw_intake(self) -> None:
        ui, it = self.ui, self.intake
        ui.text(16, 48, "Текст на сортировку", ui.font(13, True))
        ui.text(16, 72, "Вставь заметку, переписку или документ любой длины, целиком.", ui.font(11), ui.MUTED)
        ui.rect(16, 94, ui.width - 32, 300, ui.FIELD, outline=ui.LINE)
        box = ui.tk.Text(ui.cv, bg=ui.FIELD, fg=ui.FG, insertbackground=ui.FG, relief="flat", bd=0, highlightthickness=0, font=ui.font(12),
                         wrap="word", undo=True, padx=2, pady=2)
        box.insert("1.0", it["text"])

        def sync(_e: Any = None) -> None:
            it["text"] = box.get("1.0", "end-1c")
            ui.cv.itemconfigure("intake_cnt", text=task_intake.counter(it["text"]))
        for ev in ("<KeyRelease>", "<<Paste>>", "<<Cut>>"):
            box.bind(ev, lambda _e: ui.root.after(30, sync))
        box.bind("<Button-1>", lambda _e: box.focus_force())
        box.bind("<Control-KeyPress>", ui.clipboard_keys)
        ui.cv.create_window(ui.P(22), ui.P(100), window=box, anchor="nw", width=ui.P(ui.width - 44), height=ui.P(288))
        ui.widgets.append(box)
        ui.root.after(80, box.focus_force)          # ready to paste at once
        ui.text(16, 402, task_intake.counter(it["text"]), ui.font(11), ui.MUTED, tag="intake_cnt")
        ui.text(16, 428, "Проект (необязательно): иначе разберётся при сортировке", ui.font(11), ui.MUTED)
        self.chips(16, 448, [("", "не знаю")] + [(p, p) for p in self.projects()][:5], it["project"],
                   lambda p: (it.update(project=p), ui.render()), "ip", wrap=True)
        note = it["note"]
        if it["busy"]:
            ui.paragraph(16, 512, "Сохраняю текст и отправляю в хаб…", ui.font(12), "#9fd0ff", ui.width - 32, 2, 18)
        elif note:
            ui.paragraph(16, 512, note[1], ui.font(12), "#ffb4b8", ui.width - 32, 3, 17)
        ready = len(it["text"].strip()) >= task_intake.MIN_CHARS and not it["busy"]
        ui.bar([("На сортировку", self.send_intake if ready else None, True), ("Из чата…", self.new_form, False),
                ("", None, False), ("Назад", lambda: self.go(mode="list"), False)])

    def draw_form(self) -> None:
        ui, d = self.ui, self.draft
        ui.text(16, 48, "Новая задача" if d["id"] is None else "Изменить задачу", ui.font(13, True))

        def put(**kv: Any) -> None:
            d.update(kv)
            ui.render()
        ui.text(16, 72, f"Название (пусто — «{DEFAULT_TITLE}»)", ui.font(12), ui.MUTED)
        self.entry("title", 90)
        ui.text(16, 130, "Проект", ui.font(12), ui.MUTED)
        if d["new_project"]:
            self.entry("project", 148)
        else:
            self.chips(16, 148, [(p, p) for p in self.projects()][:4] + [("", "не разобрано"), ("+", "другой…")], d["project"],
                       lambda p: put(new_project=True) if p == "+" else put(project=p, line=""), "fp", wrap=True)
        ui.text(16, 214, "Линия работы", ui.font(12), ui.MUTED)
        if d["new_line"]:
            self.entry("line", 232)
        else:
            lines = list(dict.fromkeys(t["line"] for t in live(self.tasks) if t.get("project") == d["project"] and t.get("line")))[:6]
            self.chips(16, 232, [(x, x) for x in lines] + [("+", "новая…")], d["line"],
                       lambda x: put(new_line=True) if x == "+" else put(line="" if d["line"] == x else x), "fl", wrap=True)
        ui.text(16, 330, "Состояние и срочность", ui.font(12), ui.MUTED)
        self.chips(16, 348, list(STATE_WORDS.items()), d["state"], lambda s: put(state=s), "fs")
        self.chips(16, 380, [("1", "срочно")], "1" if d["urgent"] else "", lambda _v: put(urgent=not d["urgent"]), "fu")
        ui.text(16, 418, "Чат (не обязательно): ссылка chatgpt.com/c/…", ui.font(12), ui.MUTED)
        self.entry("chat", 436)
        if self.note:
            ui.paragraph(16, 478, self.note, ui.font(12), "#ffb4b8", ui.width - 32, 3, 18)
        ui.bar([("Добавить" if d["id"] is None else "Сохранить", self.save, True), ("Из чата…", self.extract, False), ("", None, False),
                ("Отмена", lambda: self.go(mode="list", note=""), False)])

    def draw_extract(self) -> None:
        ui, found = self.ui, self.found
        ui.text(16, 52, "Задачи из последнего поста", ui.font(13, True))
        back = ("Назад", lambda: self.go(mode="form", note=""), False)
        if found is None:
            ui.paragraph(16, 90, "Локальная модель читает конец чата. Если она спит, загрузка занимает несколько минут.",
                         ui.font(12), "#c9d1de", ui.width - 32, 4, 18)
            ui.bar([("", None, False), ("", None, False), ("", None, False), back])
            return
        items = found.get("items") or []
        if not found.get("ok") or not items:
            ui.paragraph(16, 90, found.get("error") or "Незавершённых задач модель там не нашла.", ui.font(12), "#ffb4b8", ui.width - 32, 6, 18)
            ui.bar([("", None, False), ("", None, False), ("", None, False), back])
            return

        def tick(i: int) -> None:
            self.ticks[i] = not self.ticks[i]
            ui.render()
        for i, it in enumerate(items):
            mark = "☑ " if self.ticks[i] else "☐ "
            self.option(82 + i * 62, 56, mark + it["title"], STATE_WORDS[it["state"]], self.ticks[i], lambda k=i: tick(k), f"found{i}")
        ui.paragraph(16, 90 + len(items) * 62, self.note or "Это предложения локальной модели: в список попадёт только отмеченное.",
                     ui.font(12), "#ffb4b8" if self.note else "#c9d1de", ui.width - 32, 3, 18)
        n = sum(self.ticks)
        ui.bar([(f"Добавить {n}", self.add_found if n else None, True), ("", None, False), ("", None, False), back])

