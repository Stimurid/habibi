# drive-fetch — Google Drive read-only body fetcher

Локальный headless-инструмент для получения authoritative body любого Google Drive объекта по stable provider ID. Нужен для FULL_READ acceptance runs (bootstrap-тесты Архивариуса, OpenClaw AIYE mount attempts).

**Не paid-API.** Google Drive API v3, scope `drive.readonly`, бесплатный free tier перекрывает наш use case.
**Не LLM.** Прямой fetch байтов, никаких моделей в цепи.

---

## 1. Setup — один раз (владелец, ~15 минут)

Всё делается тобой. Клод не может создать Google Cloud проект от твоего имени.

### Шаг 1.1 — Google Cloud Console

1. Открой https://console.cloud.google.com/
2. Верхняя панель → выбери или создай проект. Имя произвольное (например `aiye-drive-fetch`).
3. Слева → **APIs & Services** → **Library**. Найди «Google Drive API». **ENABLE**.
4. Слева → **APIs & Services** → **OAuth consent screen**.
   - User type: **External** (если ты не Workspace admin) или Internal.
   - App name: любое (`aiye-drive-fetch`), user support email — твой (owner@example.com), developer contact — тоже твой.
   - Scopes: жми **Add or Remove Scopes**, найди `.../auth/drive.readonly`, добавь. Save.
   - Test users: добавь свой Google-аккаунт (owner@example.com). Save.
   - App можно оставить в **Testing** режиме — publishing не нужен для personal use.
5. Слева → **APIs & Services** → **Credentials** → **+ CREATE CREDENTIALS** → **OAuth client ID**.
   - Application type: **Desktop app**.
   - Name: `aiye-drive-fetch-desktop`.
   - CREATE.
6. Скачай JSON («DOWNLOAD JSON» на карточке созданного client).

### Шаг 1.2 — Положить secret на место

Скачанный файл сохрани точно как:

```
C:\AI\llm\drive-fetch\client-secret.json
```

Не переименовывай.

### Шаг 1.3 — Один раз пройти consent

Из PowerShell:

```powershell
& 'C:\AI\llm\.venv\Scripts\python.exe' 'C:\AI\llm\drive-fetch\drive_fetch.py' --consent
```

Откроется браузер. Войди своим Google-аккаунтом (тем же что для Drive). Google предупредит что app «unverified» — это нормально для Desktop dev client, нажми **Advanced → Go to aiye-drive-fetch (unsafe)**. Подтверди scope `drive.readonly`. Вкладка скажет "The authentication flow has completed."

После этого `token.json` появится в `C:\AI\llm\drive-fetch\`. Refresh token живёт долго (7 дней в Testing режиме → published снимает лимит; для нашего use case пересогласия раз в неделю приемлемо, или publish в Google Cloud Console когда захочется).

**Готово.** Дальше carrier'ы вызывают fetch без твоего участия.

---

## 2. Использование

```powershell
# Получить markdown из Google Doc:
& 'C:\AI\llm\.venv\Scripts\python.exe' 'C:\AI\llm\drive-fetch\drive_fetch.py' --id 1ExampleDocIdExampleDocIdExampleDocId0000000 --mime md --out .\body.md

# Только метадата (без тела):
& 'C:\AI\llm\.venv\Scripts\python.exe' 'C:\AI\llm\drive-fetch\drive_fetch.py' --id <id> --meta-only

# В stdout (для pipe):
& 'C:\AI\llm\.venv\Scripts\python.exe' 'C:\AI\llm\drive-fetch\drive_fetch.py' --id <id> --mime md
```

Опции `--mime`: `md`, `txt`, `pdf`, `docx`, `html` для Google Docs; `raw` для не-gdoc файлов.

При `--out` выводится JSON receipt в stdout: `provider_id`, `name`, `mimeType`, `headRevisionId`, `modifiedTime`, `bytes`, `sha256`, `local_path`. Именно эти поля идут в BOOTSTRAP_MANIFEST согласно PATCH_AND_ACK_v03 §3.3.

---

## 3. Безопасность

- `client-secret.json` — не секрет в узком смысле (это OAuth client ID + client secret desktop-приложения), но не публикуй в repo или Drive. Держи в `C:\AI\llm\drive-fetch\` (вне G:\ sync).
- `token.json` — содержит refresh token. **Никогда не коммить и не кидай в Drive.** Локально `chmod 600` (best effort на Windows).
- Скрипт запрашивает только `drive.readonly`. Нельзя писать/удалять через этот токен даже если он украдён — только читать.
- Если revoke нужен: https://myaccount.google.com/permissions → найди `aiye-drive-fetch` → Remove access.

---

## 4. Что дальше — интеграция с carrier'ами

После successful setup:
- Line A запустит первый ARCHIVARIUS_BOOTSTRAP_TEST через `codex exec` с shell вызовами `drive_fetch.py` (см. `AORUS/results/ARCHIVARIUS_BOOTSTRAP_TEST_v01.md`).
- OpenClaw plugin для `drive_fetch` — отдельный шаг, когда bootstrap-test пройдёт и OpenClaw AIYE mount станет реальной задачей.

---

## 5. Troubleshooting

**"redirect_uri_mismatch"** — Desktop OAuth Client должен работать без regis. redirect URI (используется `http://localhost:<random>` через `run_local_server`). Если ошибка — проверь что Application type = **Desktop app** а не Web application.

**"access_denied" при consent** — забыл добавить свой email в Test users на OAuth consent screen. Верни на шаг 1.1.4.

**Токен истёк через неделю** — в Testing режиме refresh token живёт 7 дней. Варианты: (a) переpassить `--consent` раз в неделю; (b) в Google Cloud Console → OAuth consent screen → **PUBLISH APP**. Для personal Desktop app publishing без Google review — можно, но требует чуть больше внимания к consent screen тексту.

**"File not found" на fetch** — ID неверный или файл не расшарен с твоим аккаунтом. Проверь что открывается через docs.google.com/document/d/<id>/edit .

---

**Файлы после setup:**
```
C:\AI\llm\drive-fetch\
├── drive_fetch.py         (скрипт)
├── README.md              (этот файл)
├── client-secret.json     (ты кладёшь после шага 1.1)
└── token.json             (создаётся после --consent)
```

## drive_mcp.py — Drive tools for hub job agents (2026-11-26)

Stdio MCP server (stdlib JSON-RPC, no `mcp` package) that the hub attaches to job agents (claude/codex/cursor/opencode)
when a job mentions Google Drive (`services/aiye-local-executor/drive_tools.py`). Read tools use `token.json`
(drive.readonly): `drive_search`, `drive_get`, `drive_list_folder`, `drive_read`, `drive_download` (cache
`C:\AI\llm\aiye-executor\drive-cache`, one copy per file revision, hard links into the job, capped at 12 GB).
Edit tools (`drive_doc_replace_text`, `drive_doc_append_text`, `drive_sheet_update_values`, `drive_upload_file`) need
`token-write.json` (scope `drive`, gitignored), created ONCE by the owner: `python drive_mcp.py --consent-write`
(browser sign-in as the Drive owner). `python drive_mcp.py --selftest` prints OK when the read token works.
