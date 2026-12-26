"""«Решить в …» for the owner widget (owner 2026-12-25): click a card, pick a solver, a working session opens in the right folder with the problem.

What is reliable (checked 2026-12-25): a NEW console window in the folder running `claude` / `codex` with an initial prompt (both accept [PROMPT]);
Cursor: open the folder, then the deep link cursor://anysphere.cursor-deeplink/prompt?text=… (verified 2026-12-25) opens «Create chat with prompt»; Cursor always asks the person to press «Create Chat» once (its own safety), so the text also goes to the clipboard as a fallback;
the hub (`aiye-exec submit`) is a separate, non-default option. Not used: claude:// deep links (folder/prompt parameters unverified).
The problem is written to a file and the agent is told to read it: no long or non-ASCII command line, no quoting traps. No secrets pass through here.
Pure parts (context_text, plan) are tested; launch() is the only part touching the system.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.parse
import time
from pathlib import Path
from typing import Any

HUB_REPO = r"C:\projects\aorus-ecosystem-live"
CTX_DIR = Path(os.environ.get("AIYE_EXECUTOR_ROOT", r"C:\AI\llm\aiye-executor")) / "owner-widget"
SOLVERS = [("claude", "Claude"), ("codex", "Codex"), ("cursor", "Cursor"), ("hub", "Хаб (aiye-exec)")]
DEFAULT_SOLVER = "claude"
CURSOR_SETTLE_S = 3.0
HUB_TICKET = "HUB-OWNER-QUEUE-001"      # the hub refuses an order without a work-line key; one line for everything ordered from the widget
_KINDS = {"login": "вход", "captcha": "капча", "alert": "сигнал хаба", "bug": "багрепорт"}


# ---- the order: who gets it, what it says, where it goes (owner 2026-12-26: «click, see what it is, see the text and the default recipient, press Send») ----
RECIPIENTS = [("auto", "Хаб: авто"), ("claude", "Claude"), ("codex", "Codex"), ("cursor", "Cursor"), ("opencode", "MiniMax"), ("agy", "Antigravity"), ("kimi", "Kimi")]
DEFAULT_RECIPIENT = "auto"
NOT_READY = {"kimi": "Kimi в хабе пока не настроен: оставлен в списке на будущее"}
ORDERS_FILE = CTX_DIR / "orders.json"
_BRANCH = re.compile(r"aiye/exec-[0-9a-f]{6,}")

# (pattern on the card text, what it is, good or bad) - plain words, written for the owner
EXPLAIN = [
    (re.compile(r"потратил .*токен", re.I), "Заказ потратил много токенов.", "Не авария; плохо, если это зацикливание."),
    (re.compile(r"не влит", re.I), "Работа агентов лежит в ветках aiye/exec-* и не влита в основную.", "Плохо, если так оставить: может потеряться."),
    (re.compile(r"не убран.*копи", re.I), "После задач остались папки-копии агентов (worktree).", "Не опасно, только место. Убирать, когда всё влито."),
    (re.compile(r"не отвечает источник|зеркал", re.I), "Источник текстов для Индаго (все его зеркала) не отвечает.", "Плохо: Индаго не найдёт тексты по этой линии. Лечит агент: найдёт живое зеркало."),
    (re.compile(r"лимит", re.I), "Дневной лимит провайдера почти исчерпан.", "Дальше задачи будут отказываться или уйдут к другому."),
]
KIND_EXPLAIN = {
    "bug": ("Жалоба агента: хаб работает не так, как задумано.", "Плохо, если повторяется."),
    "login": ("Вход в сервис слетел.", "Плохо: связанные задачи стоят, пока не войдёшь."),
    "captcha": ("Веб-чат остановился на капче.", "Плохо: задачи в него стоят; капчу решает только человек."),
}


def explain(card: dict[str, Any]) -> tuple[str, str]:
    """(what it is, good or bad) for a card, in plain words. Pure."""
    text = f"{card.get('do', '')} {card.get('title', '')}"
    for pat, what, verdict in EXPLAIN:
        if pat.search(text):
            return what, verdict
    return KIND_EXPLAIN.get(card.get("kind"), ("Сигнал хаба: подробности на панели.", "Хорошо это или плохо, зависит от причины: её и надо выяснить."))


def default_folder(card: dict[str, Any]) -> str:
    return target(card)[0]


def target(card: dict[str, Any]) -> tuple[str, str]:
    """(repo, ref): `<project>: ...` in the signal names a project under C:\\projects; exactly one branch named in it = the order goes into that branch. Pure but for isdir."""
    text = f"{card.get('do', '')} {card.get('why', '')}"
    repo = HUB_REPO
    m = re.match(r"\s*([\w.-]+):", str(card.get("do", "")))
    if m and (Path(r"C:\projects") / m.group(1) / ".git").exists():
        repo = str(Path(r"C:\projects") / m.group(1))
    branches = sorted(set(_BRANCH.findall(text)))
    return repo, (branches[0] if len(branches) == 1 else "")


FIXABLE = re.compile(r"не отвечает источник|зеркал|не влит|не убран.*копи|потратил .*токен", re.I)


def fixable(card: dict[str, Any]) -> bool:
    """A signal an agent can repair without the owner: the order is then the first button, not the hub panel."""
    return card.get("kind") == "alert" and bool(FIXABLE.search(f"{card.get('do', '')} {card.get('why', '')}"))


def default_task(card: dict[str, Any]) -> str:
    text, kind = f"{card.get('do', '')} {card.get('title', '')}", card.get("kind")
    if re.search(r"не отвечает источник", text, re.I):
        return (f"{card.get('do', '')}: {str(card.get('why', '')).split('. ')[0]}. Найди живое зеркало этого источника, добавь его в INSTANCES (indago_port/senses/exact_work.py) "
                "и в LANES (auth_registry.py), проверь probe_lane. VPN и сетевые настройки не трогать.")
    if re.search(r"не влит", text, re.I):
        return "Разберись с ветками агентов, не влитыми в основную: для каждой посмотри изменения и тесты, нужные влей без потери работы, ненужные оставь с пометкой. Ничего не удаляй мимо корзины."
    if re.search(r"не убран.*копи", text, re.I):
        return "Убери рабочие копии агентов, работа которых уже влита или сохранена. По каждой сначала проверь, что в ней нет несохранённых правок. Удалять только через корзину Windows."
    if re.search(r"потратил .*токен", text, re.I):
        m = re.search(r"od-[0-9a-f]+", text)
        return f"Разберись, почему заказ {m.group(0) if m else ''} потратил столько токенов: что он делал, был ли повтор или зацикливание, что изменить, чтобы не повторилось. Заказ не отменяй.".replace("  ", " ")
    if kind == "bug":
        link = (card.get("open") or {}).get("url", "")
        return f"Разберись с багом «{card.get('title', '')}»" + (f" ({link})" if link else "") + ": найди причину, исправь, проверь тестами, напиши что сделано."
    if kind == "login":
        return f"Выясни, почему слетел вход «{card.get('title', '')}» и как вернуть его без участия владельца (брокер входа login_open). Если нужен человек, назови один шаг."
    return "Разберись с этим сигналом: выясни причину и предложи или сделай исправление."


def _orders() -> dict[str, Any]:
    try:
        d = json.loads(ORDERS_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def orders() -> dict[str, Any]:
    """{card_id: {job, agent, at}}: what the widget has ordered (survives a widget restart)."""
    return _orders()


def _remember(card_id: str, job: str, agent: str) -> None:
    d = _orders()
    d[card_id] = {"job": job, "agent": agent, "at": int(time.time())}
    CTX_DIR.mkdir(parents=True, exist_ok=True)
    tmp = ORDERS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, ORDERS_FILE)


def submit(card: dict[str, Any], agent: str, task: str, repo: str = "", ref: str = "", run: Any = subprocess.run) -> dict[str, Any]:
    """Send the order to the hub (`aiye-exec submit`): {ok, note, job}. agent `auto` lets the hub choose."""
    if agent in NOT_READY:
        return {"ok": False, "note": NOT_READY[agent], "job": ""}
    if agent not in dict(RECIPIENTS):
        return {"ok": False, "note": f"неизвестный исполнитель: {agent}", "job": ""}
    repo = repo or target(card)[0]
    if not Path(repo).is_dir():
        return {"ok": False, "note": f"папка не найдена: {repo}", "job": ""}
    exe = shutil.which("aiye-exec")
    if not exe:
        return {"ok": False, "note": "aiye-exec не найден в PATH", "job": ""}
    try:
        ctx = write_context(card, task)
    except OSError as e:
        return {"ok": False, "note": f"не записать контекст: {e}", "job": ""}
    argv = [exe, "submit", "--agent", agent, "--kind", "code", "--repo", repo, *(["--ref", ref] if ref else []), "--prompt-file", str(ctx),
            "--ticket", HUB_TICKET, "--max-seconds", "900"]
    try:
        p = run(argv, capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "note": f"не отправилось: {e}", "job": ""}
    out = (p.stdout or "") + "\n" + (p.stderr or "")
    m = re.search(r"jx-[\w-]+", out)
    if p.returncode == 0 and m:
        _remember(str(card.get("id", "")), m.group(0), agent)
        return {"ok": True, "note": f"заказ отправлен: {m.group(0)}", "job": m.group(0)}
    return {"ok": False, "note": "хаб отказал: " + _hub_reason(out, p.returncode), "job": ""}


STATE_WORDS = {"QUEUED": "в очереди", "RUNNING": "в работе", "SUCCEEDED": "готово", "FAILED": "ошибка", "CANCELLED": "отменён"}


def state_word(state: str) -> str:
    return STATE_WORDS.get(str(state or "").upper(), str(state or "неизвестно").lower())


def context_text(card: dict[str, Any], task: str = "") -> str:
    """The problem as a short markdown brief: card text + where it came from. Pure."""
    op = card.get("open") or {}
    lines = [f"# Проблема от хаба: {card.get('title', '')}", "",
             f"- Вид: {_KINDS.get(card.get('kind'), card.get('kind', '?'))}", f"- Что показано владельцу: {card.get('do', '')}"]
    if card.get("why"):
        lines.append(f"- Подробности: {card['why']}")
    if card.get("source"):
        lines.append(f"- Источник: {card['source']}")
    if op.get("url"):
        lines.append(f"- Ссылка: {op['url']}")
    if card.get("age"):
        lines.append(f"- Висит: {card['age']}")
    lines += ["- Карточка: " + str(card.get("id", "")), "", "## Задача", task.strip() or default_task(card), "",
              "## Правила", "- Отвечай по-русски.", "- VPN (AmneziaVPN, kill switch, адаптер, маршруты) не трогать никогда.",
              "- Пароли, коды и капчи не вводить и не обходить; если нужен человек, скажи это одной строкой.",
              "- Сначала Proteus (`scripts/proteus-resolve.ps1`), потом файлы и команды. Перед шагом, меняющим входы или данные, сначала read-only проверка и вопрос."]
    return "\n".join(lines) + "\n"


def write_context(card: dict[str, Any], task: str = "", directory: Path | None = None) -> Path:
    d = directory or CTX_DIR
    d.mkdir(parents=True, exist_ok=True)
    p = d / (re.sub(r"[^\w.-]+", "_", str(card.get("id", "card")))[:60] + f"-{int(time.time())}.md")
    p.write_text(context_text(card, task), encoding="utf-8")
    return p


def prompt_for(ctx: Path) -> str:
    return f"Read the file {ctx} and solve the problem described there. Reply in Russian."     # ASCII: safe through cmd/.cmd shims


def plan(solver: str, folder: str, ctx: Path) -> list[str] | None:
    """argv for the solver, or None when it cannot be started (tool not found). Pure but for PATH lookup."""
    prompt = prompt_for(ctx)
    if solver == "claude":
        exe = shutil.which("claude")
        return [exe, prompt] if exe else None
    if solver == "codex":
        exe = shutil.which("codex")
        return [exe, prompt] if exe else None
    if solver == "cursor":
        exe = shutil.which("cursor")
        return [exe, folder] if exe else None
    if solver == "hub":
        exe = shutil.which("aiye-exec")
        return [exe, "submit", "--agent", "auto", "--kind", "code", "--repo", folder, "--prompt-file", str(ctx), "--ticket", HUB_TICKET, "--max-seconds", "900"] if exe else None
    return None


def _hub_reason(out: str, code: int) -> str:
    """The human sentence of an aiye-exec refusal: the `message` of its failure JSON, else the first `Error:` line."""
    for line in out.splitlines():
        if line.startswith("{"):
            try:
                msg = str(json.loads(line).get("message") or "")
            except ValueError:
                continue
            if msg:
                return msg.split(": ", 1)[-1][:200]
    first = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
    return (first[:200] or f"aiye-exec код {code}")


def cursor_exe(cli: str) -> str:
    """Cursor.exe next to the `cursor` shim (…\\resources\\app\\bin\\cursor.cmd): the .cmd shim would mangle %XX of a deep link."""
    exe = Path(cli).resolve().parents[3] / "Cursor.exe" if len(Path(cli).resolve().parents) > 3 else None
    return str(exe) if exe and exe.exists() else cli


def cursor_deeplink(ctx: Path) -> str:
    return "cursor://anysphere.cursor-deeplink/prompt?text=" + urllib.parse.quote(prompt_for(ctx))


def launch(card: dict[str, Any], solver: str, folder: str, task: str = "", run: Any = subprocess.Popen) -> dict[str, Any]:
    """Open the solver. Returns {ok, note, clipboard?}. `clipboard` is text the widget must copy (Cursor)."""
    if solver not in dict(SOLVERS):
        return {"ok": False, "note": f"неизвестный решатель: {solver}"}
    if not folder or not Path(folder).is_dir():
        return {"ok": False, "note": f"папка не найдена: {folder or '(пусто)'}"}
    try:
        ctx = write_context(card, task)
    except OSError as e:
        return {"ok": False, "note": f"не записать контекст: {e}"}
    argv = plan(solver, folder, ctx)
    if argv is None:
        return {"ok": False, "note": f"{dict(SOLVERS)[solver]} не найден в PATH"}
    try:
        if solver == "hub":
            p = subprocess.run(argv, capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            out = (p.stdout or "") + "\n" + (p.stderr or "")
            m = re.search(r"jx-[\w-]+", out)
            if p.returncode == 0 and m:
                return {"ok": True, "note": "заказ в хабе: " + m.group(0)}
            return {"ok": False, "note": "хаб отказал: " + _hub_reason(out, p.returncode)}
        if solver == "cursor":
            run(argv, cwd=folder, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))          # 1) the folder (new or existing window)
            time.sleep(CURSOR_SETTLE_S)
            run([cursor_exe(argv[0]), "--open-url", "--", cursor_deeplink(ctx)], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))   # 2) the prompt
        else:
            run(argv, cwd=folder, creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
    except (OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "note": f"не запустилось: {e}"}
    if solver == "cursor":
        return {"ok": True, "note": "Cursor открыт: в его окне нажми «Create Chat» (подтверждение Cursor, один клик). Текст ещё и в буфере", "clipboard": prompt_for(ctx) + "\n\n" + ctx.read_text(encoding="utf-8")}
    return {"ok": True, "note": "окно открыто, задача передана"}


if __name__ == "__main__":
    print(json.dumps({"claude": shutil.which("claude"), "codex": shutil.which("codex"), "cursor": shutil.which("cursor"), "aiye-exec": shutil.which("aiye-exec")}, indent=1))
