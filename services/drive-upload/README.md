# drive-upload: загрузка файлов в Google Drive (scope drive.file)

Маленький загрузчик для AORUS. Отдельный OAuth-токен с правом **только** `https://www.googleapis.com/auth/drive.file`.
В модуле нет ни удаления, ни перемещения в корзину, ни смены прав доступа (это проверяет юнит-тест).

## Чем отличается от drive-fetch

| | drive-fetch | drive-upload |
|---|---|---|
| scope | `drive.readonly` | `drive.file` |
| что делает | читает любые файлы Drive | создаёт и обновляет файлы, видит только созданные приложением |
| токен | `services/drive-fetch/token.json` | `C:\Users\<user>\.secrets\drive-upload\token.json` (вне репозитория) |

`drive-fetch` не менялся. OAuth-клиент (`client-secret.json`) общий: читается из `services/drive-fetch/` на месте, не копируется и не печатается.

## Важное ограничение drive.file

Приложение видит и меняет только файлы, **созданные им самим** (точнее, любым токеном этого же OAuth-клиента: поэтому `list` показывает и файлы, загруженные раньше другими инструментами с этим клиентом). Файлы и папки владельца, созданные вручную, ему не видны, и класть в такую папку нельзя.

Рабочий порядок: `mkdir-root` создаёт папку `AORUS-uploads` в «Моём диске»; всё кладётся внутрь неё, подпапки создаёт приложение. Id корневой папки хранится в `C:\Users\<user>\.secrets\drive-upload\config.json` и используется по умолчанию, если не указан `--folder-id`.

## Команды

```powershell
cd C:\projects\aorus-ecosystem-live\services\drive-upload
$env:PYTHONUTF8='1'
python drive_upload.py auth                       # согласие в браузере (только drive.file); делает владелец
python drive_upload.py status                     # токен, scope, срок, без секретов
python drive_upload.py mkdir-root [--name AORUS-uploads]
python drive_upload.py upload <файл> [--folder-id ID] [--name NAME]
python drive_upload.py upload-dir <папка> [--folder-id ID] [--no-recursive]          # dry-run
python drive_upload.py upload-dir <папка> [--folder-id ID] --apply                   # реальная загрузка
python drive_upload.py list [--folder-id ID] [--limit N]
```

- `upload`: если файл с таким именем уже создан приложением в этой папке, он **обновляется**, дубль не создаётся.
- `upload-dir`: без `--apply` только показывает план. Подпапки воссоздаются; ничего не удаляется, зеркалирования нет.
- Тесты: `python -m unittest -v` (подставной клиент Drive, сети не нужно).

## Как отозвать доступ

1. https://myaccount.google.com/permissions : выбрать приложение и отозвать доступ.
2. Удалить `C:\Users\<user>\.secrets\drive-upload\token.json`.

Файлы, уже загруженные в Drive, остаются; удалять их можно только вручную в Drive.
