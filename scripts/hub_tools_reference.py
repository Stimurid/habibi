"""Generate services/aiye-local-executor/HUB_TOOLS.md: every MCP tool of the hub with its one-line purpose.

Why (owner 2026-12-20): agents asked Proteus "how do I run CI on Mint / Habibi runners" and found nothing, so they guessed or
used GitHub-hosted runners. The reference is generated from the code (mcp_server.py), so it never drifts; Proteus points here
(entity.reference.hub_tools). Run after adding or renaming a tool:  python scripts/hub_tools_reference.py
"""
from __future__ import annotations

import ast
import sys
from collections import OrderedDict
from pathlib import Path

HUB = Path(__file__).resolve().parent.parent / "services" / "aiye-local-executor"
SRC = HUB / "mcp_server.py"
OUT = HUB / "HUB_TOOLS.md"

# group by name prefix after "executor_"; first match wins, the rest goes to "other"
GROUPS = OrderedDict([
    ("Задачи агентам (submit, статус, отчёт)", ("submit", "show", "list", "report", "why", "cancel", "rate", "stats", "route",
                                               "recommend", "models", "order", "job", "plan", "retry", "resume", "deliver")),
    ("CI на своих раннерах (Mint)", ("ci_",)),
    ("Команды и процессы на хостах (AORUS, Mint, ...)", ("host_", "proc_")),
    ("Локальные модели", ("local", "qwen")),
    ("Лимиты, провайдеры, гейты", ("budget", "limit", "gate", "provider", "quota", "slots")),
    ("Багрепорты", ("bug",)),
])

HEAD = """# Справка по инструментам Хабиби Хаба (генерируется)

Не править руками: `python scripts/hub_tools_reference.py` пересобирает файл из `services/aiye-local-executor/mcp_server.py`.
Proteus: `world resolve "справка хаба"` (entity.reference.hub_tools). Протокол вызывающего: `CALLER_PROTOCOL.md`.

## Как вызывать
- Из ChatGPT: два инструмента фасада, `hub_catalog` (список) и `hub_call`/`hub_read` с `operation=<имя ниже>`.
- Из OpenClaw/Гестии и локальных агентов: MCP-сервер `aiye-executor`, имена как ниже.
- Из терминала: `aiye-exec <команда>` (`aiye-exec --help`).
- Живой список у любого клиента: `hub_catalog` или список инструментов MCP-сервера. Если нужного действия нет в этой справке — сначала посмотри живой список.

## Жёсткие правила
- **CI только на своих раннерах на Mint через хаб.** GitHub-hosted раннеры не используются (не оплачены). В workflow `runs-on: [self-hosted, linux, aorus-ci]`; перед заказом, который запускает CI, вызови `executor_ci_runner_ensure(repo="owner/name")` — хаб сам поднимет или создаст раннер `mint-<repo>`. Python на Mint ставить через uv, не `actions/setup-python`.
- Делегирование CLI-агентам — только через хаб (`executor_submit` / `aiye-exec submit`), не прямым вызовом CLI.
- **Задачи человеку (владелец Owner) → `executor_google_tasks_write` (action=ensure/edit/complete, список `Арена`, стабильный `key` в notes).** Отдельный Google Tasks путь с собственным OAuth по дизайну (см. `GOOGLE_TASKS.md`). Не плодить параллельные «task-to-human» инструменты — одна точка.
- **Задачи агентам (Agentum, Hestia, …) → `executor_task_to_agent`.** Открывает gh issue в репе актора (если есть) и пишет Proteus-claim в его сущность с темой `proposed-task-<slug>-<date>`. Для акторов без публичной репы — только claim.
"""


def tools() -> list[tuple[str, str]]:
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    out = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name.startswith("executor_"):
            doc = (ast.get_docstring(node) or "").strip().splitlines()
            out.append((node.name, doc[0].strip() if doc else ""))
    return out


def group_of(name: str) -> str:
    short = name[len("executor_"):]
    for title, prefixes in GROUPS.items():
        if any(short.startswith(p) for p in prefixes):
            return title
    return "Прочее"


def render(items: list[tuple[str, str]]) -> str:
    buckets: "OrderedDict[str, list]" = OrderedDict((t, []) for t in [*GROUPS, "Прочее"])
    for name, line in items:
        buckets[group_of(name)].append((name, line))
    parts = [HEAD, f"\nВсего инструментов: {len(items)}.\n"]
    for title, rows in buckets.items():
        if rows:
            parts.append(f"\n## {title}\n")
            parts += [f"- `{n}` — {d}" if d else f"- `{n}`" for n, d in sorted(rows)]
    return "\n".join(parts) + "\n"


def main() -> int:
    items = tools()
    OUT.write_text(render(items), encoding="utf-8", newline="\n")
    print(f"{OUT} ({len(items)} tools)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
