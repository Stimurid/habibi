"""«+ задача» of the owner widget: the owner pastes a text of any length (a note, a chat, a 100-page document) and sends it to be sorted.

The text is saved whole to a file, a placeholder row appears in the task list at once, and one hub order is submitted: the agent reads the file,
cuts it into separate tasks, files each under an existing project/line and adds them through the hub's own task API; the placeholder is then closed.
Pure helpers (pages, title, prompt) and one effectful function (submit); no new service.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

import owner_solvers as solvers

INBOX = solvers.CTX_DIR / "inbox"
CHARS_PER_PAGE = 2000
MIN_CHARS = 20


def pages(text: str) -> int:
    return max(1, round(len(text) / CHARS_PER_PAGE))


def counter(text: str) -> str:
    n = len(text.strip())
    return "вставь текст" if not n else f"{n:,} знаков · ≈ {pages(text)} стр.".replace(",", " ")


def placeholder_title(text: str, project: str = "") -> str:
    return f"Текст на сортировку · {pages(text)} стр." + (f" · {project}" if project else "")


def save(text: str, now: float | None = None) -> Path:
    INBOX.mkdir(parents=True, exist_ok=True)
    p = INBOX / f"intake-{time.strftime('%Y%m%d-%H%M%S', time.localtime(now or time.time()))}.md"
    p.write_text(text, encoding="utf-8")
    return p


def prompt(path: Path, placeholder_id: Any, project: str, projects: list[str], base: str = "http://127.0.0.1:8765") -> str:
    """The order text for the sorting agent. ASCII-safe rules first, the owner's words stay in Russian."""
    hint = f"Владелец указал проект: {project}. Все задачи из текста относятся к нему, линию определи по смыслу." if project else \
        "Проект не указан: определи по смыслу; если неясно, оставь project пустым (задача попадёт в «Не разобрано»)."
    return (
        f"Прочитай файл целиком: {path}\n"
        "Это текст владельца (заметка, переписка или документ). Раздели его на отдельные задачи, которые должен сделать или решить человек или агент.\n"
        f"{hint}\n"
        f"Существующие проекты: {', '.join(projects) or 'нет'}. Берёшь только существующие проекты и линии, новых не выдумывай.\n"
        "Каждой задаче: title (коротко, одна фраза), project, line (можно пусто), state (wait = ждёт решения владельца, stuck = встало, work = в работе, "
        "plan = задумано), urgent (true только если в тексте прямо сказано про срочность), src = \"из вставленного текста\".\n"
        f"Добавь задачи одним запросом: POST {base}/api/tasks, заголовки Content-Type: application/json, X-AIYE-Dashboard: 1, Origin: {base}, "
        'тело {"action":"add","tasks":[...]} (не больше 100 за раз). Потом закрой строку-заглушку: '
        f'{{"action":"update","id":{placeholder_id},"done":true}}.\n'
        "Ничего не выдумывай и не теряй: каждое решение, вопрос и поручение из текста должно попасть в какую-то задачу. Исходный файл не меняй и не удаляй. "
        "В конце напиши, сколько задач создано и что осталось неразобранным."
    )


def submit(text: str, project: str, projects: list[str], add_task: Callable[[dict[str, Any]], dict[str, Any]],
           order: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Save, add the placeholder, order the sorting. {ok, note, job?}. A failed order keeps the placeholder with the reason: nothing is lost."""
    text = text.strip()
    if len(text) < MIN_CHARS:
        return {"ok": False, "note": "Вставь текст: в нём слишком мало."}
    try:
        path = save(text)
    except OSError as exc:
        return {"ok": False, "note": f"Не сохранить текст: {exc}"}
    r = add_task({"action": "add", "tasks": [{"title": placeholder_title(text, project), "project": project, "state": "work", "src": f"вставлено · {path.name}"}]})
    if not r.get("ok"):
        return {"ok": False, "note": str(r.get("error") or "хаб не принял задачу"), "path": str(path)}
    pid = r["ids"][0]
    card = {"id": f"intake:{pid}", "kind": "intake", "title": "Текст на сортировку", "do": placeholder_title(text, project), "why": ""}
    res = (order or solvers.submit)(card, "auto", prompt(path, pid, project, projects), solvers.HUB_REPO)
    if not res.get("ok"):
        add_task({"action": "update", "id": pid, "state": "stuck", "title": placeholder_title(text, project) + " · не отправлено"})
        return {"ok": False, "note": f"Текст сохранён ({path.name}), заказ не ушёл: {res.get('note', '')}", "path": str(path)}
    add_task({"action": "update", "id": pid, "src": f"в сортировке · {res['job']}"})
    return {"ok": True, "note": f"Отправлено на сортировку: {res['job']}", "job": res["job"], "path": str(path), "id": pid}
