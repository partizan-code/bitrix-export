"""Загрузка ZIP карточек и согласованной копии SQLite на Google Drive."""

import json
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

import httplib2
from google.auth.credentials import Credentials
from google.auth.exceptions import RefreshError
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload, build_http

from logging_setup import log

SCOPES = ["https://www.googleapis.com/auth/drive"]


class BrokerError(RefreshError):
    """Безопасная ошибка Broker без тела ответа, URL и заголовков."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class BrokerCredentials(Credentials):
    """Получать краткоживущий Google token; refresh token остаётся в Broker."""

    def __init__(
        self,
        *,
        broker_url: str,
        connection_id: str,
        api_key: str,
        cf_access_client_id: str,
        cf_access_client_secret: str,
        timeout: int = 60,
        retries: int = 3,
    ):
        super().__init__()
        try:
            origin = urlsplit(broker_url)
            valid_origin = (
                origin.scheme == "https"
                and not any(char.isspace() for char in broker_url)
                and "\\" not in broker_url
                and origin.hostname
                and not origin.username
                and not origin.password
                and origin.path in {"", "/"}
                and not origin.query
                and not origin.fragment
                and origin.port in {None, 443}
            )
        except ValueError:
            valid_origin = False
        if not valid_origin:
            raise ValueError("OAUTH_BROKER_URL должен быть HTTPS origin без пути")
        if not re.fullmatch(r"[a-f0-9]{32}", connection_id):
            raise ValueError(
                "OAUTH_BROKER_CONNECTION_ID должен содержать 32 hex-символа"
            )
        if any(
            not value or any(char.isspace() for char in value)
            for value in (api_key, cf_access_client_id, cf_access_client_secret)
        ):
            raise ValueError("Задайте ключ Broker и оба реквизита Cloudflare Access")
        if type(timeout) is not int or timeout <= 0:
            raise ValueError("HTTP timeout должен быть положительным целым числом")
        if type(retries) is not int or retries < 0:
            raise ValueError("Число повторов должно быть неотрицательным целым числом")
        self._url = (
            broker_url.rstrip("/") + f"/api/v1/connections/{connection_id}/token"
        )
        self._connection_id = connection_id
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "CF-Access-Client-Id": cf_access_client_id,
            "CF-Access-Client-Secret": cf_access_client_secret,
        }
        self._timeout, self._retries = timeout, retries

    def refresh(self, request) -> None:
        """Запросить Broker с ограниченными повторами; Google refresh не вызывать."""
        self.token, self.expiry = None, None
        for attempt in range(self._retries + 1):
            started = datetime.now(UTC).replace(tzinfo=None)
            status, retry_after = None, None
            try:
                with closing(httplib2.Http(timeout=self._timeout)) as http:
                    # Не передавать секреты Cloudflare на другой origin при redirect.
                    http.follow_redirects = False
                    response, content = http.request(
                        self._url, method="POST", headers=self._headers.copy()
                    )
                status = response.status
                retry_after = response.get("retry-after")
            except (OSError, httplib2.HttpLib2Error):
                if attempt == self._retries:
                    raise BrokerError("OAuth Broker: транспортный сбой") from None
            else:
                if status == 200:
                    self._accept_token(content, started)
                    return
                if status not in {429, 500, 502, 503, 504} or attempt == self._retries:
                    raise BrokerError("OAuth Broker: отказ выдачи токена", status)
            delay = min(2**attempt, 60)
            if isinstance(retry_after, str) and retry_after.isdecimal():
                delay = min(int(retry_after), 60)
            time.sleep(delay)

    def _accept_token(self, content: bytes, started: datetime) -> None:
        """Проверить контракт, scopes и остаток срока с запасом в 30 секунд."""
        try:
            data = json.loads(content)
            if not isinstance(data, dict):
                raise TypeError
            token, lifetime, scopes = (
                data.get("access_token"),
                data.get("expires_in"),
                data.get("scopes"),
            )
            if (
                not isinstance(token, str)
                or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token)
                or data.get("token_type") != "Bearer"
                or data.get("connection_id") != self._connection_id
                or type(lifetime) is not int
                or not isinstance(scopes, list)
                or not all(isinstance(scope, str) for scope in scopes)
            ):
                raise ValueError
            if not set(SCOPES).issubset(scopes):
                raise BrokerError("OAuth Broker: необходим полный scope Google Drive")
            expiry = started + timedelta(seconds=lifetime) - timedelta(seconds=30)
            if expiry <= datetime.now(UTC).replace(tzinfo=None):
                raise ValueError
        except (ValueError, TypeError, OverflowError):
            raise BrokerError("OAuth Broker: некорректный ответ токена") from None
        self.token, self.expiry = token, expiry


def make_database_zip(database_path: Path, archive_path: Path) -> Path:
    """Снять копию SQLite с WAL, сохранить ZIP и очистить каталог назначения."""
    database_path, archive_path = Path(database_path), Path(archive_path)
    if not database_path.is_file():
        raise FileNotFoundError("База SQLite для загрузки отсутствует")
    if database_path.resolve() == archive_path.resolve():
        raise ValueError("Пути базы и ZIP должны различаться")
    log.info(
        "SQLite: создаю согласованную копию базы ({:.2f} МиБ)",
        database_path.stat().st_size / 1024**2,
    )
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".drive-", dir=archive_path.parent) as directory:
        snapshot = Path(directory) / archive_path.with_suffix(".db").name
        with (
            closing(
                sqlite3.connect(database_path.resolve().as_uri() + "?mode=ro", uri=True)
            ) as source,
            closing(sqlite3.connect(snapshot)) as target,
        ):
            source.backup(target)
        log.info("SQLite: копия готова; сжимаю базу в ZIP")
        temporary_zip = Path(directory) / "database.zip"
        with ZipFile(temporary_zip, "w", compression=ZIP_DEFLATED) as archive:
            archive.write(snapshot, arcname=snapshot.name)
        os.replace(temporary_zip, archive_path)
    log.info("ZIP готов: {:.2f} МиБ", archive_path.stat().st_size / 1024**2)
    # Каталог предназначен только для экспортных копий, включая старые БД.
    for previous in archive_path.parent.iterdir():
        if previous != archive_path and (previous.is_file() or previous.is_symlink()):
            previous.unlink()
    log.info("Каталог ZIP базы очищен; оставлен только новый архив")
    return archive_path


def create_drive_service(
    *,
    broker_url: str,
    connection_id: str,
    api_key: str,
    cf_access_client_id: str,
    cf_access_client_secret: str,
    timeout: int = 60,
    retries: int = 3,
):
    """Создать Drive-клиент с обновлением credentials через OAuth Broker."""
    log.info("Google Drive: получаю доступ через OAuth Broker и создаю клиент")
    credentials = BrokerCredentials(
        broker_url=broker_url,
        connection_id=connection_id,
        api_key=api_key,
        cf_access_client_id=cf_access_client_id,
        cf_access_client_secret=cf_access_client_secret,
        timeout=timeout,
        retries=retries,
    )
    credentials.refresh(None)
    transport = build_http()
    try:
        transport.timeout = timeout
        http = AuthorizedHttp(credentials, http=transport, max_refresh_attempts=1)
        service = build("drive", "v3", http=http, cache_discovery=False)
    except Exception:
        transport.close()
        raise
    log.info("Google Drive: клиент готов")
    return service


def _query_literal(value: str) -> str:
    """Экранировать литерал запроса Drive, включая апострофы и обратные слеши."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def replace_archive(
    service, archive_path: Path, folder_id: str, retries: int = 3
) -> str:
    """Обновить и переименовать ZIP с сохранением ID, затем удалить старые дубли."""
    archive_path = Path(archive_path)
    files = service.files()
    query = (
        f"'{_query_literal(folder_id)}' in parents and trashed = false "
        f"and (name = '{_query_literal(archive_path.name)}' "
        "or name = 'sqlite3_snapshots.zip' or name contains 'snapshots_') "
        "and mimeType != 'application/vnd.google-apps.folder'"
    )
    matches, tokens, token = [], set(), None
    log.info("Google Drive: ищу старые архивы в целевой папке")
    while True:
        page = files.list(
            q=query,
            spaces="drive",
            fields="nextPageToken,incompleteSearch,files(id,name)",
            pageSize=100,
            pageToken=token,
            orderBy="modifiedTime desc",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute(num_retries=retries)
        matches.extend(
            item
            for item in page.get("files", [])
            if item.get("name") in {archive_path.name, "sqlite3_snapshots.zip"}
            or re.fullmatch(
                r"snapshots_\d{4}_\d{2}_\d{2} \d{2}[:-]\d{2}\.zip", item.get("name", "")
            )
        )
        if page.get("incompleteSearch"):
            raise ValueError("Drive вернул неполный список архивов")
        token = page.get("nextPageToken")
        if not token:
            break
        if token in tokens:
            raise ValueError("Drive вернул повторяющуюся страницу файлов")
        tokens.add(token)
    if not matches:
        raise FileNotFoundError(
            "Архив базы не найден на Drive: загрузите первый ZIP от имени "
            "пользователя и предоставьте Google-аккаунту Connection доступ"
        )
    current = next(
        (item for item in matches if item["name"] == archive_path.name), matches[0]
    )
    with archive_path.open("rb") as stream:
        media = MediaIoBaseUpload(
            stream,
            mimetype="application/zip",
            chunksize=8 * 1024 * 1024,
            resumable=True,
        )
        request = files.update(
            fileId=current["id"],
            body={"name": archive_path.name},
            media_body=media,
            fields="id",
            supportsAllDrives=True,
        )
        log.info(
            "Google Drive: архив найден; загрузка 0% ({:.2f} МиБ)",
            media.size() / 1024**2,
        )
        result = None
        while result is None:
            status, result = request.next_chunk(num_retries=retries)
            if status is not None and result is None:
                percent = min(int(status.progress() * 100), 99)
                log.info("Google Drive: загрузка {}%", percent)
    file_id = result.get("id")
    if file_id != current["id"]:
        raise ValueError("Drive не подтвердил ID обновлённого архива")
    log.info("Google Drive: загрузка 100%; существующий архив обновлён")
    old_ids = {item["id"] for item in matches} - {file_id}
    for old_id in sorted(old_ids):
        files.delete(fileId=old_id, supportsAllDrives=True).execute(num_retries=retries)
    log.info("Google Drive: старые архивы базы удалены ({})", len(old_ids))
    return file_id


def next_archive_name(
    service, folder_id: str, archive_name: str, index_prefix: str, retries: int = 3
) -> str:
    """Найти максимальный индекс ZIP во всей папке и сформировать следующий."""
    if not folder_id.strip() or not re.fullmatch(r"(?:[0-9]+\.)+", index_prefix):
        raise ValueError("Задайте папку Drive и числовой префикс индекса с точкой")
    pattern = re.compile(re.escape(index_prefix) + r"([0-9]{4,}) .+\.zip")
    query = (
        f"'{_query_literal(folder_id)}' in parents and trashed = false "
        f"and name contains '{_query_literal(index_prefix)}' "
        "and mimeType != 'application/vnd.google-apps.folder'"
    )
    maximum, tokens, token = 0, set(), None
    while True:
        page = (
            service.files()
            .list(
                q=query,
                spaces="drive",
                fields="nextPageToken,incompleteSearch,files(name)",
                pageSize=1000,
                pageToken=token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute(num_retries=retries)
        )
        if page.get("incompleteSearch"):
            raise ValueError("Drive вернул неполный список архивов карточек")
        for item in page.get("files", []):
            match = pattern.fullmatch(item.get("name", ""))
            if match:
                maximum = max(maximum, int(match[1]))
        token = page.get("nextPageToken")
        if not token:
            break
        if token in tokens:
            raise ValueError("Drive вернул повторяющуюся страницу файлов")
        tokens.add(token)
    return f"{index_prefix}{maximum + 1:04d} {archive_name}"


def add_archive(
    service,
    archive_path: Path,
    folder_id: str,
    retries: int = 3,
    *,
    archive_name: str | None = None,
) -> str:
    """Создать новый ZIP в папке Drive, сохранив все существующие файлы."""
    archive_path = Path(archive_path)
    if not folder_id.strip():
        raise ValueError("Не задана папка Google Drive для ZIP карточек")
    with archive_path.open("rb") as stream:
        media = MediaIoBaseUpload(
            stream,
            mimetype="application/zip",
            chunksize=8 * 1024 * 1024,
            resumable=True,
        )
        request = service.files().create(
            body={"name": archive_name or archive_path.name, "parents": [folder_id]},
            media_body=media,
            fields="id",
            supportsAllDrives=True,
        )
        log.info(
            "Google Drive: ZIP карточек, загрузка 0% ({:.2f} МиБ)",
            media.size() / 1024**2,
        )
        result = None
        while result is None:
            status, result = request.next_chunk(num_retries=retries)
            if status is not None and result is None:
                percent = min(int(status.progress() * 100), 99)
                log.info("Google Drive: ZIP карточек, загрузка {}%", percent)
    file_id = result.get("id")
    if not isinstance(file_id, str) or not file_id.strip():
        raise ValueError("Drive не подтвердил ID нового ZIP карточек")
    log.info("Google Drive: ZIP карточек, загрузка 100%; новый файл добавлен")
    return file_id


def upload_snapshot(
    archive_path: Path,
    *,
    broker_url: str,
    connection_id: str,
    api_key: str,
    cf_access_client_id: str,
    cf_access_client_secret: str,
    folder_id: str,
    index_prefix: str,
    timeout: int = 60,
    retries: int = 3,
) -> tuple[str, Path]:
    """Загрузить ZIP со следующим индексом и вернуть ID и новый локальный путь."""
    archive_path = Path(archive_path)
    if not archive_path.is_file():
        raise FileNotFoundError("ZIP карточек для загрузки отсутствует")
    if not folder_id.strip():
        raise ValueError("Не задана папка Google Drive для ZIP карточек")
    with closing(
        create_drive_service(
            broker_url=broker_url,
            connection_id=connection_id,
            api_key=api_key,
            cf_access_client_id=cf_access_client_id,
            cf_access_client_secret=cf_access_client_secret,
            timeout=timeout,
            retries=retries,
        )
    ) as service:
        archive_name = next_archive_name(
            service, folder_id, archive_path.name, index_prefix, retries
        )
        file_id = add_archive(
            service, archive_path, folder_id, retries, archive_name=archive_name
        )
        indexed_path = archive_path.with_name(archive_name)
        os.replace(archive_path, indexed_path)
        return file_id, indexed_path


def upload_database(
    database_path: Path,
    archive_path: Path,
    *,
    broker_url: str,
    connection_id: str,
    api_key: str,
    cf_access_client_id: str,
    cf_access_client_secret: str,
    folder_id: str,
    timeout: int = 60,
    retries: int = 3,
) -> str:
    """Упаковать БД и заменить архив на Drive; при ошибке оставить локальный ZIP."""
    log.info("Начинаю архивацию SQLite и загрузку на Google Drive")
    try:
        archive_path = make_database_zip(database_path, archive_path)
        with closing(
            create_drive_service(
                broker_url=broker_url,
                connection_id=connection_id,
                api_key=api_key,
                cf_access_client_id=cf_access_client_id,
                cf_access_client_secret=cf_access_client_secret,
                timeout=timeout,
                retries=retries,
            )
        ) as service:
            return replace_archive(service, archive_path, folder_id, retries)
    except Exception as error:
        # Не выводить ответы Google/Broker, ключи и авторизованные URL.
        status = getattr(error, "status", None) or getattr(
            getattr(error, "resp", None), "status", None
        )
        log.error(
            "Архивация/загрузка прервана: {} (HTTP {})",
            type(error).__name__,
            status if isinstance(status, int) else "—",
        )
        raise
