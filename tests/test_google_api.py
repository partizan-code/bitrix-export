"""Проверки ZIP, OAuth Broker и Drive на временных данных без секретов и сети."""

import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import ExitStack, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZIP_DEFLATED, ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import google_api

BROKER_OPTIONS = {
    "broker_url": "https://broker.example.invalid",
    "connection_id": "a" * 32,
    "api_key": "synthetic-api-key",
    "cf_access_client_id": "synthetic-cf-id",
    "cf_access_client_secret": "synthetic-cf-secret",
}
INDEX_PREFIX = "05.0002.0002.0001."


class GoogleDriveTests(unittest.TestCase):
    """Проверить согласованность базы, загрузку, очистку и освобождение ресурсов."""

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.database = self.root / "история.db"
        self.archive = self.root / "export" / "snapshots_2026_11_26 15-00.zip"
        self.snapshot_name = self.archive.with_suffix(".db").name
        self.logs = io.StringIO()
        sink = google_api.log.add(self.logs, format="{message}")
        self.addCleanup(google_api.log.remove, sink)
        for target in ("socket.socket.connect", "socket.getaddrinfo"):
            self.stack.enter_context(
                patch(target, side_effect=AssertionError("Сеть запрещена"))
            )
        self.service = Mock()
        self.files = self.service.files.return_value
        self.files.list.return_value.execute.return_value = {
            "files": [{"id": "old-id", "name": "sqlite3_snapshots.zip"}]
        }
        self.files.update.return_value.next_chunk.side_effect = [
            (Mock(progress=Mock(return_value=0.5)), None),
            (None, {"id": "old-id"}),
        ]

    def make_database(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("CREATE TABLE messages (text TEXT)")
            connection.execute("INSERT INTO messages VALUES ('Привет')")

    def test_snapshot_upload_uses_next_index_and_renames_local_zip(self):
        self.archive = self.archive.with_name(
            "LEXS_выгрузка_из_Битрикс24_на_дату_2026_12_01_13_02.zip"
        )
        self.archive.parent.mkdir()
        with ZipFile(self.archive, "w") as archive:
            archive.writestr("карточка.md", "Текст карточки")
        before = self.archive.read_bytes()
        for index, file_id in enumerate(("first-id", "second-id"), 31):
            with self.subTest(file_id=file_id):
                self.archive.write_bytes(before)
                self.files.list.return_value.execute.return_value = {
                    "files": [{"name": f"{INDEX_PREFIX}{index:04d} previous.zip"}]
                }
                indexed = self.archive.with_name(
                    f"{INDEX_PREFIX}{index + 1:04d} {self.archive.name}"
                )
                self.files.create.return_value.next_chunk.side_effect = [
                    (Mock(progress=Mock(return_value=1.0)), None),
                    (None, {"id": file_id}),
                ]
                with patch.object(
                    google_api, "create_drive_service", return_value=self.service
                ) as create_service:
                    self.assertEqual(
                        google_api.upload_snapshot(
                            self.archive,
                            folder_id="cards-folder",
                            index_prefix=INDEX_PREFIX,
                            timeout=12,
                            retries=2,
                            **BROKER_OPTIONS,
                        ),
                        (file_id, indexed),
                    )
                create_service.assert_called_once_with(
                    timeout=12, retries=2, **BROKER_OPTIONS
                )
                options = self.files.create.call_args.kwargs
                self.assertEqual(
                    options["body"],
                    {"name": indexed.name, "parents": ["cards-folder"]},
                )
                self.assertEqual(options["fields"], "id")
                self.assertTrue(options["supportsAllDrives"])
                self.assertEqual(options["media_body"].mimetype(), "application/zip")
                self.assertTrue(options["media_body"].resumable())
                self.assertTrue(options["media_body"].stream().closed)
                self.files.create.return_value.next_chunk.assert_called_with(
                    num_retries=2
                )
                self.assertFalse(self.archive.exists())
                self.assertEqual(indexed.read_bytes(), before)
        self.assertEqual(self.files.create.call_count, 2)
        self.assertEqual(self.service.close.call_count, 2)
        self.assertEqual(self.files.list.call_count, 2)
        self.files.update.assert_not_called()
        self.files.delete.assert_not_called()
        self.assertIn("загрузка 99%", self.logs.getvalue())
        self.assertIn("загрузка 100%", self.logs.getvalue())

    def test_snapshot_upload_failure_closes_resources_and_preserves_archive(self):
        self.archive.parent.mkdir()
        self.archive.write_bytes(b"synthetic snapshot")
        for outcome in (OSError("secret"), (None, {}), (None, {"id": ""})):
            with self.subTest(outcome=outcome):
                self.service.reset_mock()
                self.files.create.return_value.next_chunk.side_effect = [outcome]
                with (
                    patch.object(
                        google_api, "create_drive_service", return_value=self.service
                    ),
                    self.assertRaises((OSError, ValueError)),
                ):
                    google_api.upload_snapshot(
                        self.archive,
                        folder_id="cards-folder",
                        index_prefix=INDEX_PREFIX,
                        **BROKER_OPTIONS,
                    )
                self.service.close.assert_called_once_with()
                self.assertTrue(
                    self.files.create.call_args.kwargs["media_body"].stream().closed
                )
                self.assertEqual(self.archive.read_bytes(), b"synthetic snapshot")
                self.files.delete.assert_not_called()
        self.assertNotIn("загрузка 100%", self.logs.getvalue())

    def test_invalid_snapshot_destination_or_missing_zip_does_not_authorize(self):
        with patch.object(google_api, "create_drive_service") as create_service:
            with self.assertRaises(FileNotFoundError):
                google_api.upload_snapshot(
                    self.archive,
                    folder_id="cards-folder",
                    index_prefix=INDEX_PREFIX,
                    **BROKER_OPTIONS,
                )
            self.archive.parent.mkdir()
            self.archive.write_bytes(b"synthetic snapshot")
            with self.assertRaises(ValueError):
                google_api.upload_snapshot(
                    self.archive,
                    folder_id=" ",
                    index_prefix=INDEX_PREFIX,
                    **BROKER_OPTIONS,
                )
        create_service.assert_not_called()

    def test_snapshot_index_uses_numeric_maximum_across_all_pages(self):
        self.files.list.return_value.execute.side_effect = [
            {"files": [{"name": f"{INDEX_PREFIX}0031 old.zip"}], "nextPageToken": "a"},
            {"files": [], "nextPageToken": "b"},
            {
                "files": [
                    {"name": f"{INDEX_PREFIX}0030 newer.zip"},
                    {"name": f"{INDEX_PREFIX}0034 latest.zip"},
                    {"name": f"{INDEX_PREFIX}9999 unrelated.txt"},
                    {"name": "05.0002.0002.0002.9999 other.zip"},
                    {"name": f"{INDEX_PREFIX}broken file.zip"},
                    {"name": f"extra {INDEX_PREFIX}9999 file.zip"},
                ]
            },
        ]
        name = "LEXS_выгрузка_из_Битрикс24_на_дату_2026_12_01_13_02.zip"
        self.assertEqual(
            google_api.next_archive_name(
                self.service, "cards'folder", name, INDEX_PREFIX, 2
            ),
            f"{INDEX_PREFIX}0035 {name}",
        )
        calls = self.files.list.call_args_list
        self.assertEqual([call.kwargs["pageToken"] for call in calls], [None, "a", "b"])
        self.assertIn(
            "'cards\\'folder' in parents and trashed = false", calls[0].kwargs["q"]
        )
        self.assertIn(
            "mimeType != 'application/vnd.google-apps.folder'", calls[0].kwargs["q"]
        )
        self.files.list.return_value.execute.assert_called_with(num_retries=2)

    def test_snapshot_index_starts_at_one_and_can_grow_beyond_four_digits(self):
        for names, index in (([], "0001"), ([f"{INDEX_PREFIX}9999 old.zip"], "10000")):
            with self.subTest(index=index):
                self.files.list.return_value.execute.return_value = {
                    "files": [{"name": name} for name in names]
                }
                self.assertEqual(
                    google_api.next_archive_name(
                        self.service, "cards", "new.zip", INDEX_PREFIX
                    ),
                    f"{INDEX_PREFIX}{index} new.zip",
                )

    def test_snapshot_search_failure_preserves_local_zip_without_upload(self):
        self.archive.parent.mkdir()
        self.archive.write_bytes(b"snapshot")
        for pages in (
            [OSError("network")],
            [{"files": [], "incompleteSearch": True}],
            [{"nextPageToken": "a"}, {"nextPageToken": "a"}],
        ):
            with self.subTest(pages=pages):
                self.files.list.return_value.execute.side_effect = pages
                with (
                    patch.object(
                        google_api, "create_drive_service", return_value=self.service
                    ),
                    self.assertRaises((ValueError, OSError)),
                ):
                    google_api.upload_snapshot(
                        self.archive,
                        folder_id="cards",
                        index_prefix=INDEX_PREFIX,
                        **BROKER_OPTIONS,
                    )
                self.assertEqual(self.archive.read_bytes(), b"snapshot")
                self.files.create.assert_not_called()
                self.files.delete.assert_not_called()

    def test_snapshot_local_rename_failure_preserves_original_zip(self):
        self.archive.parent.mkdir()
        self.archive.write_bytes(b"snapshot")
        self.files.create.return_value.next_chunk.return_value = (
            None,
            {"id": "new-id"},
        )
        with (
            patch.object(google_api, "create_drive_service", return_value=self.service),
            patch.object(
                google_api.os, "replace", side_effect=OSError("rename failed")
            ),
            self.assertRaises(OSError),
        ):
            google_api.upload_snapshot(
                self.archive,
                folder_id="cards",
                index_prefix=INDEX_PREFIX,
                **BROKER_OPTIONS,
            )
        self.assertEqual(self.archive.read_bytes(), b"snapshot")
        self.files.delete.assert_not_called()

    def test_zip_contains_committed_wal_data_and_replaces_previous_archive(self):
        self.archive.parent.mkdir()
        self.archive.write_bytes(b"previous archive")
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute("CREATE TABLE messages (text TEXT)")
            connection.execute("INSERT INTO messages VALUES ('Данные в WAL')")
            connection.commit()
            self.assertTrue(Path(str(self.database) + "-wal").exists())
            google_api.make_database_zip(self.database, self.archive)
            with ZipFile(self.archive) as archive:
                self.assertEqual(archive.namelist(), [self.snapshot_name])
                self.assertEqual(
                    archive.getinfo(self.snapshot_name).compress_type, ZIP_DEFLATED
                )
                restored = self.root / "restored.db"
                restored.write_bytes(archive.read(self.snapshot_name))
            with closing(sqlite3.connect(restored)) as restored_connection:
                self.assertEqual(
                    restored_connection.execute("SELECT * FROM messages").fetchall(),
                    [("Данные в WAL",)],
                )
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone(), ("wal",)
            )
        self.assertFalse(list(self.archive.parent.glob(".drive-*")))
        messages = self.logs.getvalue()
        self.assertIn("создаю согласованную копию", messages)
        self.assertIn("сжимаю базу в ZIP", messages)
        self.assertIn("ZIP готов:", messages)

    def test_zip_cleans_all_exported_files_but_preserves_working_database(self):
        self.make_database()
        self.archive.parent.mkdir()
        for name in ("old.zip", "old.db", "old.db-wal", "old.db-shm", "stale.tmp"):
            (self.archive.parent / name).write_bytes(b"old")
        directory = self.archive.parent / "nested"
        directory.mkdir()
        (directory / "keep.txt").write_bytes(b"keep")
        google_api.make_database_zip(self.database, self.archive)
        self.assertEqual(set(self.archive.parent.iterdir()), {self.archive, directory})
        self.assertTrue(self.database.is_file())
        self.assertEqual((directory / "keep.txt").read_bytes(), b"keep")

    def test_exported_database_is_removed_only_after_successful_zip(self):
        self.archive.parent.mkdir()
        self.database = self.archive.parent / "old.db"
        self.make_database()
        self.archive.write_bytes(b"previous")
        with (
            patch.object(google_api.os, "replace", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            google_api.make_database_zip(self.database, self.archive)
        self.assertTrue(self.database.is_file())
        self.assertEqual(self.archive.read_bytes(), b"previous")
        self.assertFalse(list(self.archive.parent.glob(".drive-*")))
        google_api.make_database_zip(self.database, self.archive)
        self.assertEqual(list(self.archive.parent.iterdir()), [self.archive])
        with ZipFile(self.archive) as archive:
            restored = self.root / "restored.db"
            restored.write_bytes(archive.read(self.snapshot_name))
        with closing(sqlite3.connect(restored)) as connection:
            self.assertEqual(
                connection.execute("SELECT * FROM messages").fetchall(), [("Привет",)]
            )

    def test_missing_or_invalid_database_preserves_previous_archive(self):
        self.archive.parent.mkdir()
        self.archive.write_bytes(b"keep")
        with self.assertRaises(FileNotFoundError):
            google_api.make_database_zip(self.database, self.archive)
        self.assertFalse(self.database.exists())
        self.database.write_bytes(b"invalid database")
        with self.assertRaises(sqlite3.DatabaseError):
            google_api.make_database_zip(self.database, self.archive)
        self.assertEqual(self.archive.read_bytes(), b"keep")
        self.assertFalse(list(self.archive.parent.glob(".drive-*")))

    def test_service_uses_write_scope_and_timeout_without_network(self):
        for options, timeout in (({}, 60), ({"timeout": 12}, 12)):
            with (
                self.subTest(timeout=timeout),
                patch.object(google_api.BrokerCredentials, "refresh") as refresh,
                patch.object(
                    google_api, "build_http", wraps=google_api.build_http
                ) as build_http,
                patch.object(google_api, "AuthorizedHttp") as authorized,
                patch.object(google_api, "build") as build,
            ):
                self.assertIs(
                    google_api.create_drive_service(**BROKER_OPTIONS, **options),
                    build.return_value,
                )
                refresh.assert_called_once_with(None)
                build_http.assert_called_once_with()
                transport = authorized.call_args.kwargs["http"]
                self.addCleanup(transport.close)
                self.assertEqual(transport.timeout, timeout)
                self.assertNotIn(308, transport.redirect_codes)
                self.assertIn(301, transport.redirect_codes)
                credentials = authorized.call_args.args[0]
                self.assertIsInstance(credentials, google_api.BrokerCredentials)
                authorized.assert_called_once_with(
                    credentials, http=transport, max_refresh_attempts=1
                )
                build.assert_called_once_with(
                    "drive", "v3", http=authorized.return_value, cache_discovery=False
                )

    def test_resumable_upload_handles_308_without_location_then_200(self):
        self.archive.parent.mkdir()
        chunk_size = 8 * 1024 * 1024
        self.archive.write_bytes(b"x" * (chunk_size + 1))
        credentials = google_api.BrokerCredentials(**BROKER_OPTIONS)
        credentials.token = "synthetic-google-token"
        credentials.expiry = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)
        with (
            patch.object(google_api, "BrokerCredentials", return_value=credentials),
            patch.object(credentials, "refresh") as refresh,
            closing(google_api.create_drive_service(**BROKER_OPTIONS)) as service,
        ):
            transport = service._http.http
            connection = Mock()
            transport.connections["https:www.googleapis.com"] = connection
            session_uri = "https://www.googleapis.com/upload/synthetic-session"
            # Подменяем только сетевой обмен; обработка redirect остаётся настоящей.
            with patch.object(
                transport,
                "_conn_request",
                side_effect=[
                    (
                        google_api.httplib2.Response(
                            {"status": "200", "location": session_uri}
                        ),
                        b"",
                    ),
                    (
                        google_api.httplib2.Response(
                            {"status": "308", "range": f"bytes=0-{chunk_size - 1}"}
                        ),
                        b"",
                    ),
                    (
                        google_api.httplib2.Response({"status": "200"}),
                        b'{"id": "new-id"}',
                    ),
                ],
            ) as exchange:
                self.assertEqual(
                    google_api.add_archive(
                        service, self.archive, "cards-folder", retries=0
                    ),
                    "new-id",
                )
            self.assertEqual(exchange.call_count, 3)
            self.assertEqual(
                [call.args[2] for call in exchange.call_args_list],
                ["POST", "PUT", "PUT"],
            )
            self.assertEqual(
                [
                    call.args[4].get("content-range")
                    for call in exchange.call_args_list[1:]
                ],
                [
                    f"bytes 0-{chunk_size - 1}/{chunk_size + 1}",
                    f"bytes {chunk_size}-{chunk_size}/{chunk_size + 1}",
                ],
            )
            refresh.assert_called_once_with(None)
        connection.close.assert_called_once_with()
        self.assertIn("загрузка 99%", self.logs.getvalue())
        self.assertIn("загрузка 100%", self.logs.getvalue())

    def test_authorized_http_failure_closes_transport(self):
        with (
            patch.object(google_api.BrokerCredentials, "refresh"),
            patch.object(google_api, "build_http") as build_http,
            patch.object(
                google_api, "AuthorizedHttp", side_effect=RuntimeError("adapter failed")
            ),
            patch.object(google_api, "build") as build,
            self.assertRaisesRegex(RuntimeError, "adapter failed"),
        ):
            google_api.create_drive_service(**BROKER_OPTIONS)
        build_http.return_value.close.assert_called_once_with()
        build.assert_not_called()

    def test_update_preserves_id_and_renames_archive_while_uploading_valid_zip(self):
        self.make_database()
        google_api.make_database_zip(self.database, self.archive)

        def update(**kwargs):
            self.files.delete.assert_not_called()
            self.assertEqual(kwargs["fileId"], "old-id")
            self.assertTrue(kwargs["supportsAllDrives"])
            self.assertEqual(
                kwargs["body"],
                {"name": self.archive.name},
            )
            media = kwargs["media_body"]
            self.assertTrue(media.resumable())
            self.assertEqual(media.mimetype(), "application/zip")
            with ZipFile(media.stream()) as archive:
                self.assertEqual(archive.namelist(), [self.snapshot_name])
            return self.files.update.return_value

        self.files.update.side_effect = update
        result = google_api.replace_archive(self.service, self.archive, "folder-id", 2)
        self.assertEqual(result, "old-id")
        query = self.files.list.call_args.kwargs["q"]
        self.assertIn("'folder-id' in parents", query)
        self.assertIn("name = 'sqlite3_snapshots.zip'", query)
        self.assertIn("trashed = false", query)
        self.files.list.return_value.execute.assert_called_once_with(num_retries=2)
        self.assertEqual(self.files.update.return_value.next_chunk.call_count, 2)
        self.files.update.return_value.next_chunk.assert_called_with(num_retries=2)
        self.assertTrue(
            self.files.update.call_args.kwargs["media_body"].stream().closed
        )
        self.files.create.assert_not_called()
        self.files.delete.assert_not_called()
        messages = self.logs.getvalue()
        self.assertIn("ищу старые архивы", messages)
        self.assertIn("архив найден; загрузка 0%", messages)
        self.assertIn("загрузка 50%", messages)
        self.assertIn("загрузка 100%; существующий архив обновлён", messages)

    def test_empty_page_is_followed_and_incomplete_or_repeated_search_is_rejected(
        self,
    ):
        self.archive.parent.mkdir()
        self.archive.write_bytes(b"zip")
        self.files.list.return_value.execute.side_effect = [
            {"files": [], "nextPageToken": "next"},
            {"files": [{"id": "old-id", "name": "sqlite3_snapshots.zip"}]},
        ]
        google_api.replace_archive(self.service, self.archive, "folder")
        self.assertEqual(self.files.list.call_args.kwargs["pageToken"], "next")
        for pages in (
            [
                {
                    "files": [{"id": "a", "name": self.archive.name}],
                    "incompleteSearch": True,
                }
            ],
            [{"nextPageToken": "next"}, {"nextPageToken": "next"}],
        ):
            with self.subTest(pages=pages):
                self.files.update.reset_mock()
                self.files.delete.reset_mock()
                self.files.list.return_value.execute.side_effect = pages
                with self.assertRaises(ValueError):
                    google_api.replace_archive(self.service, self.archive, "folder")
                self.files.update.assert_not_called()
                self.files.create.assert_not_called()
                self.files.delete.assert_not_called()

    def test_empty_folder_is_rejected_without_creating_or_deleting_files(self):
        self.make_database()
        google_api.make_database_zip(self.database, self.archive)
        self.files.list.return_value.execute.return_value = {"files": []}
        with self.assertRaises(FileNotFoundError):
            google_api.replace_archive(self.service, self.archive, "folder")
        self.files.create.assert_not_called()
        self.files.delete.assert_not_called()
        self.files.update.assert_not_called()

    def test_old_archives_are_deleted_after_upload_and_other_files_are_preserved(self):
        self.make_database()
        google_api.make_database_zip(self.database, self.archive)
        self.files.list.return_value.execute.side_effect = [
            {
                "files": [{"id": "legacy", "name": "sqlite3_snapshots.zip"}],
                "nextPageToken": "next",
            },
            {
                "files": [
                    {"id": "old-id", "name": self.archive.name},
                    {"id": "dated", "name": "snapshots_2026_11_25 12-00.zip"},
                    {"id": "colon", "name": "snapshots_2026_11_24 12:00.zip"},
                    {"id": "duplicate", "name": self.archive.name},
                    {"id": "other", "name": "snapshots_notes.zip"},
                ]
            },
        ]

        def upload(**kwargs):
            self.files.delete.assert_not_called()
            return None, {"id": "old-id"}

        self.files.update.return_value.next_chunk.side_effect = upload
        self.assertEqual(
            google_api.replace_archive(self.service, self.archive, "folder"), "old-id"
        )
        self.assertEqual(self.files.update.call_args.kwargs["fileId"], "old-id")
        self.files.create.assert_not_called()
        self.assertEqual(
            {call.kwargs["fileId"] for call in self.files.delete.call_args_list},
            {"legacy", "dated", "colon", "duplicate"},
        )
        for call in self.files.delete.call_args_list:
            self.assertTrue(call.kwargs["supportsAllDrives"])
        self.files.delete.return_value.execute.assert_called_with(num_retries=3)

    def test_latest_archive_with_old_time_format_is_updated_and_renamed(self):
        self.make_database()
        google_api.make_database_zip(self.database, self.archive)
        self.files.list.return_value.execute.return_value = {
            "files": [
                {"id": "old-id", "name": "snapshots_2026_11_25 15:00.zip"},
                {"id": "legacy", "name": "sqlite3_snapshots.zip"},
            ]
        }
        self.assertEqual(
            google_api.replace_archive(self.service, self.archive, "folder"), "old-id"
        )
        self.assertEqual(
            self.files.list.call_args.kwargs["orderBy"], "modifiedTime desc"
        )
        self.assertEqual(self.files.update.call_args.kwargs["fileId"], "old-id")
        self.assertEqual(
            self.files.update.call_args.kwargs["body"],
            {"name": "snapshots_2026_11_26 15-00.zip"},
        )
        self.files.delete.assert_called_once_with(
            fileId="legacy", supportsAllDrives=True
        )
        self.files.create.assert_not_called()

    def test_missing_confirmation_or_upload_error_does_not_delete_old_archives(self):
        self.make_database()
        google_api.make_database_zip(self.database, self.archive)
        self.files.list.return_value.execute.return_value = {
            "files": [
                {"id": "old-id", "name": "sqlite3_snapshots.zip"},
                {"id": "dated", "name": "snapshots_2026_11_25 12:00.zip"},
            ]
        }
        for outcome in (
            OSError("upload failed"),
            google_api.BrokerError("OAuth Broker: отказ выдачи токена", 409),
            (None, {}),
            (None, {"id": "unexpected-id"}),
        ):
            with self.subTest(outcome=outcome):
                self.files.update.return_value.next_chunk.side_effect = [outcome]
                with self.assertRaises((OSError, ValueError, google_api.BrokerError)):
                    google_api.replace_archive(self.service, self.archive, "folder")
                self.files.delete.assert_not_called()

    def test_deletion_failure_keeps_updated_archive_and_reports_error(self):
        self.make_database()
        self.files.list.return_value.execute.return_value = {
            "files": [
                {"id": "old-id", "name": "sqlite3_snapshots.zip"},
                {"id": "dated", "name": "snapshots_2026_11_25 12:00.zip"},
            ]
        }
        self.files.delete.return_value.execute.side_effect = OSError("delete failed")
        with (
            patch.object(google_api, "create_drive_service", return_value=self.service),
            self.assertRaises(OSError),
        ):
            google_api.upload_database(
                self.database,
                self.archive,
                **BROKER_OPTIONS,
                folder_id="folder",
            )
        self.assertEqual(self.files.delete.call_args.kwargs["fileId"], "dated")
        self.assertTrue(self.archive.is_file())
        self.assertTrue(self.database.is_file())
        self.service.close.assert_called_once_with()

    def test_upload_error_keeps_zip_and_closes_service_and_stream(self):
        self.make_database()
        self.files.update.return_value.next_chunk.side_effect = [
            (Mock(progress=Mock(return_value=1.0)), None),
            OSError("network error"),
        ]
        with (
            patch.object(google_api, "create_drive_service", return_value=self.service),
            self.assertRaises(OSError),
        ):
            google_api.upload_database(
                self.database,
                self.archive,
                **BROKER_OPTIONS,
                folder_id="folder",
            )
        self.service.close.assert_called_once_with()
        self.assertTrue(
            self.files.update.call_args.kwargs["media_body"].stream().closed
        )
        with ZipFile(self.archive) as archive:
            self.assertEqual(archive.namelist(), [self.snapshot_name])
        messages = self.logs.getvalue()
        self.assertIn("прервана: OSError", messages)
        self.assertIn("загрузка 99%", messages)
        self.assertNotIn("network error", messages)
        self.assertNotIn("загрузка 100%", messages)

    def test_logging_import_does_not_load_project_config(self):
        path = Path(__file__).resolve().parents[1] / "logging_setup.py"
        spec = importlib.util.spec_from_file_location("isolated_logging", path)
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"config": None}):
            spec.loader.exec_module(module)
        self.assertIsNotNone(module.log)

    def test_upload_logs_http_status_without_secret_response(self):
        self.make_database()
        error = OSError("https://example.invalid/secret?access_token=private-token")
        error.resp = type("Response", (), {"status": 403})()
        self.files.update.return_value.next_chunk.side_effect = error
        with (
            patch.object(google_api, "create_drive_service", return_value=self.service),
            self.assertRaises(OSError),
        ):
            google_api.upload_database(
                self.database,
                self.archive,
                **BROKER_OPTIONS,
                folder_id="folder",
            )
        messages = self.logs.getvalue()
        self.assertIn("прервана: OSError (HTTP 403)", messages)
        self.assertNotIn("private-token", messages)
        self.assertNotIn("example.invalid", messages)


