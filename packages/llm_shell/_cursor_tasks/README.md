# Cursor Agent task queue

Этот каталог — очередь задач от Claude Code планировщика (Opus 4.7) к Cursor Agent исполнителю. Паттерн — тот же, что в [dedalum/_ops/PROTOCOL.md](../../../../projects/dedalum/_ops/PROTOCOL.md): планировщик пишет `TASK-NN_*.md`, исполнитель отвечает `RECEIPT-NN_*.md`.

## Как использовать (Cursor Agent side)

1. Открой Cursor в репо `C:\projects\aorus-ecosystem\`.
2. Ctrl+L → Agent mode.
3. Скажи:
   > Прочитай `packages/llm_shell/_cursor_tasks/README.md` и найди lowest-numbered `TASK-NN_*.md` без соседнего `RECEIPT-NN_*.md`. Выполни этот task строго по его scope / boundaries / acceptance. По завершению напиши `RECEIPT-NN_<slug>.md` в этом же каталоге: что сделано, какие файлы созданы/изменены, какие тесты прошли (команды + exit codes), какие deviations/блокеры. Остановись, не бери следующий task.

## Границы для Cursor Agent (hard)

- Работай **только** внутри `packages/llm_shell/` и каталогов, которые task явно разрешает (`authorises:` в frontmatter).
- **Не трогай** `core.py`, `policy.py`, `secrets.py`, `contract.py` — это Opus-зона (security-sensitive, API contract). Если task требует их модификации — остановись, напиши `RECEIPT-NN BLOCKED: нужна правка Opus-зоны`.
- **Не ставь** новые зависимости без явной инструкции в task. venv в `.venv/`, pin в `pyproject.toml`.
- **Не меняй** `profiles.json` в root `aorus-ecosystem/` без явного разрешения.
- **Не трогай** `~/.proteus/`, `~/.openclaw/`, никакие secret stores. `aorus_llm.secrets` — единственный путь.
- **Не комитть** ничего в git без явного запроса (`.git/` вне scope без указания).
- Запрет paid API (OpenAI/Anthropic/302ai) распространяется и на тебя — используй только локальные модели / подписочные (Cursor auto, Codex CLI через subprocess).

## Текущая очередь

Smock: `ls TASK-*.md` → каждый task содержит frontmatter с `id`, `title`, `action`, `authorises`, `report_to`, `depends_on`.
