> **Расположение (2026-11-10):** код транскрайба живёт здесь, в `aorus-ecosystem-live\services\transcribe` (функция экосистемы). Рабочие данные (`jobs`, `staging`, `batches`, логи) остаются в `C:\AI\transcribe` — это корень данных (`_jobs.ROOT`).

# transcribe — универсальный локальный транскрипционный орган (AORUS)

Тонкий CLI-клиент над локальным Whisper-сервисом (`C:\AI\whisper-stt`,
`http://127.0.0.1:8787`). Всё исполнение — на этой машине, никаких paid-API
и никакого сетевого исхода за пределы `127.0.0.1`, кроме явных загрузок
источников (Google Drive, YouTube, HTTPS-URL).

Источник истины по машине: `C:\AI\llm\AGENTS.md`. Носитель модели и его
управление: `C:\AI\whisper-stt\{start,status,stop}.ps1`.

## Контракт

```
transcribe.py submit <source> [--language ru|auto] [--publish-to <folder_id>] [--title <name>]
transcribe.py run <job_id> [--force] [--cleanup-raw]
transcribe.py status <job_id>
transcribe.py list
transcribe.py health
```

`submit` печатает `job_id` и сохраняет manifest. `run` выполняет пайплайн
синхронно. Идемпотентность: `run` пропускает работу, если `transcript.txt` +
`transcript.json` уже есть и TXT > 1000 байт (снимается `--force`).

## Форматы источника

| Форма                       | Пример                                                              | Комментарий                                                            |
| --------------------------- | ------------------------------------------------------------------- | ---------------------------------------------------------------------- |
| локальный путь              | `C:\path\audio.flac`                                                | audio (wav/flac/mp3/m4a/ogg/opus/aac) или video (mp4/mkv/mov/webm/...) |
| `drive:ID[.ext]`            | `drive:1LilxJS26HZIu0oz5000hlTXQ5tl-iuwR.wav`                       | публичный Google Drive через `drive_range_download.py` (16-way Range)  |
| `yadisk:/path/file.mp3`     | `yadisk:/Расшифровки с программы/2026-09-30.mp3`                    | приватный Яндекс.Диск через OAuth (см. ниже)                           |
| `yadisk:https://disk.yandex.ru/d/...` | `yadisk:https://disk.yandex.ru/d/abcDEF`                  | публичная share-ссылка Яндекс.Диска, токен не нужен                     |
| `url:https://...`           | `url:https://example.com/audio.mp3`                                 | прямая HTTPS-загрузка через `urllib`                                   |
| `youtube:URL`               | `youtube:https://www.youtube.com/watch?v=XYZ`                       | требует `yt-dlp` на PATH; v1 — только audio-only FLAC                  |

Приватные Google Drive v1 не поддерживает — использовать Google Drive for Desktop
или авторизованный MCP-коннектор из Claude-сессии.

### Яндекс.Диск: setup

Приватный доступ (`yadisk:/path`) требует OAuth access token:

- Файл `%USERPROFILE%\.yadisk\token.json` (уже создан, ACL сужена до user + SYSTEM) содержит
  `{client_id, client_secret, access_token, account_hint, saved_at}`. Реально используется
  только `access_token`.
