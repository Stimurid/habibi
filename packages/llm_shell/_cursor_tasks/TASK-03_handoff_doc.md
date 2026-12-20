---
id: TASK-03
title: Handoff doc для следующей сессии любого carrier'а
action: EXECUTE
authorises:
  - packages/llm_shell/docs/HANDOFF_LLM_SHELL_v01.md
depends_on: [TASK-01]  # нужны итоги PS router rewrite для раздела "как вызывать"
report_to: packages/llm_shell/_cursor_tasks/RECEIPT-03_handoff_doc.md
---

# TASK-03: HANDOFF_LLM_SHELL_v01.md

## Goal

Следующий carrier (Claude Code / Codex CLI / Cursor + Kilo / OpenClaw agent), входящий в aorus_llm shell впервые, должен за 5 минут понять: что это, зачем, как вызвать, где смотреть run-records, что НЕ ломать, что в roadmap.

## Preconditions

- TASK-01 completed (RECEIPT-01 exists) — чтобы знать какие PS wrappers уже есть.
- Файлы `packages/llm_shell/src/aorus_llm/*.py`, `pyproject.toml`, `README.md`, `routing_tiers.yaml` на диске.

## Steps

Напиши `packages/llm_shell/docs/HANDOFF_LLM_SHELL_v01.md` со следующей структурой (адаптируй текст из прочтения файлов, не копипасть README):

```
# HANDOFF — aorus_llm shell v0.1

Дата: 2026-10-04 (или дата исполнения, если позже).
Адресат: следующий carrier, входящий в aorus_llm.

## 0. Что это за линия
...

## 1. Что уже стоит и работает
### 1.1 Shell MVP (Phase 1 complete)
### 1.2 Что из policy пропускается / отбивается
### 1.3 Профили и tier T0..T5 — где и что

## 2. Что уже РЕШЕНО (не переоткрывать)
- Не писать свои adapters поверх LiteLLM, свой shell только как governance.
- Secrets только через secret:// (Proteus WindowsCredentialManager).
- Agentum — донор vocabulary, не кандидат на реанимацию в этой линии.
- Routing gradation T0..T5 (см. routing_tiers.yaml).
- Time estimates в tool-call rounds × 1-2 min, не human-days (см. ~/.claude/CLAUDE.md § Reality clocks).

## 3. Границы этой линии (что НЕ делать)
...

## 4. Приятные проверки, чтобы убедиться что всё стоит
Powershell smoke-команды для: python -m aorus_llm.cli list-profiles / resolve-tier T0 / run.

## 5. TODO hot list (Phase 2 → M0)
- Phase 2.1: non-ollama providers в providers/ (TyumGU vLLM, MiniMax, OpenClaw-gateway, Codex CLI subprocess).
- Phase 2.2: PowerShell router уже сделан в TASK-01 (reference), осталось интегрировать с Phase 2.1 providers.
- Phase 2.3: fallback chain в core.run().
- Phase 3: CALIFORNIAN_ID migration — kind: aorus_llm_shell. M0 здесь.
- Phase 4: TyumGU plugin в profiles.json (OpenAI-compat по http://<PROVIDER_IP>:8088/v1).
- Phase 5A: Codex CLI как T1/T2 fallback — adapter готов в TASK-02, нужна интеграция в core.
- Phase 5B: cursor-agent CLI когда владелец доставит.

## 6. Открытые вопросы (НЕ в этой линии)
- Agentum ↔ Proteus/Архивариус integration — отдельная линия, не наша.
- MiniMax base_url точный — уточнить при Phase 2.1 (ALLOWED_SUBSCRIPTION_HOSTS в policy.py уже подготовлен).

## 7. Как продолжать
Первым делом — pytest, затем smoke resolve-tier, затем pick up next Phase.
```

## Acceptance

- Файл существует, читается без ошибок (`cat` / `Get-Content -Raw`).
- Содержит все 8 секций (0..7).
- Ссылается на реальные пути файлов (sanity: `grep -o '[a-z_]*\.py' | sort -u` даёт список существующих модулей).
- Не содержит TODO/FIXME/placeholder markers.

## Report sections

- Путь к созданному файлу
- Кол-во символов / слов
- Deviations от шаблона структуры (если были)
- Blockers

## Границы

- НЕ менять код в `src/`.
- НЕ создавать новые файлы кроме HANDOFF_LLM_SHELL_v01.md.
- НЕ копипастить README.md целиком — handoff это operational doc, а не продуктовый README.
