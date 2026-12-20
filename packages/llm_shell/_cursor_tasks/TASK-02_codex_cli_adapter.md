---
id: TASK-02
title: Codex CLI subprocess adapter — делегация tier=T1/T2 работ отсюда на Codex без Opus burn
action: EXECUTE
authorises:
  - packages/llm_shell/src/aorus_llm/providers/__init__.py  (новый)
  - packages/llm_shell/src/aorus_llm/providers/codex_cli.py  (новый)
  - packages/llm_shell/tests/test_codex_cli.py  (новый)
depends_on: []
report_to: packages/llm_shell/_cursor_tasks/RECEIPT-02_codex_cli_adapter.md
---

# TASK-02: Codex CLI adapter

## Goal

Codex CLI (`@openai/codex 0.157.1`, залогинен в <user>, OAuth ChatGPT subscription) — готовый headless carrier на этой машине. Нужен тонкий subprocess-adapter внутри aorus_llm, чтобы `RunRequest(override_model="codex-cli/auto", ...)` или `tier=T1/T2` при fallback на codex уводил вызов туда.

## Preconditions

- `codex exec --help` работает (verify first).
- Python 3.14 venv `.venv` готов (Phase 1.1).
- `aorus_llm.contract.RunRequest`, `aorus_llm.contract.RunResult` стабильны (НЕ менять).

## Steps

1. Создать `packages/llm_shell/src/aorus_llm/providers/__init__.py` (пустой).
2. Создать `packages/llm_shell/src/aorus_llm/providers/codex_cli.py` со следующим API:
   ```python
   def run_via_codex_cli(prompt: str, system: str | None, timeout_seconds: int,
                         max_tokens_hint: int | None = None) -> dict:
       """Returns dict with keys: text, exit_code, wall_seconds, stderr_tail.
       Raises CodexCLIError on timeout or missing binary."""
   ```
   Реализация:
   - Проверить `codex --version` первым (быстрый check).
   - Собрать command: `codex exec --skip-git-repo-check <merged_prompt>`.
     - Если `system`: merged_prompt = f"[SYSTEM]\n{system}\n\n[USER]\n{prompt}".
     - Если нет: merged_prompt = prompt.
   - subprocess.run c `timeout=timeout_seconds`, `capture_output=True`, `text=True`, `encoding='utf-8'`.
   - На `TimeoutExpired` — kill process group, raise `CodexCLIError("timeout")`.
   - Return dict.
3. В providers/__init__.py экспортировать: `from .codex_cli import run_via_codex_cli, CodexCLIError`.
4. Тесты в `tests/test_codex_cli.py`:
   - Unit: smoke of signature (import, type checks). Мocked subprocess.
   - Live (@pytest.mark.live): реальный вызов `codex exec "Say exactly: ok"` с timeout=120, assert text contains "ok".

## Acceptance

- `.venv/Scripts/python.exe -c "from aorus_llm.providers.codex_cli import run_via_codex_cli; print(run_via_codex_cli('Say exactly: ok', None, 90))"` печатает dict с непустым text.
- `pytest tests/test_codex_cli.py` — все не-live тесты PASS.
- `pytest tests/test_codex_cli.py -m live` — live-тест PASS (можно долго — до 90s cold).

## Report sections

- Код adapter'а (путь)
- Signature и return shape
- Что показал live smoke (text + wall_seconds)
- Deviations
- Blockers

## Границы

- НЕ интегрировать в `core.run()` — это сделает Opus в Phase 2.1. Твоя задача — только adapter + его тесты.
- НЕ менять `core.py`, `profiles.py`, `routing_tiers.yaml`.
- НЕ запрашивать у Codex ничего кроме короткого "Say exactly: ok" в smoke — не жечь квоту.
