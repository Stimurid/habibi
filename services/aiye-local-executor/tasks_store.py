"""Owner task list: project -> line of work -> task (owner 2026-12-26). There are no «bookmarks»: a chat bookmark is a task with a chat attached.

One file <root>/state/tasks/tasks.json, one writer (the panel server: GET /tasks.json, POST /api/tasks). A chat is optional provenance.
The project is taken from the chat title; when it names none the task stays «не разобрано» (project ""). «suggest» reads the tail of a chat
(Thoth index) and asks the resident Qwen4 for candidate tasks: nothing is saved until the owner ticks them.
"""
from __future__ import annotations

import json
import os
import re
import threading
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA = "aiye.tasks.v1"
STATES = ("wait", "stuck", "work", "plan")          # ждёт меня · встало · в работе · задумано
DEFAULT_TITLE = "продолжить работу"
PROJECT_WORDS = (("Артикль", r"артикл|projectd"), ("HYDRA", r"hydra|гидр"))   # by name only; the atlas of lines comes later
CHAT_RE = re.compile(r"(?:chatgpt\.com|chat\.openai\.com)/(?:g/[^/]+/)?c/([0-9a-f]{8}-[0-9a-f-]{27})", re.I)
QWEN_URL = "http://127.0.0.1:8089/v1/chat/completions"
_lock = threading.Lock()


def path(root: Path) -> Path:
    return Path(root) / "state" / "tasks" / "tasks.json"


def load(root: Path) -> dict[str, Any]:
    try:
        d = json.loads(path(root).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"schema": SCHEMA, "next": 1, "tasks": []}
    if not isinstance(d.get("tasks"), list):          # a damaged file must stop writes, never be replaced by an empty list
        raise ValueError(f"{path(root)}: not a task file")
    return d


def _save(root: Path, d: dict[str, Any]) -> None:
    p = path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def project_of(title: str) -> str:
    return next((name for name, rx in PROJECT_WORDS if re.search(rx, str(title or ""), re.I)), "")


def view(root: Path) -> dict[str, Any]:
    with _lock:
        d = load(root)
    return {"schema": SCHEMA, "generated": datetime.now().isoformat(timespec="seconds"), "tasks": d["tasks"]}


def _text(v: Any, limit: int = 200) -> str:
    return " ".join(str(v or "").split())[:limit]


def chat_from(value: Any, title_of: Any = None) -> dict[str, str] | None:
    """A chat given as a link (or an already built dict) -> {id,title,account,url}."""
    if isinstance(value, dict) and value.get("id"):
        cid = _text(value["id"], 80)
        return {"id": cid, "title": _text(value.get("title")), "account": _text(value.get("account"), 60),
                "url": _text(value.get("url"), 300) or f"https://chatgpt.com/c/{cid}", "project_name": _text(value.get("project_name"), 80)}
    raw = _text(value, 300)
    if not raw:
        return None
    m = CHAT_RE.search(raw)
    if not m:
        raise ValueError("нужна ссылка вида chatgpt.com/c/<id>")
    cid = m.group(1).lower()
    title, account, project_name = (title_of or indexed_chat)(cid)
    return {"id": cid, "title": title, "account": account, "url": f"https://chatgpt.com/c/{cid}", "project_name": project_name}


def indexed_chat(cid: str) -> tuple[str, str, str]:
    """(title, account, ChatGPT project name) from the Thoth index."""
    try:
        import chat_memory_hub_tools as chatmem
        r = chatmem.chat_get(cid, "", 0, 0, "0", 500)
        return _text(r.get("title")), _text(r.get("source"), 60), _text(r.get("project"), 80)
    except Exception:  # noqa: BLE001 - an unindexed chat still makes a task, only without its title
        return "", "", ""