- Альтернатива: env `YADISK_TOKEN=y0_...` — перекрывает файл на время сессии.
- Отзыв: [oauth.yandex.ru](https://oauth.yandex.ru) → приложение → «Удалить».

Публичный доступ (`yadisk:https://...`) токена не требует.

## Пайплайн (стадии + состояния)

```
created → fetching → extracting → transcribing → qa → [publishing] → done
                                                       │
                                                       ├──→ awaiting_publish  (Drive OAuth не сконфигурирован)
                                                       └──→ failed            (любая стадия)
```

Каждая стадия пишет запись в `jobs/<id>/ledger.jsonl` (append-only) и
обновляет `jobs/<id>/status.json`.

## QA (перенесено из `transcribe_mps9_module2.py`)

- HTTP 200, JSON декодируется
- `model == "large-v3-turbo"`, `device == "cuda"`
- непустой `text`
- `duration ≥ 600` → `len(text) ≥ 1000`
- `duration ≥ 1800` → `len(text) ≥ 2000`
- `|reported - source| ≤ max(15, source*0.03)`
- `duration ≥ 600` → `segments ≥ 10`

При provale `run` записывает `failed_result.json` рядом с `qa.json` и
`status=failed`.

## Preflight (правило одного тяжёлого процесса)

`health` и первая стадия каждого `run` проверяют:

1. `GET /health` — `status=healthy`
2. `nvidia-smi` — свободной VRAM `≥ 5000 MiB` (перекрывает Whisper + запас)

Если свободной VRAM меньше — обычно параллельно работает Ollama или другой
CUDA-инференс. Правило AGENTS.md §2: не запускать одновременно Whisper и
тяжёлую LLM. Остановить конкурента, потом повторить.

## Хранение

```
C:\AI\transcribe\
  transcribe.py         # CLI
  _health.py            # preflight
  _jobs.py              # manifest/status/ledger
  _fetch.py             # local/drive/url/youtube
  _audio.py             # ffmpeg/ffprobe
  _stt.py               # multipart POST
  _qa.py                # правила
  _publish.py           # skeleton
  README.md
  jobs\
    <job_id>\
      manifest.json     # source + options
      status.json       # текущее состояние
      ledger.jsonl      # append-only phases
      raw\              # исходные и промежуточные медиа
      transcript.txt    # финал (UTF-8)
      transcript.json   # verbose_json целиком
      qa.json           # результат валидации
      failed_result.json  # только при qa fail
```

## Примеры

Смоук-тест:
```powershell
$py = 'C:\Users\<user>\AppData\Local\Programs\Python\Python314\python.exe'
& $py C:\projects\aorus-ecosystem-live\services\transcribe\transcribe.py health
$job = & $py C:\projects\aorus-ecosystem-live\services\transcribe\transcribe.py submit 'C:\AI\whisper-stt\testdata\smoke-ru.wav'
& $py C:\projects\aorus-ecosystem-live\services\transcribe\transcribe.py run $job
Get-Content -Encoding UTF8 "C:\AI\transcribe\jobs\$job\transcript.txt"
```

Публичный файл Google Drive:
```powershell
$job = & $py C:\projects\aorus-ecosystem-live\services\transcribe\transcribe.py submit 'drive:1LilxJS26HZIu0oz5000hlTXQ5tl-iuwR.wav'
& $py C:\projects\aorus-ecosystem-live\services\transcribe\transcribe.py run $job
```

Локальное видео (автоматически извлечёт audio через ffmpeg):
```powershell
$job = & $py C:\projects\aorus-ecosystem-live\services\transcribe\transcribe.py submit 'C:\path\lecture.mp4'
& $py C:\projects\aorus-ecosystem-live\services\transcribe\transcribe.py run $job --cleanup-raw
```

С публикацией в Drive-папку (v1: остановится на `awaiting_publish`, положит
TXT рядом, распечатает инструкцию):
```powershell
$job = & $py C:\projects\aorus-ecosystem-live\services\transcribe\transcribe.py submit 'C:\path\audio.wav' `
  --publish-to 17gRqrvn-SnZnpRFw76boQ4_tETHEhEmW `
  --title 'MPS9-M2-2026-09-20 — AORUS turbo'
& $py C:\projects\aorus-ecosystem-live\services\transcribe\transcribe.py run $job
```

## Границы v1

- **Google Drive publish** — только skeleton. `awaiting_publish` фиксирует
  `txt` + `destination_folder_id` + `title`. Реальная публикация:
  MCP-коннектор Drive из Claude-сессии, `Google Drive for Desktop`, или
  ручной import. v2: OAuth flow + `files.create` (mimeType=Google Doc) +
  верификация через `files.get`.
- **YouTube** — только audio-only. Fallback на субтитры (§12 хендофа) —
  v2.
- **Приватные Drive-файлы** — нужен авторизованный клиент, не рассматривается
  в v1.
- **Batch/parallel** — v1 запускает один `run` синхронно. Батч —
  внешний оркестратор (bash-цикл или OpenClaw skill), опирающийся на
  `job_id`.
- **Cleanup** — раздельный флаг `--cleanup-raw`. Публичные оригиналы в Drive
  никогда не трогаются.

## Возобновление

- `run` идемпотентен: пропускает завершённый job.
- `--force` перезапускает.
- Ledger `ledger.jsonl` — append-only; последняя строка показывает где
  споткнулись. `failed_result.json` (при QA fail) — исходный ответ Whisper
  для ручной инспекции.
- Аварийная остановка процесса Python: перезапустить `run <job_id>` — вернётся
  с ранней стадии; временные `raw/` могут остаться и будут перезаписаны.

## Связь с существующей инфраструктурой

- `_fetch.py` вызывает `C:\AI\whisper-stt\drive_range_download.py`
  через `.venv\Scripts\python.exe` того же whisper-stt.
- Логика QA — один-в-один с `C:\AI\whisper-stt\transcribe_mps9_module2.py:63-73`.
- Не мутирует `C:\AI\whisper-stt\mps9_module2\` и другие завершённые пакеты.
- Не переключает модели через HTTP: `large-v3` retired (см. финал
  `INSTALL_REPORT.md`), CLI использует только `whisper-1` alias.

## OpenClaw MCP (Шаг B — готов)

`mcp_server.py` — тонкая stdio-обёртка над этим CLI. Зарегистрирована в
`~\.openclaw\openclaw.json` как `mcp.servers.transcribe`.

```powershell
openclaw mcp list
openclaw mcp probe transcribe   # 6 tools
```

Tools: `transcribe_health`, `transcribe_submit`, `transcribe_run`,
`transcribe_status`, `transcribe_list`, `transcribe_preview`.

Контракт обёртки:
1. Только subprocess → `transcribe.py`; ffmpeg/whisper/QA не переносятся.
2. До `run` агент обязан звать `transcribe_health`; при `ok=false` — отказ.
3. `transcribe_run` держит `C:\AI\transcribe\.run.lock` (один run за раз).
4. Timeout в OpenClaw: `requestTimeoutMs=7200000` (2 ч) под длинные лекции.
5. Нет paid-API fallback. Publish Drive — отдельно после `awaiting_publish`.

Скил/промпт-обёртка поверх tools (триггеры «расшифруй…») — опциональный
follow-up; tools уже доступны любому OpenClaw-агенту с MCP.
