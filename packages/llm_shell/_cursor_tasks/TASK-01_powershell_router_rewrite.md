> **ИСТОРИЧЕСКИЙ ДОКУМЕНТ, не инструкция.** Модели и команды ниже сняты; действующее — `services/aiye-local-executor/local_backends.py --list`.

---
id: TASK-01
title: Переписать router-shadow.ps1 и run-task.ps1 чтобы они маршрутизировали через aorus_llm shell
action: EXECUTE
authorises:
  - C:\projects\aorus-ecosystem\scripts\router-shadow.ps1
  - C:\projects\aorus-ecosystem\scripts\run-task.ps1
  - C:\projects\aorus-ecosystem\scripts\run-task-shell.ps1  (новый, если нужен)
depends_on: []
report_to: packages/llm_shell/_cursor_tasks/RECEIPT-01_powershell_router.md
---

# TASK-01: PowerShell router rewrite

## Goal

Сейчас `scripts/local-llm-run.ps1` вызывает Ollama HTTP напрямую, минуя aorus_llm shell. Нужно добавить новую точку входа `run-task-shell.ps1` (или модификация `run-task.ps1` с флагом `-UseShell`), которая вместо `local-llm-run.ps1` вызывает `python -m aorus_llm.cli run ...` через venv. Старые скрипты оставить работать (backward compat).

Также в `router-shadow.ps1` добавить output-поле `litellm_model` (помимо существующих `carrier`/`model`), чтобы downstream инструменты видели litellm-nameable строку.

## Preconditions

- `packages/llm_shell/.venv/Scripts/python.exe` существует (создан Phase 1.1).
- `python -m aorus_llm.cli run --help` работает.
- Ollama запущен (Test-NetConnection 127.0.0.1 11434).

## Steps

1. Прочитай `scripts/router-shadow.ps1` и `scripts/run-task.ps1` целиком.
2. В `router-shadow.ps1`: в `$candidates` каждому primary/alternative добавить поле `litellm_model` — для `local-ollama` это `"ollama_chat/<model>"`. Пример маппинга:
   - `local-ollama` + `qwen3.5:9b` → `ollama_chat/qwen3.5:9b`
   - `local-ollama` + `qwen2.5-coder:14b` → `ollama_chat/qwen2.5-coder:14b`
   - `local-ollama` + `phi4-mini:3.8b` → `ollama_chat/phi4-mini:3.8b`
   Обновить schema version до `router-shadow.v0.3`.
3. Создать `scripts/run-task-shell.ps1` — композиция router + aorus_llm shell:
   - `router-shadow.ps1` даёт решение.
   - Если `primary.carrier == 'local-ollama'`, вызвать `& C:\projects\aorus-ecosystem\packages\llm_shell\.venv\Scripts\python.exe -m aorus_llm.cli run --profile <mapped_profile> --prompt-file - --max-tokens <N> --timeout <N>` через pipe-in промпта.
   - Mapped profile — то же соответствие, что было в router-shadow:
     - kind='reasoning' или LongContext → profile='reasoning'
     - kind='code'/'code-review' → profile='code'
     - kind='structured' → profile='general'
     - kind='embedding' → profile='embedding'
     - default → profile='general'
   - Если `primary.carrier != 'local-ollama'` — печатать recommendation, НЕ исполнять (как сейчас в run-task.ps1 для subscription carriers).
4. Параметры run-task-shell.ps1: те же что у run-task.ps1 (`-Task`, `-Kind`, `-Sensitive`, `-LongContext`, `-Structured`, `-FastPath`, `-Prompt`, `-PromptFile`, `-NumPredict`, `-Temperature`, `-Scene`, `-Organ`, `-Sources`).
5. Preserve `run-task.ps1` как есть (не ломать). Пользователь сможет сравнить два пути.

## Acceptance

- `.\scripts\run-task-shell.ps1 -Task "test" -Kind reasoning -Prompt "Say exactly: ok"` — возвращает текст от Ollama через aorus_llm shell, пишет record в `C:\AI\llm\runs\<today>\<uuid>.json`.
- Record содержит `"schema": "aorus-llm-run.v0.4"` (новый формат, не старый `local-llm-run.v0.3`).
- `.\scripts\router-shadow.ps1 -Task "..." -Kind code -DryRun` возвращает JSON где у `primary` есть поле `litellm_model: "ollama_chat/qwen2.5-coder:14b"`.
- `.\scripts\run-task.ps1 -Task "test" -Kind reasoning -Prompt "ok"` всё ещё работает по старому пути (backward compat).
- `router-shadow.ps1` schema version обновлён на `v0.3`.

## Report sections

- Что сделано (команды, созданные/изменённые файлы)
- Live-smoke output обоих путей (shell и legacy)
- SHA-256 обоих изменённых PS-файлов до и после (для audit)
- Deviations
- Blockers (если есть)

## Границы

- НЕ менять `aorus_llm/core.py` и остальные Python-файлы (Opus-зона).
- НЕ ставить новые Python/PS-зависимости.
- НЕ коммитить ничего в git.
- Если router-shadow.v0.3 schema требует сопутствующих правок downstream — не делать их, пометить как блокер.
