# Code search — найти функцию или операцию в любом репозитории владельца

Заказ владельца 2026-12-23/24. Индекс: `D:\AI\code-search\` (вне репозитория). Эмбеддинги только локальные (Ollama `bge-m3`),
движок векторов общий с Thoth (`thoth.chat_memory`, репозиторий OWNER/thoth).

```text
python cs.py search "обрезка аудио по паузам" [--repo nisaba] [--limit 8] [--mode hybrid|exact|semantic]
python cs.py search "убрать тишину" --also "trim silence"   # английская формулировка рядом сильно помогает
python cs.py get <id> [--context 20]     # текст фрагмента из git
python cs.py status | repos              # свежесть и реестр репозиториев
python cs.py sync [--only X] [--no-mirror] [--no-embed]
```

Агентам через хаб: `executor_code_search`, `executor_code_get`, `executor_code_status`.

## Что в индексе
- **Репозитории:** клоны в `C:\projects`, `D:\projects`, `C:\AI\llm`, домашней папке (только читаются) и голые копии всех
  не-форков аккаунта GitHub в `D:\AI\code-search\mirrors`. Свои — по списку владельцев `OWNERS` в `code_search/core.py`
  и репозитории без remote; чужой код не берётся.
- **Версии:** самая свежая основная ветка целиком; из веток, тронутых за 21 день, только то, что они изменили после
  ответвления. Незакоммиченное не видно.
- **Единица:** функция/класс из blob git; одинаковое содержимое считается один раз. Python разбирается `ast`, остальные
  языки — по строкам объявлений (грубее).
- **Коммиты:** сообщение и список файлов, до 3000 на клон.
- **Не берётся:** `node_modules`, `vendor`, `donors`, `dist`, `build`, файлы > 300 КБ, `.env`. Похожие на секреты строки
  заменяются на `[REDACTED]` (по шаблонам, это не гарантия).

## Обновление
Задача планировщика `AIYE-CodeSearch-Sync` раз в час: `pythonw cs.py sync --embed-seconds 1500 --log D:\AI\code-search\sync.log`.
Пересчитываются только новые blob.

## Тесты
`python -m unittest discover -s tests`

## Качество (2026-12-26, нужный файл в первой пятёрке)
`python eval/run.py hybrid [questions.tsv|holdout.tsv] [--also]`

| набор по 14 вопросов | только по-русски | с английской формулировкой |
|---|---|---|
| questions (на нём настраивалось) | 9 | 12 |
| holdout (новые вопросы) | 6 | 12 |
