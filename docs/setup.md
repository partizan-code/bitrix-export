# Настройка и запуск

[Все документы](README.md) · [Архитектура](architecture.md) · [Эксплуатация](operations.md)

## Окружение и доступ

Python 3.12, плоские модули в корне; пакетной сборки и CI нет.
Версии Python и uv закреплены в [mise.toml](../mise.toml).
Зависимости объявлены в [pyproject.toml](../pyproject.toml), точные версии
зафиксированы в [uv.lock](../uv.lock). uv создаёт и обслуживает `.venv/`;
mise только активирует готовое окружение и запускает задачи.
Проверку кода без вебхука, `.env` и рабочих данных выполняйте по
[инструкции изолированных тестов](testing.md).
Команды одинаковы для Windows, macOS и Linux и выполняются из корня проекта.
Установите [mise](https://mise.jdx.dev/getting-started.html), затем:

```text
mise trust
mise install
mise run setup
```

`setup` выполняет `uv sync --locked`: создаёт `.venv` и устанавливает
зависимости приложения и группу `dev` (Ruff) по lock-файлу.
Активация вручную и установка через pip не требуются. `UV_PYTHON` передаёт uv
интерпретатор mise, `UV_PYTHON_DOWNLOADS=never` запрещает uv скачивать отдельный Python.
Файл `.python-version` не нужен: версию задаёт mise, диапазон Python 3.12 — pyproject.
Если раньше использовался `venv/`, он не переносится и не удаляется;
новые команды используют `.venv/`.

Для добавления или удаления зависимости используйте `mise exec -- uv add <package>`
и `mise exec -- uv remove <package>`. После ручной правки pyproject выполните
`mise exec -- uv lock`, затем `mise run setup`. Сохраняйте pyproject и lock-файл
в Git вместе. Секреты и параметры локальной машины в них не добавляйте;
`mise.local.toml` исключён из Git. Для VS Code выберите интерпретатор
`.venv/Scripts/python.exe` на Windows или `.venv/bin/python` на macOS/Linux.

Основной запуск:

```text
mise run start
```

`requests` нужен для HTTP-запросов; `python-dotenv` — для загрузки секретов из `.env`;
`loguru` — для [файлового логирования](operations.md#логирование).
`aiogram` нужен для [Telegram-бота](operations.md#telegram-бот), APScheduler —
для ежедневной выгрузки в 21:00 по Europe/Minsk. Они устанавливаются вместе
с остальными зависимостями. `start` запускает `bot.py`; выгрузку запускают
кнопка бота и встроенное расписание. Задачи setup/test/lint бота не запускают.

Создайте входящий вебхук Bitrix24 с правами `crm`, `imopenlines`,
`telephony`, `user`; для задач добавьте `task`. Секреты храните в файле `.env`
рядом с `config.py`. При импорте `config.py` вызов `load_dotenv()` загружает
значения из этого файла:

```dotenv
B24_WEBHOOK=https://<portal>/rest/<user_id>/<secret>/
ASSEMBLYAI_API_KEY=<assemblyai_key>
```

Первый параметр обязателен для Bitrix, второй — для AssemblyAI. Вебхук даёт
доступ в пределах прав пользователя и scopes. Реальные значения не публикуйте.
Полный шаблон переменных — [.env.example](../.env.example). Для Google Drive
также нужны реквизиты OAuth Broker, описанные ниже. Окружение процесса имеет
приоритет над `.env`.
`PORTAL_URL` для ссылок карточек выводится из вебхука; в коде есть резервный адрес.

### Google Drive

#### ZIP карточек: новый файл после каждой выгрузки

После завершения локальной выгрузки готовый ZIP вида
`LEXS_выгрузка_из_Битрикс24_на_дату_2026_12_01_13_02.zip` автоматически
добавляется в папку `1y3h39SwSVNTc1XyEKxMnRAYPkdUnrPI-`.
В [config.py](../config.py) это включено через
`GOOGLE_DRIVE_SNAPSHOT_ENABLED=True`; папка задаётся
`GOOGLE_DRIVE_SNAPSHOT_FOLDER_ID`. Для отключения отправки карточек задайте
`GOOGLE_DRIVE_SNAPSHOT_ENABLED=False`.

Используются те же реквизиты OAuth Broker, тайм-аут и повторы, что описаны ниже.
Google-аккаунту Connection нужны права просмотра списка и добавления файлов в эту папку и
свободное место на Google Drive. Метод
[`files.create`](https://developers.google.com/workspace/drive/api/reference/rest/v3/files/create)
создаёт отдельный файл со следующим индексом из списка ZIP целевой папки.
Например, после `0031` архив получает имя
`05.0002.0002.0001.0032 LEXS_выгрузка_из_Битрикс24_на_дату_2026_12_01_13_02.zip`.
Правила нумерации и локального имени — в [описании формата](data.md#файлы-результата).
Существующие файлы не обновляются и не удаляются. Первый архив заранее создавать
не требуется. Загрузка идёт частями по 8 МиБ.

Этап независим от `SNAPSHOT_SQLITE_ENABLED` и `GOOGLE_DRIVE_ENABLED`:
ошибки импорта SQLite или отправки базы не блокируют отправку карточек.
Без нового ZIP (пустая выгрузка или `MAKE_SNAPSHOT_ZIP=False`) отправки нет.
Запуски с лимитами/ID тоже отправляют созданный ZIP. Частичный снимок с ошибками
отдельных сущностей отправляется с исходным `manifest.json`.

В `data/progress.json` этап — `google_drive_snapshot`, итог —
`google_drive_snapshot_status=uploaded/error`; при успехе также сохраняется
`google_drive_snapshot_file_id`. При ручном запуске бот показывает результат
отправки карточек отдельно от базы; по расписанию сообщает только об ошибках
в `ADMIN_ID`. При ошибке локальные ZIP и state/registry сохраняются,
успешный код локальной выгрузки не меняется; в `error.log` попадают только
тип исключения и HTTP-код. Следующий запуск отправит новый снимок;
автоматического повторного поиска и отправки прошлых ZIP нет.

#### SQLite: обновление существующего архива

После успешного импорта снимка в `data/sqlite3_snapshots.db` выгрузка создаёт
`export/database/snapshots_2026_11_26 15-00.zip` с одним файлом
`snapshots_2026_11_26 15-00.db`. Дата берётся из времени начала снимка в
`SNAPSHOT_TZ`; время на всех устройствах записывается как `ЧЧ-ММ`.
После атомарного сохранения ZIP удаляются остальные файлы непосредственно
в `export/database/`, включая старые ZIP, БД и их служебные файлы.
Вложенные каталоги не затрагиваются. Накопительная БД в `data/` сохраняется.

На Drive существующий файл обновляется через `files.update`: новое содержимое
и новое имя передаются в одном запросе. ID, ссылка, владелец и права сохраняются.
После подтверждения загрузки остальные архивы базы в этой папке удаляются
через `files.delete` без корзины; обновлённый файл сохраняется.
Распознаются прежнее имя `sqlite3_snapshots.zip`, имена
`snapshots_ГГГГ_ММ_ДД ЧЧ:ММ.zip` / `snapshots_ГГГГ_ММ_ДД ЧЧ-ММ.zip`
и точное имя загружаемого файла. Другие файлы и папки не затрагиваются.
При наличии одноимённого файла обновляется он, иначе — последний изменённый
архив базы. Старые имена с двоеточием поддерживаются для перехода на новый формат.
При неполном поиске или цикле пагинации изменений нет. Если архив не найден,
отправка завершается ошибкой: первый ZIP нужно загрузить от имени пользователя.

1. Используйте существующий Google Connection в OAuth Broker с фактически
   предоставленным scope `https://www.googleapis.com/auth/drive`.
   Google Drive API должен быть включён в проекте OAuth Client этого Connection.
2. Задайте в окружении или `.env` все пять значений из `.env.example`:
   `OAUTH_BROKER_URL` — внешний HTTPS origin без пути (порт 443 или без порта),
   `OAUTH_BROKER_CONNECTION_ID` — ID из 32 строчных hex-символов,
   `OAUTH_BROKER_API_KEY` — ключ с разрешением на этот Connection,
   `CLOUDFLARE_ACCESS_CLIENT_ID` и `CLOUDFLARE_ACCESS_CLIENT_SECRET` — реквизиты
   Cloudflare Access Service Token для внешнего API. Секреты не помещайте в URL.
3. Предоставьте Google-аккаунту Connection доступ к папке и существующему
   архиву базы. Если есть старые дубли, нужны права их удаления;
   для удаления в Shared Drive нужна роль `organizer`.
   `drive.file` не подходит этому сценарию поиска произвольных существующих
   архивов по Folder ID и отклоняется до обращения к Drive.

Ключ Service Account `key.json` и настройка `GOOGLE_DRIVE_CREDENTIALS_PATH`
больше не используются. Существующий файл ключа приложение не читает и не удаляет.

`GOOGLE_DRIVE_ENABLED=True` включает отправку базы; для отключения задайте `False`.
`GOOGLE_DRIVE_FOLDER_ID` указывает папку назначения, `GOOGLE_DRIVE_ARCHIVE_NAME`
задаёт шаблон имени ZIP (по умолчанию `snapshots_{stamp}.zip`).
`GOOGLE_DRIVE_TIMEOUT=60` ограничивает ожидание отдельного HTTP-запроса,
`GOOGLE_DRIVE_MAX_RETRIES=3` — повторы временных ошибок чтения списка и каждой
части загрузки и удаления старых архивов. Эти же настройки ограничивают запросы
Broker: не более `1 + GOOGLE_DRIVE_MAX_RETRIES` попыток на получение токена.
Повторяются транспортные сбои и HTTP 429/500/502/503/504 с задержками 1, 2, 4… с,
не более 60 с; числовой `Retry-After` учитывается с тем же пределом.
HTTP 401/403/409, redirects и некорректный ответ не повторяются.

Транспорт Drive создаётся через `googleapiclient.http.build_http()` с последующей
установкой `GOOGLE_DRIVE_TIMEOUT`. Штатная настройка исключает HTTP 308 из
`redirect_codes`: ответ `308 Resume Incomplete` обрабатывается как продолжение
[resumable upload](https://developers.google.com/workspace/drive/api/guides/manage-uploads#resumable),
в том числе без заголовка `Location`.

Credentials отправляет `POST /api/v1/connections/{connection_id}/token` без тела
с заголовками `Authorization: Bearer <api_key>`, `CF-Access-Client-Id`,
`CF-Access-Client-Secret`. Redirects запрещены; HTTP-ресурс закрывается после
каждой попытки. Проверяются HTTP 200, JSON, `Bearer`, совпадение Connection ID,
непустой токен, целый `expires_in` и массив `scopes` с полным `drive`.
Срок рассчитывается от начала запроса с запасом 30 с; google-auth дополнительно
обновляет credentials заранее. При истечении токена новый запрос идёт в Broker.
После Google 401 допускается только один refresh и повтор Drive-запроса:
Broker может вернуть тот же cached token и не поддерживает force-refresh.
Refresh token остаётся в Broker; bitrix-export хранит access token только в памяти.
Реквизиты Broker не передаются в Drive, ответы токена и секреты не логируются.
[Контракт Broker](https://github.com/partizan-code/oauth-broker/blob/main/docs/API.md),
[scopes Google Drive](https://developers.google.com/workspace/drive/api/guides/api-specific-auth).

SQLite backup снимает согласованную копию, включая зафиксированные данные WAL;
ZIP заменяется локально атомарно. Требуется свободное место под копию базы и ZIP.
Подкаталог `export/database/` отделяет ZIP базы от архивов карточек для Telegram.
Загрузка идёт частями по 8 МиБ. При ошибке загрузки старые архивы Drive не
удаляются; накопительная база, новый локальный ZIP и state/registry сохраняются.
При ошибке удаления загруженный архив остаётся на Drive, а неочищенные файлы
будут повторно обработаны при следующей отправке. В обоих случаях в
`data/progress.json` записывается `google_drive_status=error`,
при ручном запуске в Telegram выводится предупреждение, по расписанию — краткая
ошибка в `ADMIN_ID`; в `error.log` — тип ошибки и HTTP-код без
содержимого ответа Google. Следующая отправка обновит архив и повторит очистку.
При успехе статус — `uploaded`. Ошибка Drive не меняет код успешного завершения
локальной выгрузки. Без нового ZIP или при ошибке импорта SQLite загрузки базы нет.
Запуски с лимитами/ID также отправляют базу, если оба этапа включены.

При разовом вызове `google_api.upload_database` в отдельном Python-процессе
Loguru выводит в консоль (stderr) этапы копирования SQLite, сжатия, создания
клиента, поиска файла и процент загрузки каждой части, включая итоговые 100%.
При сбое сообщения Loguru содержат тип исключения и HTTP-код без ответа Google
и секретов; исключение передаётся вызывающему коду. Необработанное исключение
Python дополнительно выводит стандартным traceback. В штатном запуске через `run_cli`
эти сообщения попадают в общие файлы логов. Импорт логгера сам по себе
не загружает `config.py` или `.env`.
Итоговые 100% означают подтверждённое Drive завершение запроса; до подтверждения
процент ограничен 99%. Для ZIP меньше 8 МиБ обычно видны только 0% и 100%.

Отправка базы обновляет существующий файл и не вызывает `files.create`.
Первый архив должен быть создан пользователем с именем `sqlite3_snapshots.zip`
или `snapshots_ГГГГ_ММ_ДД ЧЧ-ММ.zip` и доступен Google-аккаунту Connection.
[Ограничение Google](https://developers.google.com/workspace/drive/api/guides/folder),
[обновление файла](https://developers.google.com/workspace/drive/api/reference/rest/v3/files/update),
[удаление файла](https://developers.google.com/workspace/drive/api/reference/rest/v3/files/delete),
[загрузка частями](https://developers.google.com/workspace/drive/api/guides/manage-uploads).

#### Разовая отправка без выгрузки Bitrix24

Выполняйте разовую отправку после завершения работающей выгрузки. Пример ниже
берёт накопительную базу из `SNAPSHOT_SQLITE_PATH` (`data/sqlite3_snapshots.db`),
упаковывает её экспортную копию и обновляет существующий архив в целевой папке Drive.
Остальные файлы в `export/database/` удаляются после успешной архивации;
если передать исходную БД из этого каталога, она тоже будет удалена.
Исходная БД должна существовать: при отсутствии `data/sqlite3_snapshots.db`
вызов завершится `FileNotFoundError` до обращения к Drive. Наличие готового ZIP
не заменяет исходную БД для `upload_database`.

Из корня проекта в bash/zsh на macOS/Linux:

```bash
mise exec -- uv run --no-sync python -B - <<'PY'
from pathlib import Path
import config
from export_llm import ExportContext
from google_api import upload_database

folder = Path(config.EXPORT_DIR) / "database"
ctx = ExportContext()
file_id = upload_database(
    Path(config.SNAPSHOT_SQLITE_PATH),
    folder / config.GOOGLE_DRIVE_ARCHIVE_NAME.format(stamp=ctx.database_stamp),
    broker_url=config.OAUTH_BROKER_URL,
    connection_id=config.OAUTH_BROKER_CONNECTION_ID,
    api_key=config.OAUTH_BROKER_API_KEY,
    cf_access_client_id=config.CLOUDFLARE_ACCESS_CLIENT_ID,
    cf_access_client_secret=config.CLOUDFLARE_ACCESS_CLIENT_SECRET,
    folder_id=config.GOOGLE_DRIVE_FOLDER_ID,
    timeout=config.GOOGLE_DRIVE_TIMEOUT,
    retries=config.GOOGLE_DRIVE_MAX_RETRIES,
)
print(f"Загружено успешно. ID файла: {file_id}")
PY
```

В Windows PowerShell тот же Python-код между маркерами `PY` передайте через
here-string: `@'` на отдельной строке, затем код, затем
`'@ | mise exec -- uv run --no-sync python -B -` на отдельной строке.

Команда использует Broker и настройки из config, вызывает Google Drive API
и обновляет/переименовывает файл с удалением старых дублей. Bitrix24, AssemblyAI и бот не запускаются;
state/registry и `progress.json` не обновляются. Прямой вызов функции отправляет
архив независимо от `GOOGLE_DRIVE_ENABLED`: этот флаг проверяется в `sync.py`.
`--no-sync` использует уже установленное окружение без изменения зависимостей.
ZIP остаётся локально для повторной отправки. Для отправки готового ZIP без
новой архивации доступны `create_drive_service` и `replace_archive` из
[google_api.py](../google_api.py); клиент нужно закрывать через `contextlib.closing`.
`replace_archive` использует имя переданного локального ZIP: если передать
`sqlite3_snapshots.zip`, на Drive будет установлено это же имя. Дату формирует
вызывающий код, как в примере выше; сама функция новое имя не генерирует.

#### Проверка переименования существующего файла

Команда ниже проверяет только изменение имени через `files.update`:
не загружает содержимое, не читает SQLite и не удаляет файлы. Она использует
Broker из config и явно заданную `TEST_GOOGLE_DRIVE_FOLDER_ID` из окружения.
Для приёмки используйте отдельную тестовую папку по инструкции ниже.
Поиск допускает исходное и тестовое имя; при отсутствии файла, дублях или
неполной странице переименование не выполняется.

Из корня проекта в bash/zsh на macOS/Linux:

```bash
mise exec -- uv run --no-sync python -B - <<'PY'
from contextlib import closing
import os

import config
from google_api import create_drive_service

target_name = "sqlite3_snapshots_test.zip"
folder_id = os.environ["TEST_GOOGLE_DRIVE_FOLDER_ID"]

with closing(create_drive_service(
    broker_url=config.OAUTH_BROKER_URL,
    connection_id=config.OAUTH_BROKER_CONNECTION_ID,
    api_key=config.OAUTH_BROKER_API_KEY,
    cf_access_client_id=config.CLOUDFLARE_ACCESS_CLIENT_ID,
    cf_access_client_secret=config.CLOUDFLARE_ACCESS_CLIENT_SECRET,
    timeout=config.GOOGLE_DRIVE_TIMEOUT,
    retries=config.GOOGLE_DRIVE_MAX_RETRIES,
)) as service:
    response = service.files().list(
        q=(
            f"'{folder_id}' in parents "
            "and trashed = false "
            "and (name = 'sqlite3_snapshots.zip' "
            "or name = 'sqlite3_snapshots_test.zip')"
        ),
        fields="files(id,name),nextPageToken,incompleteSearch",
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
    ).execute(num_retries=config.GOOGLE_DRIVE_MAX_RETRIES)

    matches = response.get("files", [])
    if (len(matches) != 1 or response.get("nextPageToken")
            or response.get("incompleteSearch")):
        raise SystemExit(
            f"Ожидался один архив, найдено: {len(matches)}. "
            "Переименование не выполнено."
        )

    result = service.files().update(
        fileId=matches[0]["id"],
        body={"name": target_name},
        fields="id,name,webViewLink",
        supportsAllDrives=True,
    ).execute(num_retries=config.GOOGLE_DRIVE_MAX_RETRIES)

    print("Имя на Drive:", result["name"])
    print("ID:", result["id"])
    print("Ссылка:", result.get("webViewLink", "не предоставлена"))
PY
```

Имя в выводе — подтверждённый Google результат. После проверки замените
`target_name` на `"sqlite3_snapshots.zip"` и повторите команду: это вернёт
исходное имя с сохранением ID и содержимого. До восстановления имени
штатный поиск архивов не распознаёт `sqlite3_snapshots_test.zip`.
Для PowerShell передайте Python-код через here-string, как описано выше.

#### Безопасная проверка OAuth Broker на тестовой папке

Это ручная проверка с реальными запросами; автоматически тесты её не выполняют.
Не запускайте `sync.py` и не меняйте производственный `config.py`/`.env`.

1. Создайте отдельную пустую папку Drive. Предпочтителен тестовый Google-аккаунт
   и отдельный Connection с полным `drive`; ключ Broker должен иметь доступ к
   этому Connection. Ключ не ограничивает Google-токен конкретной папкой.
2. Вручную загрузите в эту папку синтетический ZIP с именем
   `sqlite3_snapshots.zip` и запишите его File ID. Для проверки очистки можно
   добавить второй искусственный ZIP `snapshots_2026_01_01 00-00.zip` и
   посторонний `keep.txt`. Рабочие архивы не копируйте.
3. В отдельном процессе задайте пять переменных Broker из `.env.example`
   и `TEST_GOOGLE_DRIVE_FOLDER_ID` с ID тестовой папки. Пример ниже читает только
   окружение, не импортирует config и не загружает `.env`.
4. Выполните код через `mise exec -- uv run --no-sync python -B -`
   (bash/zsh heredoc или PowerShell here-string, как выше). Он создаёт
   искусственную SQLite во временном каталоге и заменяет только тестовый архив:

```python
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from google_api import upload_database

with TemporaryDirectory(prefix="drive-acceptance-") as temporary:
    root = Path(temporary)
    database = root / "sample.db"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE sample (message TEXT)")
        connection.execute("INSERT INTO sample VALUES ('Тест OAuth Broker')")
    file_id = upload_database(
        database,
        root / "export" / "snapshots_2026_01_02 00-00.zip",
        broker_url=os.environ["OAUTH_BROKER_URL"],
        connection_id=os.environ["OAUTH_BROKER_CONNECTION_ID"],
        api_key=os.environ["OAUTH_BROKER_API_KEY"],
        cf_access_client_id=os.environ["CLOUDFLARE_ACCESS_CLIENT_ID"],
        cf_access_client_secret=os.environ["CLOUDFLARE_ACCESS_CLIENT_SECRET"],
        folder_id=os.environ["TEST_GOOGLE_DRIVE_FOLDER_ID"],
        timeout=60,
        retries=3,
    )
    print("Подтверждённый File ID:", file_id)
```

5. Сверьте File ID с записанным: он должен сохраниться. Скачайте тестовый ZIP,
   проверьте имя БД и строку `Тест OAuth Broker`; имя файла должно измениться,
   тестовый дубль — удалиться, `keep.txt` — сохраниться. Повторите отправку:
   новый файл не должен появиться. Проверки refresh/401/ошибок без воздействия
   на Broker выполняются моками в `test_google_api.py`.
6. После проверки удалите только созданные тестовые артефакты средствами Drive.

#### Диагностика HTTP 403

`403 Forbidden` означает отказ операции. Drive также возвращает этот код
при некоторых ограничениях и превышении квот; точная причина определяется
по полю `reason` ответа Google. [Причины 403](https://developers.google.com/workspace/drive/api/guides/handle-errors#403_errors).
Безопасные логи приложения показывают тип исключения и HTTP-код, поэтому
одного числа 403 недостаточно для точного диагноза.

Проверьте доступ Google-аккаунта Connection к целевой папке,
права обновления архива и удаления старых дублей
и включение Google Drive API в проекте OAuth Client.
До этапа «клиент готов» HTTP 401/403 означает отказ Broker/Cloudflare;
проверьте Service Token, API key и разрешение Connection. HTTP 409 требует
проверки статуса Connection; `reauthorization_required` устраняется повторной
авторизацией в Broker, а не циклом повторов в приложении.
Последний этап лога помогает определить отказавшую операцию:

| Последняя строка этапа | Что проверять |
|---|---|
| «ищу старые архивы» | Доступ к списку файлов, настройки API и ограничения проекта |
| «архив найден; загрузка 0%» или промежуточный процент | Право обновления найденного ZIP и ограничения загрузки |
| «загрузка 100%; существующий архив обновлён», без сообщения об очистке | Право удаления старых дублей ZIP |

Сообщение «клиент готов» означает создание клиента; первый запрос Drive
выполняется при поиске файла. Чтение файла или списка само по себе не
подтверждает право редактирования. Ключ, токены и полный авторизованный URL
не включайте в диагностические сообщения.

### Локальный тестовый Telegram-бот

Скопируйте [.env.dev.example](../.env.dev.example) в `.env.dev` рядом с `config.py`
и заполните `TG_BOT_TOKEN` тестового бота и `TG_CHAT_ID` разрешённого тестового
чата (несколько ID — через запятую), а также `ADMIN_ID` чата администратора
тестового бота для ошибок расписания. Для личного чата `TG_CHAT_ID` — ваш
числовой Telegram user ID. [Назначение параметра и примеры](operations.md#telegram-бот).
Файл `.env.dev` исключён из Git.
Запуск из корня проекта:

```text
mise run start-dev
```

Задача задаёт `BITRIX_ENV=dev`. В этом режиме `config.py` сначала загружает
`.env.dev`, затем дополняет недостающие переменные из `.env`. Приоритет:
**окружение процесса → .env.dev → .env**. Уже заданные в терминале Telegram-ключи
имеют приоритет и над тестовым файлом. Без `.env.dev` или без непустых
`TG_BOT_TOKEN` / `TG_CHAT_ID` / `ADMIN_ID` до загрузки `.env` запуск останавливается:
реквизиты рабочего бота из `.env` не используются как резервные.
Для запуска из VS Code задайте `BITRIX_ENV=dev` в окружении запуска `bot.py`.
Дочерний `sync.py` наследует тот же режим и окружение.

Обычный `mise run start` при незаданном `BITRIX_ENV` использует только `.env`;
само наличие `.env.dev` его поведение не меняет. Допустимые значения
`BITRIX_ENV` — `production` (по умолчанию) и `dev`; режим выбирается из окружения
процесса до чтения dotenv-файлов.

Этот режим меняет реквизиты бота, но **не изолирует выгрузку**: Bitrix24 и
AssemblyAI по-прежнему используют общие ключи из `.env`, если они не переопределены,
а рабочие каталоги и параметры `config.py` остаются общими. Кнопка тестового
бота и его ежедневное расписание запускают настоящую выгрузку с сетевыми
запросами и записью данных. Не запускайте тестовый и рабочий бот одновременно
на общих каталогах.

## Команды и побочные эффекты

Выгрузка запускается ежедневно в 21:00 по Europe/Minsk и вручную кнопкой
«▶️ Запустить выгрузку» в [Telegram-боте](operations.md#telegram-бот).
Для расписания бот должен постоянно работать. Бот запускает `sync.py` без
аргументов; все параметры выгрузки задаются в `config.py`. Для ручного запуска
того же процесса из корня проекта:

```text
mise exec -- uv run --locked python sync.py
```

Аргументы командной строки не поддерживаются: при их передаче процесс
завершается с ошибкой до обращения к API и формирования снимка. При
`EXPORT_TYPE="auto"` обычный запуск может быть инкрементальным.

Непустые `DEAL_IDS` / `LEAD_IDS` или ненулевые `DEALS_LIMIT` / `LEADS_LIMIT`
в `config.py` включают тестовый режим: `full` без сохранения state/registry.
Например, для ограничения обоих типов задайте `DEALS_LIMIT = 3` и
`LEADS_LIMIT = 3`. Такой запуск **вызывает API и пишет данные**: кэши, raw,
store, новый snapshot и возможный ZIP. Это не изолированный автотест.
Отключение транскрибации не запрещает скачивание записей.
Для изоляции нужны отдельные данные/пути и подмена сетевых вызовов.
Сам импорт `config.py` загружает `.env` (в dev сначала `.env.dev`) через `python-dotenv`
и создаёт каталоги данных; изолированные тесты подменяют config до импорта.

Сделки запускаются всегда: лимит лидов их не ограничивает. Для малого прогона
обоих типов задавайте оба лимита. При тесте сделок лиды пропускаются без
собственных ID/лимита; для них также нужен `PROCESS_LEADS=True`.
Настройки действуют и при запуске кнопкой бота. После ограниченного прогона
верните ID к `[]`, а лимиты к `0`, если нужна обычная выгрузка.

## Выборка и параметры

| Настройки `config.py` | Назначение / текущее значение |
|---|---|
| `DEAL_IDS`, `LEAD_IDS`; `DEALS_LIMIT`, `LEADS_LIMIT` | ID и лимиты: `[]` / `0` — без ограничений |
| `DATE_FROM` | Нижняя граница создания сущностей и выборки звонков; сейчас `2025-10-29T00:00:00+03:00` |
| `EXPORT_PERIOD_FROM`, `EXPORT_PERIOD_TO` | Явный период создания; обе границы `None` |
| `PROCESS_LEADS`; `PROCESS_ACTIVE/COMPLETED/TECHNICAL` | Лиды и все группы включены |
| `INCLUDE_COMMENTS/TASKS`; `INCLUDE_EMAILS/MEETINGS` | Комментарии/задачи включены, письма/встречи выключены |
| `OPENLINES_SESSION_MAX_PAGES` | Не более 200 страниц каждой сессии чата; при незавершённой истории — ошибка сущности. [Алгоритм и ограничения](architecture.md#история-открытых-линий) |
| `OPENLINES_SESSION_LIST_MAX_CALLS` | Не более 5000 логических запросов общего списка всех доступных сессий за прогон; превышение даёт ошибку, не переход к последней сессии |
| `TECHNICAL_STAGE_IDS/KEYWORDS`; `LEAD_TECHNICAL_STATUS_IDS/KEYWORDS` | Правила технических стадий/статусов |
| `EXPORT_TYPE`, `INCREMENTAL_OVERLAP_HOURS` | `auto` / `full` / `incremental`; перекрытие 24 ч |
| `REEXPORT_CLOSED_ON_CHANGE` | `False`: закрытые переиспользуются даже после изменений |
| `SCHEMA_VERSION`, `SNAPSHOT_TZ`, `MAKE_SNAPSHOT_ZIP` | Схема 2, `Europe/Minsk`, ZIP включён |
| `SNAPSHOT_SQLITE_ENABLED`, `SNAPSHOT_SQLITE_PATH` | После сборки ZIP сохранять конечные карточки в накопительную БД; включено, путь `data/sqlite3_snapshots.db` |
| `GOOGLE_DRIVE_*` | Архивирование SQLite, обновление/переименование файла и удаление старых дублей; включено. [Доступ и настройки](#google-drive) |
| `FILE_BRAND`, `DEAL_COUNTRY_BY_CATEGORY`, `ZIP_NAME_TEMPLATE`, `ZIP_INDEX_PREFIX` | Бренд, соответствие ID воронки и страны сделки, имя архива и префикс нумерации; [форматы](data.md#файлы-результата) |
| `REQUEST_PAUSE`, `MAX_RETRIES`, `REQUEST_TIMEOUT` | Пауза 0,2 с, 5 попыток, тайм-аут 60 с |
| `DATA_DIR`, `RAW_DIR`, `AUDIO_DIR`, `TRANSCRIPTS_DIR`, `EXPORT_DIR` | Пути через `os.path` относительно каталога проекта |
| `DEBUG_LOG_PATH`, `ERROR_LOG_PATH` | `debug.log` и `error.log` в корне проекта, независимо от текущего каталога запуска |

Полный режим применяет период только при **обеих** границах: FROM `00:00:00`,
TO `23:59:59`. `DATE_FROM` заменяет начало периода, сохраняя верхнюю границу TO.
Одиночная граница игнорируется. При `None` период не ограничивается;
предыдущая неделя автоматически не выбирается. Инкремент игнорирует FROM/TO,
но учитывает `DATE_FROM` в обеих выборках. Для всей истории — `DATE_FROM=None`.
Один явный ID запрашивается точечным `get` без фильтра дат.

Лимиты применяются к уже полученному списку **после пагинации**, поэтому
`DEALS_LIMIT = 3` не означает получение только трёх записей по API. Списочные запросы
сделок и лидов всегда выбирают стандартные и пользовательские поля (`*`, `UF_*`);
отдельного переключателя `DEAL_ALL_FIELDS` больше нет.

## Транскрибация

`sync.resolve_transcript` получает текст только через AssemblyAI при наличии
записи и `TRANSCRIBE_ENABLED=True` (включено по умолчанию).
Чтобы отключить транскрибацию, задайте `TRANSCRIBE_ENABLED=False`.

- AssemblyAI: ключ `ASSEMBLYAI_API_KEY` из `.env` через `config.py`, язык `ru`,
  подсказка 2 спикера, опрос каждые 3 с, ожидание до 900 с. Настройки `ASSEMBLYAI_*`.

По умолчанию `ASSEMBLYAI_DIRECT_URL=False`: сервер получает запись в `audio/`
и загружает файл в AssemblyAI.
Этот режим исключает попытку скачивания записи провайдером по ссылке Диска,
но серверу по-прежнему нужен доступ к аудио в Bitrix24.

При `ASSEMBLYAI_DIRECT_URL=True` провайдер получает авторизованный `DOWNLOAD_URL`
Диска; локального аудио может не быть. При ошибке — скачивание и upload.
`auth` к URL не добавляется. Оба режима передают запись внешнему сервису.

У пропущенных звонков и длительности ≤ `MIN_RECORDING_DURATION_SEC` (15 с)
файлы исключаются, само касание сохраняется. Неизвестная длительность при
наличии файла допускает запись. `DOWNLOAD_RECORDINGS=True` включает обычное
скачивание; этот флаг не запрещает загрузки во всех путях транскрибации.
Существующие аудио и тексты переиспользуются; статусы — в [data.md](data.md).
