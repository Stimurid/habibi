# aorus_llm — governance shell over LiteLLM

Тонкая Python-оболочка над [LiteLLM](https://github.com/BerriAI/litellm) с тремя слоями:

1. **Policy** — whitelist провайдеров / base_url, запрет raw-plaintext токенов, forbidden paid-API detection.
2. **Secrets** — только через Proteus `secret://` URI (`proteus.secrets.broker` → Windows Credential Manager).
3. **Run-record provenance** — каждый вызов пишет `aorus-llm-run.v0.4` JSON с SHA-256 промпта, metrics, verdict.

LiteLLM несёт весь zoo adapters (ollama, openai_compatible, anthropic, codex, …) — мы не пишем свои. Policy-слой гейтит что из них разрешено.

## Структура

- `src/aorus_llm/contract.py` — `RunRequest`, `RunResult`, `RunRecord` dataclasses
- `src/aorus_llm/policy.py` — whitelist, `PolicyViolation`
- `src/aorus_llm/secrets.py` — обёртка над `proteus.secrets.broker`
- `src/aorus_llm/profiles.py` — чтение `profiles.json` + `routing_tiers.yaml`
- `src/aorus_llm/providers.py` — конфиг-нормализаторы для каждого provider_family
- `src/aorus_llm/core.py` — `run(request) -> RunResult`
- `src/aorus_llm/cli.py` — `python -m aorus_llm run ...`
- `src/aorus_llm/routing_tiers.yaml` — T0-T5 tier → primary/fallback chain
- `src/aorus_llm/vocabulary.yaml` — field names из Agentum SHARED_LLM_CORE_SCHEMA

## Установка (dev)

```powershell
$py = "C:\Users\<user>\AppData\Local\Programs\Python\Python314\python.exe"
& $py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

## Запрет paid API

Hard allowlist по `base_url`:
- `127.0.0.1`, `localhost`, `[::1]`
- LAN: `192.168.*.*`, `10.*.*.*`
- TyumGU: `192.0.2.50`
- MiniMax, GigaChat (subscription exceptions, см. memory `feedback_minimax_subscription`)
- OpenClaw Gateway: `127.0.0.1:18789`

Всё остальное (OpenAI/Anthropic/302ai native) → `PolicyViolation`.

## Owner-gated providers: TyumGU Qwen, GigaChat (Max / Ultra), Anthropic API

| `--provider` | Модель | Гейт | Ключ |
|---|---|---|---|
| `tyumgu` | `qwen3.8-27b-w4a16-awq` (vLLM ТюмГУ) | `tyumgu` | `secret://llm/tyumgu/queue-token` |
| `gigachat` | `GigaChat-2-Max` | `gigachat` | `secret://llm/gigachat/auth-key` |
| `gigachat_ultra` | `GigaChat-3-Ultra` (отдельные лимиты) | `gigachat` | тот же |
| `anthropic_api` | `claude-sonnet-5-5`, кредиты Team-плана | `anthropic_api` | `secret://llm/anthropic/api-key` (ещё не создан) |

Проверено вживую 2026-10-11: tyumgu, gigachat, gigachat_ultra ответили. GigaChat требует CA-бандл
`C:\AI\llm\certs\aorus-llm-gigachat-ca-bundle.pem` (Russian Trusted Root/Sub CA). Гейт определяется
по модели/хосту, поэтому все варианты GigaChat за одним гейтом.

Все внешние провайдеры описаны в `profiles.json → remote_providers` и **закрыты по умолчанию**.
Вызов (`run --provider tyumgu|gigachat`, tier-цепочка T3 с tyumgu) проходит политику только пока
открыт гейт владельца. Гейт открывается **только по прямому указанию владельца**, на время, с причиной:

```powershell
aorus-llm gate status
aorus-llm gate open tyumgu --hours 2 --reason "LitOps batch по просьбе владельца"
aorus-llm gate close tyumgu
aorus-llm list-providers
aorus-llm run --provider tyumgu --prompt "..." --max-tokens 512 --timeout 120
```

- Состояние: `C:\AI\llm\provider-gates.json`, журнал всех открытий/закрытий: `provider-gates.log`.
- Гейт закрывается сам по истечении срока (по умолчанию 2 ч, максимум 24 ч).
- GigaChat гейтится и по хосту, и по префиксу модели `gigachat/` (LiteLLM ходит в Сбер без `base_url`).
- Ключи только через secret broker: `secret://llm/tyumgu/queue-token`, `secret://llm/gigachat/auth-key`.
- Это дисциплина, а не криптографическая защита: агент под тем же пользователем технически может открыть гейт, поэтому правило «только по указанию владельца» записано в AGENTS.md и Proteus.
- TyumGU ходит по открытому HTTP на публичный IP: токен и промпты идут без шифрования.

## Granularity: T0-T5 tiers

### HTTP profile chains and budget routing

An optional profile chain in `profiles.json` can specify `primary` and ordered
`fallback` entries. Each entry refers to an existing `remote_providers` key or
another local profile. For example:

```json
{"primary": {"provider": "first"}, "fallback": [{"provider": "second"}], "interchangeable": true}
```

The shell checks policy and owner gates before selecting candidates. With
`AIYE_HTTP_BUDGET_ROUTING=on` (default), an exhausted ledger provider is
skipped. Exhaustion is per provider and per window (`reserve_for`): Claude's
5-hour window keeps 30% by default, weekly 10%, everyone else 7%.
`AIYE_RESERVE_MODE=global` restores the single 7% cutoff; `AIYE_RESERVE_TOP`
overrides every window. `interchangeable: true` permits the remaining candidates to be sorted
by pressure; without it, the written order wins. Unknown budget data keeps the
written order. `AIYE_HTTP_BUDGET_ROUTING=off` preserves the written order and
does not read the ledger. Run records and results include `routing.chosen`,
`routing.skipped`, and `routing.mode`. This routing never opens a gate.

См. `routing_tiers.yaml` — шкала задач от локального поиска токенов (T0 на локальной Qwen4) до archive-level ревью (T4 на Opus 4.7).

## Тесты

```powershell
$env:PYTHONPATH = "src"; python -m pytest tests -q
```

The suite is hermetic with respect to the machine. `conftest.py` **in the package root**
(loaded before `tests/conftest.py`, so it runs before `aorus_llm` is imported) removes every
`AIYE_*` and `AORUS_*` variable from `os.environ`, and the autouse session fixture
`hermetic_env` keeps them away for the whole run and puts the caller's own values back at the
end. A test that needs one sets it itself with `monkeypatch.setenv`; the fixture only acts at
session start and session end, so per-test values are untouched.

Why (HUB-TEST-ENV-001, 2026-10-22): these tests inherit the environment of whoever starts
them, and the hub runs them with the supervisor's. The owner's burn setting
`AIYE_RESERVE_TOP=0.10` lowered `budget.exhausted_at()` to 0.90, so a cursor reading of
exactly 0.90 counted as exhausted and
`test_budget.py::test_order_keeps_table_when_healthy_and_bends_under_pressure` failed on
correct code — a green order reported as `TESTS_FAILED`. `tests/test_env_isolation.py` holds
the regression: it runs the whole suite again in a child process whose parent environment
carries the burn settings. The hub side of the same fix is `pipeline.sanitised_env` in
`services/aiye-local-executor`.

## Policy rules

- Любой API key должен быть `secret://` URI. Raw plaintext → `PolicyViolation`.
- MiniMax, GigaChat — subscription (НЕ paid API). Явно allowlisted.
- Changes to policy require memory-note update (see `~/.claude/projects/.../memory/feedback_*.md`).