def _fields(req: dict[str, Any], title_of: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "title" in req:
        out["title"] = _text(req["title"]) or DEFAULT_TITLE
    for k in ("project", "line"):
        if k in req:
            out[k] = _text(req[k], 60)
    if "state" in req:
        if req["state"] not in STATES:
            raise ValueError("state")
        out["state"] = req["state"]
    for k in ("urgent", "done"):
        if k in req:
            out[k] = bool(req[k])
    if "chat" in req:
        out["chat"] = chat_from(req["chat"], title_of)
    return out


def act(root: Path, req: dict[str, Any], title_of: Any = None) -> dict[str, Any]:
    """add {tasks:[...]} | update {id, ...fields}. «Готово» is done=true and is reversible; nothing is ever deleted."""
    action = req.get("action")
    if action == "suggest":
        return suggest(str(req.get("chat_id") or ""))
    if action == "add":
        items = req.get("tasks")
        if not isinstance(items, list) or not 1 <= len(items) <= 100:
            raise ValueError("tasks")
        fields = [_fields(i, title_of) for i in items]        # outside the lock: may read the chat index
        with _lock:
            d = load(root)
            made = []
            for item, f in zip(items, fields):
                chat = f.get("chat")
                task = {"id": d["next"], "title": DEFAULT_TITLE, "project": project_of(f"{(chat or {}).get('title', '')} {(chat or {}).get('project_name', '')}"), "line": "", "state": "work",
                        "urgent": False, "done": False, "chat": None, "src": _text(item.get("src"), 120),
                        "date": _text(item.get("date"), 10) or datetime.now().strftime("%d.%m")}
                task.update(f)
                d["next"] += 1
                d["tasks"].append(task)
                made.append(task["id"])
            _save(root, d)
        return {"ok": True, "ids": made}
    if action == "update":
        fields = _fields({k: v for k, v in req.items() if k not in ("action", "id")}, title_of)
        with _lock:
            d = load(root)
            task = next((t for t in d["tasks"] if t["id"] == req.get("id")), None)
            if not task:
                raise ValueError("no such task")
            task.update(fields)
            _save(root, d)
        return {"ok": True, "task": task}
    raise ValueError("action")


def parse_suggestions(answer: str) -> list[dict[str, str]]:
    m = re.search(r"\[.*\]", answer or "", re.S)
    if not m:
        return []
    try:
        items = json.loads(m.group(0))
    except ValueError:
        return []
    out = []
    for i in items if isinstance(items, list) else []:
        title = _text(i.get("title") if isinstance(i, dict) else "", 140)
        if title:
            out.append({"title": title, "state": i.get("state") if i.get("state") in STATES else "plan"})
    return out[:4]


def suggest(chat_id: str, read: Any = None, ask: Any = None) -> dict[str, Any]:
    if not re.fullmatch(r"[0-9a-zA-Z_-]{8,80}", chat_id):
        return {"ok": False, "error": "у задачи нет чата"}
    if read is None:
        import chat_memory_hub_tools as chatmem
        read = chatmem.chat_get
    head = read(chat_id, "", 0, 0, "0", 500)
    total = int(head.get("total") or head.get("messages_total") or 0)
    if not total:
        return {"ok": False, "error": "чата нет в архиве Тота"}
    tail = read(chat_id, "", max(0, total - 3), total - 1, "0", 9000)
    post = "\n\n".join(f"{m.get('role')}: {m.get('text', '')}" for m in tail.get("messages") or [])[-9000:]
    prompt = ("Ниже конец рабочего чата. Назови до четырёх задач, которые из него остались незавершёнными. Только то, что прямо сказано; "
              "если незавершённого нет, верни []. Ответ: только JSON-массив объектов {\"title\": по-русски до 90 знаков, "
              "\"state\": \"wait\" (ждёт решения владельца) | \"stuck\" (застряло) | \"work\" | \"plan\"}.\n\n" + post)
    try:
        answer = (ask or _qwen)(prompt)
    except (OSError, ValueError, KeyError) as exc:
        return {"ok": False, "error": f"локальная модель не ответила: {exc}"[:160]}
    return {"ok": True, "items": parse_suggestions(answer), "messages": total}


def _qwen(prompt: str) -> str:
    body = json.dumps({"model": "qwen4-35b-a3b", "messages": [{"role": "user", "content": prompt}], "temperature": 0.2, "max_tokens": 700,
                       "chat_template_kwargs": {"enable_thinking": False}}).encode()
    with urllib.request.urlopen(urllib.request.Request(QWEN_URL, body, {"Content-Type": "application/json"}), timeout=600) as r:
        return json.loads(r.read().decode("utf-8"))["choices"][0]["message"]["content"]