class BrokerCredentialsTests(unittest.TestCase):
    """Проверить внешний контракт Broker и refresh через настоящий адаптер Google."""

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for target in ("socket.socket.connect", "socket.getaddrinfo"):
            self.stack.enter_context(
                patch(target, side_effect=AssertionError("Сеть запрещена"))
            )
        self.http_class = self.stack.enter_context(
            patch.object(google_api.httplib2, "Http")
        )
        self.http = self.http_class.return_value
        self.http.redirect_codes = frozenset({301, 302, 303, 307, 308})
        self.sleep = self.stack.enter_context(patch.object(google_api.time, "sleep"))
        self.http.request.return_value = self.response()
        self.credentials = google_api.BrokerCredentials(
            **BROKER_OPTIONS, timeout=12, retries=2
        )
        self.logs = io.StringIO()
        sink = google_api.log.add(self.logs, format="{message}")
        self.addCleanup(google_api.log.remove, sink)

    def response(self, status=200, **changes):
        data = {
            "access_token": "synthetic-google-token",
            "token_type": "Bearer",
            "expires_in": 3600,
            "connection_id": BROKER_OPTIONS["connection_id"],
            "scopes": ["openid", "email", *google_api.SCOPES],
        }
        data.update(changes)
        return google_api.httplib2.Response({"status": str(status)}), json.dumps(
            data
        ).encode()

    def test_token_request_headers_timeout_expiry_and_resource_closure(self):
        before = datetime.now(UTC).replace(tzinfo=None)
        self.credentials.refresh(
            Mock(side_effect=AssertionError("Google OAuth запрещён"))
        )
        self.http_class.assert_called_once_with(timeout=12)
        self.http.request.assert_called_once_with(
            "https://broker.example.invalid/api/v1/connections/" + "a" * 32 + "/token",
            method="POST",
            headers={
                "Authorization": "Bearer synthetic-api-key",
                "CF-Access-Client-Id": "synthetic-cf-id",
                "CF-Access-Client-Secret": "synthetic-cf-secret",
            },
        )
        self.assertFalse(self.http.follow_redirects)
        self.assertEqual(self.credentials.token, "synthetic-google-token")
        self.assertGreaterEqual(
            self.credentials.expiry, before + timedelta(seconds=3570)
        )
        self.assertTrue(self.credentials.valid)
        self.http.close.assert_called_once_with()
        self.sleep.assert_not_called()

    def test_scope_and_malformed_contract_are_rejected_without_retry(self):
        invalid = [
            {"scopes": ["https://www.googleapis.com/auth/drive.file"]},
            {"scopes": ["https://www.googleapis.com/auth/drive.readonly"]},
            {"scopes": google_api.SCOPES[0]},
            {"scopes": [google_api.SCOPES[0], {}]},
            {"scopes": []},
            {"access_token": ""},
            {"access_token": "token\r\nsecret"},
            {"access_token": None},
            {"token_type": "Basic"},
            {"connection_id": "b" * 32},
            {"expires_in": "3600"},
            {"expires_in": True},
            {"expires_in": -1},
            {"expires_in": 30},
            {"expires_in": 10**30},
        ]
        responses = [self.response(**changes) for changes in invalid]
        responses.extend(
            (google_api.httplib2.Response({"status": "200"}), content)
            for content in (
                b"<html>private-token</html>",
                b"[]",
                b"null",
                b"{}",
                b"\xff",
            )
        )
        for response in responses:
            with self.subTest(response=response):
                self.http.reset_mock()
                self.http.request.return_value = response
                with self.assertRaises(google_api.BrokerError):
                    self.credentials.refresh(None)
                self.http.request.assert_called_once()
                self.http.close.assert_called_once_with()
                self.assertIsNone(self.credentials.token)
                self.assertIsNone(self.credentials.expiry)
        self.sleep.assert_not_called()

    def test_request_duration_is_deducted_from_lifetime(self):
        started = datetime.now(UTC).replace(tzinfo=None)
        _, content = self.response(expires_in=60)
        with self.assertRaises(google_api.BrokerError):
            self.credentials._accept_token(content, started - timedelta(seconds=31))

    def test_token_is_reused_and_expired_credentials_refresh_through_broker(self):
        headers = {}
        request = Mock(side_effect=AssertionError("Google OAuth запрещён"))
        self.credentials.before_request(
            request, "GET", "https://www.googleapis.com/drive/v3/files", headers
        )
        self.assertEqual(headers["authorization"], "Bearer synthetic-google-token")
        self.credentials.before_request(request, "GET", "unused", {})
        self.assertEqual(self.http.request.call_count, 1)
        self.credentials.expiry = datetime.now(UTC).replace(tzinfo=None) - timedelta(
            seconds=1
        )
        self.http.request.return_value = self.response(access_token="replacement-token")
        self.credentials.before_request(request, "GET", "unused", headers)
        self.assertEqual(headers["authorization"], "Bearer replacement-token")
        self.assertEqual(self.http.request.call_count, 2)
        self.assertEqual(self.http.close.call_count, 2)
        request.assert_not_called()

    def test_permanent_http_errors_and_redirects_do_not_retry(self):
        for status in (301, 302, 307, 400, 401, 403, 404, 409):
            with self.subTest(status=status):
                self.http.reset_mock()
                self.http.request.return_value = self.response(status)
                with self.assertRaises(google_api.BrokerError) as raised:
                    self.credentials.refresh(None)
                self.assertEqual(raised.exception.status, status)
                self.http.request.assert_called_once()
                self.http.close.assert_called_once_with()
        self.sleep.assert_not_called()

    def test_transient_http_errors_retry_with_limit_and_close_each_resource(self):
        for status in (429, 500, 502, 503, 504):
            with self.subTest(status=status):
                self.http.reset_mock()
                self.sleep.reset_mock()
                self.http.request.return_value = self.response(status)
                with self.assertRaises(google_api.BrokerError) as raised:
                    self.credentials.refresh(None)
                self.assertEqual(raised.exception.status, status)
                self.assertEqual(self.http.request.call_count, 3)
                self.assertEqual(self.http.close.call_count, 3)
                self.assertEqual(
                    [call.args[0] for call in self.sleep.call_args_list], [1, 2]
                )

    def test_retry_after_is_respected_bounded_and_can_recover(self):
        for value, expected in (("60", 60), ("99999", 60), ("invalid", 1)):
            with self.subTest(value=value):
                self.sleep.reset_mock()
                response, content = self.response(429)
                response["retry-after"] = value
                self.http.request.side_effect = [(response, content), self.response()]
                self.credentials.refresh(None)
                self.sleep.assert_called_once_with(expected)
                self.assertTrue(self.credentials.valid)

    def test_timeout_and_network_errors_are_bounded_and_sanitized(self):
        for error in (TimeoutError, OSError, google_api.httplib2.ServerNotFoundError):
            with self.subTest(error=error):
                self.http.reset_mock()
                self.http.request.side_effect = error("synthetic-cf-secret")
                with self.assertRaises(google_api.BrokerError) as raised:
                    self.credentials.refresh(None)
                self.assertEqual(self.http.request.call_count, 3)
                self.assertEqual(self.http.close.call_count, 3)
                self.assertNotIn("synthetic-cf-secret", str(raised.exception))
                self.assertTrue(raised.exception.__suppress_context__)

    def test_zero_retries_and_retry_after_failed_refresh(self):
        credentials = google_api.BrokerCredentials(**BROKER_OPTIONS, retries=0)
        self.http.request.side_effect = [TimeoutError("secret"), self.response()]
        with self.assertRaises(google_api.BrokerError):
            credentials.refresh(None)
        credentials.refresh(None)
        self.assertTrue(credentials.valid)
        self.assertEqual(self.http.request.call_count, 2)
        self.sleep.assert_not_called()

    def test_google_401_has_only_one_refresh_even_if_broker_returns_cached_token(self):
        with patch.object(google_api, "build") as build:
            google_api.create_drive_service(**BROKER_OPTIONS, retries=0)
        authorized = build.call_args.kwargs["http"]
        drive_http = Mock()
        drive_http.request.return_value = self.response(401)
        authorized.http = drive_http
        response, _ = authorized.request("https://www.googleapis.com/drive/v3/files")
        self.assertEqual(response.status, 401)
        self.assertEqual(self.http.request.call_count, 2)
        self.assertEqual(drive_http.request.call_count, 2)
        for call in drive_http.request.call_args_list:
            self.assertEqual(
                call.kwargs["headers"]["authorization"], "Bearer synthetic-google-token"
            )
            self.assertNotIn("CF-Access-Client-Secret", call.kwargs["headers"])
            self.assertNotIn("synthetic-api-key", str(call))
        authorized.close()
        drive_http.close.assert_called_once_with()

    def test_build_failure_closes_drive_http(self):
        with (
            patch.object(google_api, "build_http") as build_http,
            patch.object(google_api, "build", side_effect=RuntimeError("build failed")),
            self.assertRaisesRegex(RuntimeError, "build failed"),
        ):
            google_api.create_drive_service(**BROKER_OPTIONS)
        self.http.close.assert_called_once_with()
        build_http.return_value.close.assert_called_once_with()

    def test_invalid_scope_prevents_drive_client_creation(self):
        self.http.request.return_value = self.response(scopes=[])
        with (
            patch.object(google_api, "build") as build,
            self.assertRaises(google_api.BrokerError),
        ):
            google_api.create_drive_service(**BROKER_OPTIONS)
        build.assert_not_called()
        self.http.close.assert_called_once_with()

    def test_configuration_rejects_missing_secrets_insecure_origin_and_invalid_limits(
        self,
    ):
        for changes in (
            {"broker_url": "http://broker.example.invalid"},
            {"broker_url": "https://user:secret@broker.example.invalid"},
            {"broker_url": "https://broker.example.invalid/path"},
            {"broker_url": "https://broker.example.invalid?secret=key"},
            {"broker_url": "https://broker.example.invalid#secret"},
            {"broker_url": "https://broker.example.invalid:invalid"},
            {"broker_url": "https://broker.example.invalid\n"},
            {"connection_id": "../other"},
            {"api_key": ""},
            {"cf_access_client_id": ""},
            {"cf_access_client_secret": ""},
            {"api_key": "key\r\nheader:secret"},
            {"timeout": 0},
            {"timeout": True},
            {"retries": -1},
            {"retries": True},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                google_api.BrokerCredentials(**(BROKER_OPTIONS | changes))
        self.http_class.assert_not_called()

    def test_broker_error_logs_never_contain_headers_body_tokens_or_url(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database, archive = root / "source.db", root / "export" / "snapshot.zip"
            with closing(sqlite3.connect(database)) as connection:
                connection.execute("CREATE TABLE sample (id INTEGER)")
            for response in (
                self.response(403, access_token="private-response-token"),
                self.response(access_token="private-response-token", scopes=[]),
                (
                    google_api.httplib2.Response({"status": "200"}),
                    b"synthetic-cf-secret",
                ),
            ):
                self.http.request.return_value = response
                with self.assertRaises(google_api.BrokerError) as raised:
                    google_api.upload_database(
                        database, archive, folder_id="folder", **BROKER_OPTIONS
                    )
                try:
                    raise raised.exception
                except google_api.BrokerError:
                    google_api.log.exception("Безопасная ошибка авторизации")
                self.assertTrue(archive.is_file())
                self.assertTrue(database.is_file())
        messages = self.logs.getvalue()
        for value in (*BROKER_OPTIONS.values(), "private-response-token"):
            self.assertNotIn(value, messages)
        self.assertIn("BrokerError (HTTP 403)", messages)


if __name__ == "__main__":
    unittest.main()
