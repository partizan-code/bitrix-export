"""Изолированные регрессионные проверки выгрузки на синтетических данных."""

import copy
import hashlib
import importlib
import io
import json
import logging
import os
import runpy
import socket
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from collections import Counter
from contextlib import ExitStack, closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile

import requests
from loguru import logger
from script_utils import load_script

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True
SANDBOX = None
STAMP = "2026-11-23T12:00:00+0300"
ISO = "2026-11-23T12:00:00+03:00"
PROJECT_MODULES = (
    "config",
    "logging_setup",
    "performance",
    "api_client",
    "export_llm",
    "fetch_activities",
    "fetch_deals",
    "fetch_leads",
    "fetch_openlines",
    "fetch_tasks",
    "normalize",
    "registry",
    "store",
    "sync",
    "google_api",
    "transcribe",
    "users",
    "chat_refresh",
    "workspace_lock",
)


def audit(event, args):
    """Запретить сеть, subprocess, секреты и запись вне песочницы процесса тестов."""
    if event in {
        "socket.connect",
        "socket.bind",
        "socket.getaddrinfo",
        "subprocess.Popen",
        "os.system",
    }:
        raise RuntimeError(f"Изоляция: запрещено {event}")
    paths = ()
    if event == "open":
        path, mode, flags = args
        if isinstance(path, (str, bytes, os.PathLike)):
            if Path(os.fsdecode(path)).name in {".env", "config.py"}:
                raise RuntimeError("Изоляция: чтение настоящего config/.env запрещено")
            if (mode and any(c in mode for c in "wax+")) or flags & (
                os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
            ):
                paths = ((path, None),)
    elif event in {"os.mkdir", "os.remove", "os.rmdir"}:
        paths = ((args[0], args[2] if event == "os.mkdir" else args[1]),)
    elif event in {"os.rename", "os.link", "os.symlink"}:
        paths = (
            ((args[0], args[2]), (args[1], args[3]))
            if event != "os.symlink"
            else ((args[1], args[2]),)
        )
    for path, dir_fd in paths:
        target = Path(os.fsdecode(path))
        if (
            SANDBOX is not None
            and not target.is_absolute()
            and dir_fd not in (None, -1)
        ):
            # shutil.rmtree на POSIX удаляет файлы относительно открытого каталога.
            stat = os.fstat(dir_fd)
            parent = next(
                (
                    p
                    for p in (SANDBOX, *SANDBOX.rglob("*"))
                    if p.is_dir() and os.path.samestat(p.stat(), stat)
                ),
                None,
            )
            if parent is None:
                raise RuntimeError("Изоляция: dir_fd вне временного каталога")
            target = parent / target
        target = target.resolve()
        if SANDBOX is not None and not target.is_relative_to(SANDBOX):
            raise RuntimeError(f"Изоляция: запись вне временного каталога ({event})")


sys.addaudithook(audit)


class FixedDatetime(datetime):
    """Единое воспроизводимое время снимка."""

    @classmethod
    def now(cls, tz=None):
        value = cls.fromisoformat(ISO)
        return value.astimezone(tz) if tz else value.replace(tzinfo=None)


def make_config(root):
    """Подменить настройки до импорта проекта, не выполняя config.py."""
    cfg = types.ModuleType("config")
    values = {
        "WEBHOOK_URL": "https://example.invalid/rest/1/test/",
        "PORTAL_URL": "https://example.invalid",
        "DEAL_IDS": [],
        "LEAD_IDS": [],
        "DEALS_LIMIT": 0,
        "LEADS_LIMIT": 0,
        "DATE_FROM": None,
        "EXPORT_PERIOD_FROM": None,
        "EXPORT_PERIOD_TO": None,
        "PROCESS_LEADS": True,
        "PROCESS_ACTIVE": True,
        "PROCESS_COMPLETED": True,
        "PROCESS_TECHNICAL": True,
        "TECHNICAL_STAGE_IDS": {"*": ["JUNK"]},
        "TECHNICAL_STAGE_KEYWORDS": ["дубль"],
        "LEAD_TECHNICAL_STATUS_IDS": ["JUNK"],
        "LEAD_TECHNICAL_STATUS_KEYWORDS": ["дубль"],
        "INCLUDE_COMMENTS": True,
        "INCLUDE_TASKS": True,
        "INCLUDE_EMAILS": True,
        "INCLUDE_MEETINGS": True,
        "OPENLINES_SESSION_MAX_PAGES": 200,
        "OPENLINES_SESSION_LIST_MAX_CALLS": 5000,
        "DOWNLOAD_RECORDINGS": False,
        "MIN_RECORDING_DURATION_SEC": 15,
        "TRANSCRIBE_ENABLED": True,
        "ASSEMBLYAI_DIRECT_URL": True,
        "ASSEMBLYAI_API_KEY": "synthetic",
        "ASSEMBLYAI_LANGUAGE": "ru",
        "ASSEMBLYAI_SPEAKERS": 2,
        "ASSEMBLYAI_POLL_INTERVAL": 0,
        "ASSEMBLYAI_TIMEOUT": 10,
        "REQUEST_PAUSE": 0,
        "REQUEST_TIMEOUT": 1,
        "MAX_RETRIES": 3,
        "SCHEMA_VERSION": 2,
        "SNAPSHOT_TZ": "Europe/Minsk",
        "EXPORT_TYPE": "auto",
        "INCREMENTAL_OVERLAP_HOURS": 24,
        "REEXPORT_CLOSED_ON_CHANGE": False,
        "MAKE_SNAPSHOT_ZIP": True,
        "SNAPSHOT_SQLITE_ENABLED": False,
        "GOOGLE_DRIVE_ENABLED": False,
        "GOOGLE_DRIVE_SNAPSHOT_ENABLED": False,
        "GOOGLE_DRIVE_SNAPSHOT_FOLDER_ID": "synthetic-cards-folder",
        "GOOGLE_DRIVE_FOLDER_ID": "synthetic-folder",
        "GOOGLE_DRIVE_ARCHIVE_NAME": "snapshots_{stamp}.zip",
        "OAUTH_BROKER_URL": "https://broker.example.invalid",
        "OAUTH_BROKER_CONNECTION_ID": "a" * 32,
        "OAUTH_BROKER_API_KEY": "synthetic-broker-key",
        "CLOUDFLARE_ACCESS_CLIENT_ID": "synthetic-cf-id",
        "CLOUDFLARE_ACCESS_CLIENT_SECRET": "synthetic-cf-secret",
        "GOOGLE_DRIVE_TIMEOUT": 1,
        "GOOGLE_DRIVE_MAX_RETRIES": 0,
        "SNAPSHOT_SQLITE_PATH": str(root / "data" / "sqlite3_snapshots.db"),
        "FILE_BRAND": "TEST",
        "DEAL_COUNTRY_BY_CATEGORY": {
            0: "RB",
            34: "RB",
            36: "RB",
            6: "RB",
            28: "RF",
            32: "RF",
            38: "RF",
        },
        "ZIP_NAME_TEMPLATE": "Снимок {stamp}",
        "ZIP_INDEX_PREFIX": "05.0002.0002.0001.",
        "BASE_DIR": str(root),
        "DEBUG_LOG_PATH": str(root / "debug.log"),
        "ERROR_LOG_PATH": str(root / "error.log"),
    }
    for name, directory in (
        ("DATA_DIR", "data"),
        ("RAW_DIR", "raw"),
        ("EXPORT_DIR", "export"),
        ("AUDIO_DIR", "audio"),
        ("TRANSCRIPTS_DIR", "transcripts"),
    ):
        path = root / directory
        path.mkdir()
        values[name] = str(path)
    cfg.__dict__.update(values)
    return cfg


def fields():
    """Покрыть приоритеты названий, регистры enum и справочники."""
    return {
        "UF_COUNTRY": {
            "listLabel": "Страна",
            "formLabel": "Не выбирать",
            "type": "enumeration",
            "items": [{"ID": "1", "VALUE": "РБ"}],
        },
        "UF_MANAGER": {"formLabel": "Сотрудник", "type": "employee"},
        "UF_TAGS": {
            "filterLabel": "Метки",
            "type": "enumeration",
            "items": {
                "a": {"id": "2", "value": "Второй"},
                "b": {"ID": "3", "VALUE": "Третий"},
                "empty": {"VALUE": "Без ID"},
            },
        },
        "MOVED_BY_ID": {"title": "MOVED_BY_ID", "type": "employee"},
        "SOURCE_ID": {
            "title": "Источник",
            "type": "crm_status",
            "statusType": "SOURCE",
        },
        "CATEGORY_ID": {"title": "Воронка", "type": "crm_category"},
        "OPENED": {"title": "OPENED", "type": "char"},
        "UF_FLAG": {"title": "Флаг", "type": "boolean"},
        "UF_EMPTY": {},
    }


def entity_row(did, group="active", entity="deal"):
    """Сделки и лиды намеренно используют одинаковые ID."""
    row = {
        "ID": str(did),
        "TITLE": f"Пример {did}",
        "ASSIGNED_BY_ID": "42",
        "CONTACT_ID": "5",
        "SOURCE_ID": "WEB",
        "CATEGORY_ID": "0",
        "DATE_CREATE": "2026-11-01T10:00:00+03:00",
        "DATE_MODIFY": "2026-11-22T10:00:00+03:00",
        "CLOSED": "N" if group == "active" else "Y",
        "STAGE_ID": {"active": "NEW", "completed": "WON", "technical": "JUNK"}[group],
        "UF_COUNTRY": "1",
        "UF_MANAGER": "17",
        "UF_TAGS": ["2", "3"],
        "MOVED_BY_ID": "17",
        "OPENED": "Y",
        "UF_FLAG": False,
    }
    if entity == "lead":
        row.update(
            STATUS_ID=row.pop("STAGE_ID"),
            LAST_NAME="Клиентов",
            NAME="Пётр",
            STATUS_SEMANTIC_ID="P" if group == "active" else "S",
        )
    return row


class FakeClient:
    """Строгий синтетический API: неизвестный метод немедленно роняет тест."""

    def __init__(self):
        self.trace = []
        self.rows = {
            e: [
                entity_row(i, g, e)
                for i, g in enumerate(("active", "completed", "technical"), 1)
            ]
            for e in ("deal", "lead")
        }
        self.fail_ids = set()
        self.omit_closed = False
        self.bitrix_error = RuntimeError

    def ping(self):
        return self.result("profile")

    def result(self, method, params=None):
        return self.answer("result", method, params)

    def call_list(self, method, params=None):
        return self.answer("list", method, params)

    def answer(self, kind, method, params):
        params = params or {}
        self.trace.append([kind, method, copy.deepcopy(params)])
        if method == "profile":
            return {"ID": "42", "NAME": "Ответственный"}
        if method == "user.get":
            return [
                {"ID": str(i), "LAST_NAME": name, "NAME": "Иван"}
                for i, name in ((17, "Участников"), (42, "Ответственный"))
            ]
        if method == "crm.category.list":
            return {"categories": [{"id": "0", "name": "Основная"}]}
        if method == "crm.status.list":
            book = params["filter"]["ENTITY_ID"]
            if book in ("DEAL_STAGE", "STATUS"):
                return [
                    {"STATUS_ID": k, "NAME": v}
                    for k, v in (
                        ("NEW", "Новая"),
                        ("WON", "Успешно"),
                        ("JUNK", "Дубль"),
                    )
                ]
            return [{"STATUS_ID": "WEB", "NAME": "Сайт"}]
        if method == "crm.contact.get":
            return {"LAST_NAME": "Клиентов", "NAME": "Пётр"}
        if method in ("crm.deal.fields", "crm.lead.fields"):
            return copy.deepcopy(fields())
        if method in ("crm.deal.list", "crm.lead.list", "crm.deal.get", "crm.lead.get"):
            entity = method.split(".")[1]
            rows = copy.deepcopy(self.rows[entity])
            flt = params.get("filter", {})
            if method.endswith(".get"):
                return next(
                    (r for r in rows if int(r["ID"]) == int(params["id"])), None
                )
            if "@ID" in flt:
                rows = [r for r in rows if int(r["ID"]) in flt["@ID"]]
            if "CLOSED" in flt:
                rows = [r for r in rows if r["CLOSED"] == flt["CLOSED"]]
            if "STATUS_SEMANTIC_ID" in flt:
                rows = [
                    r
                    for r in rows
                    if r["STATUS_SEMANTIC_ID"] == flt["STATUS_SEMANTIC_ID"]
                ]
            if ">=DATE_MODIFY" in flt and self.omit_closed:
                rows = [r for r in rows if r["CLOSED"] == "N"]
            return rows
        if method == "crm.stagehistory.list":
            if params["filter"]["OWNER_ID"] in self.fail_ids:
                raise self.bitrix_error(method, "SYNTHETIC", "Искусственная ошибка")
            return [{"STAGE_ID": "NEW", "CREATED_TIME": "2026-11-01T10:00:00+03:00"}]
        if method == "crm.activity.list":
            if params["filter"].get("TYPE_ID") == 2:
                return [
                    {
                        "ID": "91",
                        "RESPONSIBLE_ID": "17",
                        "AUTHOR_ID": "42",
                        "DIRECTION": "1",
                        "START_TIME": "2026-11-02T11:00:00+03:00",
                        "END_TIME": "2026-11-02T11:02:00+03:00",
                        "FILES": [{"id": "501"}],
                        "SUBJECT": "Звонок +375 29 1234567",
                        "DESCRIPTION": "Разговор",
                    }
                ]
            return [
                {
                    "ID": str(100 + t),
                    "TYPE_ID": str(t),
                    "AUTHOR_ID": "17",
                    "DIRECTION": "2",
                    "CREATED": "2026-11-02T12:00:00+03:00",
                    "SUBJECT": "Тема",
                    "DESCRIPTION": "Описание",
                }
                for t in params["filter"]["@TYPE_ID"]
            ]
        if method == "crm.timeline.comment.list":
            return [
                {
                    "ID": "71",
                    "AUTHOR_ID": "17",
                    "CREATED": "2026-11-02T13:00:00+03:00",
                    "COMMENT": "Комментарий",
                }
            ]
        if method == "tasks.task.list":
            return [
                {
                    "id": "81",
                    "responsibleId": "17",
                    "createdBy": "42",
                    "status": "5",
                    "createdDate": "2026-11-02T14:00:00+03:00",
                    "title": "Проверить заказ",
                }
            ]
        if method == "imopenlines.crm.chat.get":
            return [{"CHAT_ID": "61", "CONNECTOR_ID": "telegrambot"}, {}]
        if method == "imopenlines.v2.Session.list":
            return {
                "sessions": [
                    {"id": 321, "chatId": 61, "dateCreate": "2026-11-01T00:00:00+03:00"}
                ],
                "hasNextPage": False,
            }
        if method == "imopenlines.session.history.get":
            return {
                "chatId": 61,
                "sessionId": 321,
                "hasNextPage": False,
                "message": {
                    "1": {
                        "id": "1",
                        "senderid": "17",
                        "date": ISO,
                        "text": "[b]Сообщение[/b]",
                    },
                    "2": {
                        "id": "2",
                        "senderid": "0",
                        "date": ISO,
                        "text": "Создан новый лид",
                    },
                },
                "users": {},
            }
        raise AssertionError(f"Неожиданный метод {method}: {params}")


class ExportTests(unittest.TestCase):
    """Проверить реальные сборку, перенос и служебные команды без живых данных."""

    def setUp(self):
        global SANDBOX
        self.temp = tempfile.TemporaryDirectory(prefix="bitrix-tests-")
        self.root = Path(self.temp.name).resolve()
        SANDBOX = self.root
        self.addCleanup(self.close_sandbox)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.cfg = make_config(self.root)
        self.stack.enter_context(patch.dict(sys.modules))
        for name in PROJECT_MODULES:
            sys.modules.pop(name, None)
        sys.modules["config"] = self.cfg
        self.stack.enter_context(patch.dict(os.environ, {}, clear=True))
        logger.remove()
        self.addCleanup(logger.remove)
        root_logger = logging.getLogger()
        self.stack.callback(setattr, root_logger, "handlers", root_logger.handlers[:])
        self.stack.callback(root_logger.setLevel, root_logger.level)
        self.sync = importlib.import_module("sync")
        self.client = FakeClient()
        self.client.bitrix_error = self.sync.BitrixError
        self.stack.enter_context(
            patch.object(self.sync.fetch_openlines, "datetime", FixedDatetime)
        )
        self.stack.enter_context(
            patch.object(self.sync, "B24Client", return_value=self.client)
        )
        self.stack.enter_context(
            patch.object(self.sync.export_llm, "datetime", FixedDatetime)
        )
        self.stack.enter_context(
            patch.object(
                self.sync.export_llm, "_tz", return_value=timezone(timedelta(hours=3))
            )
        )
        self.stack.enter_context(
            patch.object(
                self.sync,
                "time",
                types.SimpleNamespace(
                    strftime=Mock(return_value=STAMP), time=time.time
                ),
            )
        )
        self.stack.enter_context(patch("time.sleep"))

    def close_sandbox(self):
        global SANDBOX
        try:
            self.temp.cleanup()
        finally:
            SANDBOX = None

    def run_sync(self):
        with (
            patch.object(sys, "argv", ["sync.py"]),
            patch.object(
                self.sync.transcribe,
                "_transcribe_assemblyai_direct",
                return_value="Здравствуйте, синтетический разговор.",
            ),
        ):
            self.sync.main()
        return self.read_json("export/snapshot/manifest.json")

    def test_service_scripts_have_independent_entrypoints(self):
        client = Mock()
        client.call.return_value = {"total": 0}
        client.result.return_value = {}
        client.call_list.return_value = []
        for name in (
            "diag_fields",
            "diag_filter",
            "recover_registry",
            "refresh_names",
            "import_snapshot",
            "source_sqlite",
            "snapshot_sqlite",
            "refresh_chats",
        ):
            path = ROOT / "scripts" / f"{name}.py"
            arguments = [str(path)]
            if name in {
                "refresh_names",
                "import_snapshot",
                "source_sqlite",
                "snapshot_sqlite",
                "refresh_chats",
            }:
                arguments.append("--help")
            with (
                self.subTest(script=name),
                patch.object(sys, "argv", arguments),
                patch("api_client.B24Client", return_value=client),
                redirect_stdout(io.StringIO()),
                self.assertRaises(SystemExit) as result,
            ):
                runpy.run_path(str(path), run_name="__main__")
            self.assertIn(result.exception.code, (None, 0))
        self.assertEqual(
            self.read_json("data/diag_fields.json")["deal_userfield_list"]["count"], 0
        )

    def read_json(self, relative):
        return json.loads((self.root / relative).read_text(encoding="utf-8"))

    def write_json(self, relative, value):
        path = self.root / relative
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)

    def digest(self):
        """Сравнить все артефакты, распакованный ZIP и трассу API, исключив корень tmp."""
        artifacts = {}
        for path in sorted(self.root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(self.root).as_posix()
            if path.suffix == ".zip":
                with ZipFile(path) as archive:
                    artifacts[rel] = {
                        name: archive.read(name).decode("utf-8").replace("\r\n", "\n")
                        for name in sorted(archive.namelist())
                    }
            else:
                artifacts[rel] = path.read_text(encoding="utf-8")
        value = json.dumps(
            [artifacts, self.client.trace], ensure_ascii=False, sort_keys=True
        )
        value = value.replace(str(self.root), "<TMP>")
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def test_isolation(self):
        self.assertIs(sys.modules["config"], self.cfg)
        with self.assertRaisesRegex(RuntimeError, "Изоляция"):
            (ROOT / ".env").read_text(encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "Изоляция"):
            (self.root.parent / "bitrix-forbidden-write").write_text(
                "no", encoding="utf-8"
            )
        with socket.socket() as sock, self.assertRaisesRegex(RuntimeError, "Изоляция"):
            sock.connect(("127.0.0.1", 9))

    def test_full_snapshot(self):
        manifest = self.run_sync()
        self.assertEqual(manifest["update_mode"], "FULL")
        self.assertEqual(manifest["export_type"], "FULL_SNAPSHOT")
        self.assertEqual(manifest["snapshot_at"], ISO)
        self.assertTrue(manifest["is_complete"])
        self.assertEqual(manifest["countries"], ["RB", "UNKNOWN"])
        for entity in ("deals", "leads"):
            self.assertEqual(manifest[entity]["total"], 3)
            self.assertEqual(
                [
                    manifest[entity]["groups"][g]["ids"]
                    for g in ("active", "completed", "technical")
                ],
                [[1], [2], [3]],
            )
        for entity in ("deal", "lead"):
            tps = self.sync.store.load_tps(1, entity=entity)
            self.assertEqual(
                {t["event_type"] for t in tps},
                {
                    "stage_change",
                    "call",
                    "message",
                    "comment",
                    "task",
                    "email",
                    "meeting",
                },
            )
            call = next(t for t in tps if t["event_type"] == "call")
            self.assertEqual(call["actor"]["user_id"], 17)
            self.assertEqual(call["responsible_user_id"], 42)
            self.assertEqual(call["deal_stage_at_time"]["stage_id"], "NEW")
            self.assertEqual(call["content"]["transcript_status"], "assemblyai")
            self.assertEqual(
                call["touchpoint_id"], f"call_{call['source']['activity_id']}"
            )
            self.assertIsNone(call["content"]["recording_url"])
            self.assertIsNone(call["source"]["stat_id"])
            self.assertEqual(len([t for t in tps if t["event_type"] == "message"]), 1)
            md = self.sync.store.load_md(1, entity=entity)
            country = "RB" if entity == "deal" else "UNKNOWN"
            self.assertIn(f"- Страна: {country}\n", md.split("## Лента касаний")[0])
            self.assertIn("- Страна: РБ\n", md.split("## Поля ")[1])
            self.assertIn("Участников И.", md)
            self.assertIn("Ответственный И.", md)
            self.assertIn("Второй, Третий", md)
            self.assertIn("Здравствуйте, синтетический разговор.", md)
        self.assertEqual(
            set(self.read_json("data/registry.json")),
            {"1", "2", "3", "lead:1", "lead:2", "lead:3"},
        )
        archives = list((self.root / "export").glob("*.zip"))
        self.assertEqual(len(archives), 1)
        with ZipFile(archives[0]) as archive:
            self.assertEqual(
                len([n for n in archive.namelist() if n.endswith(".md")]), 6
            )
            self.assertIn("manifest.json", archive.namelist())
            self.assertFalse(any(n.endswith(".jsonl") for n in archive.namelist()))
        # Имена и export_id используют штатные форматы времени вместо общего STAMP.
        self.assertEqual(
            self.digest(),
            "19762176cb307199487f7eea35367327c8d6e2f3d766fa474a36e254cd5ab3f2",
        )

    def test_snapshot_sqlite_imports_final_zip(self):
        self.cfg.SNAPSHOT_SQLITE_ENABLED = True
        manifest = self.run_sync()
        with closing(sqlite3.connect(self.cfg.SNAPSHOT_SQLITE_PATH)) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM snapshot_cards").fetchone(),
                (6,),
            )
            self.assertEqual(
                connection.execute("PRAGMA foreign_key_check").fetchall(), []
            )
            with ZipFile(next((self.root / "export").glob("*.zip"))) as archive:
                for name in archive.namelist():
                    entity, entity_id, _ = self.sync.snapshot_sqlite.file_identity(name)
                    if entity:
                        restored = self.sync.snapshot_sqlite.restore_card(
                            connection, manifest["export_id"], entity, entity_id
                        )
                        self.assertEqual(restored.encode("utf-8"), archive.read(name))
        self.assertEqual(self.read_json("data/progress.json")["sqlite_status"], "added")

    def test_snapshot_sqlite_failure_preserves_zip_and_state(self):
        self.cfg.SNAPSHOT_SQLITE_ENABLED = True
        with (
            closing(sqlite3.connect(self.cfg.SNAPSHOT_SQLITE_PATH)) as connection,
            connection,
        ):
            connection.execute("CREATE TABLE keep (value TEXT)")
        before = Path(self.cfg.SNAPSHOT_SQLITE_PATH).read_bytes()
        self.run_sync()
        self.assertTrue(list((self.root / "export").glob("*.zip")))
        self.assertTrue((self.root / "data" / "state.json").exists())
        self.assertEqual(self.read_json("data/progress.json")["sqlite_status"], "error")
        self.assertEqual(Path(self.cfg.SNAPSHOT_SQLITE_PATH).read_bytes(), before)

    def test_google_drive_upload_runs_after_sqlite_and_state(self):
        self.cfg.SNAPSHOT_SQLITE_ENABLED = self.cfg.GOOGLE_DRIVE_ENABLED = True

        def upload(database, archive, **kwargs):
            self.assertEqual(
                kwargs,
                {
                    "broker_url": self.cfg.OAUTH_BROKER_URL,
                    "connection_id": self.cfg.OAUTH_BROKER_CONNECTION_ID,
                    "api_key": self.cfg.OAUTH_BROKER_API_KEY,
                    "cf_access_client_id": self.cfg.CLOUDFLARE_ACCESS_CLIENT_ID,
                    "cf_access_client_secret": self.cfg.CLOUDFLARE_ACCESS_CLIENT_SECRET,
                    "folder_id": self.cfg.GOOGLE_DRIVE_FOLDER_ID,
                    "timeout": 1,
                    "retries": 0,
                },
            )
            self.assertTrue(database.is_file())
            self.assertTrue((self.root / "data" / "state.json").is_file())
            with closing(sqlite3.connect(database)) as connection:
                self.assertEqual(
                    connection.execute("SELECT COUNT(*) FROM snapshots").fetchone(),
                    (1,),
                )
            self.assertEqual(
                archive,
                self.root / "export" / "database" / "snapshots_2026_11_23 12-00.zip",
            )
            return "synthetic-id"

        with patch.object(
            self.sync.google_api, "upload_database", side_effect=upload
        ) as upload_mock:
            self.run_sync()
        upload_mock.assert_called_once()
        progress = self.read_json("data/progress.json")
        self.assertEqual(progress["google_drive_status"], "uploaded")
        self.assertEqual(progress["google_drive_file_id"], "synthetic-id")
        self.assertEqual(progress["stage"], "done")

    def test_snapshot_zip_removes_only_previous_top_level_zips_after_success(self):
        export = self.sync.export_llm
        root = self.root / "export"
        previous = root / "previous.zip"
        previous.write_bytes(b"previous")
        database = root / "database"
        database.mkdir()
        nested_zip = database / "keep.zip"
        nested_zip.write_bytes(b"database")
        jsonl = root / "keep.jsonl"
        jsonl.write_bytes(b"jsonl")
        self.run_sync()
        self.assertFalse(previous.exists())
        self.assertEqual(len(list(root.glob("*.zip"))), 1)
        self.assertEqual(nested_zip.read_bytes(), b"database")
        self.assertEqual(jsonl.read_bytes(), b"jsonl")
        self.assertFalse(list(root.glob(".snapshot-*")))
        ctx = export.ExportContext()
        current = next(root.glob("*.zip"))
        before = current.read_bytes()
        previous.write_bytes(b"previous")
        for target in ("zipfile.ZipFile.write", "os.replace"):
            with (
                self.subTest(target=target),
                patch(target, side_effect=OSError("isolated failure")),
                self.assertRaises(OSError),
            ):
                export.make_snapshot_zip(ctx)
            self.assertEqual(previous.read_bytes(), b"previous")
            self.assertEqual(current.read_bytes(), before)
            self.assertFalse(list(root.glob(".snapshot-*")))

    def test_database_stamp_uses_snapshot_time_and_same_separator_on_all_platforms(
        self,
    ):
        export = self.sync.export_llm
        ctx = export.ExportContext()
        for platform in ("posix", "nt"):
            with (
                self.subTest(platform=platform),
                patch.object(export.os, "name", platform),
            ):
                self.assertEqual(ctx.database_stamp, "2026_11_23 12-00")
                self.assertEqual(ctx.zip_stamp, "2026_11_23_12_00")

    def test_google_drive_failure_preserves_local_export_and_state(self):
        self.cfg.SNAPSHOT_SQLITE_ENABLED = self.cfg.GOOGLE_DRIVE_ENABLED = True
        with patch.object(
            self.sync.google_api, "upload_database", side_effect=OSError("secret")
        ):
            self.run_sync()
        progress = self.read_json("data/progress.json")
        self.assertEqual(progress["google_drive_status"], "error")
        self.assertNotIn("secret", json.dumps(progress))
        self.assertTrue((self.root / "data" / "state.json").is_file())
        self.assertTrue(Path(self.cfg.SNAPSHOT_SQLITE_PATH).is_file())
        self.assertTrue(list((self.root / "export").glob("*.zip")))

    def test_google_drive_does_not_upload_stale_database_after_import_failure(self):
        self.cfg.SNAPSHOT_SQLITE_ENABLED = self.cfg.GOOGLE_DRIVE_ENABLED = True
        with (
            patch.object(
                self.sync.snapshot_sqlite, "import_snapshot", side_effect=ValueError
            ),
            patch.object(self.sync.google_api, "upload_database") as upload,
        ):
            self.run_sync()
        upload.assert_not_called()
        self.assertNotIn("google_drive_status", self.read_json("data/progress.json"))

    def test_snapshot_drive_upload_uses_finished_zip_after_state_without_sqlite(self):
        self.cfg.GOOGLE_DRIVE_SNAPSHOT_ENABLED = True

        def upload(archive, **kwargs):
            self.assertTrue((self.root / "data" / "state.json").is_file())
            self.assertEqual(archive.parent, self.root / "export")
            self.assertTrue(archive.name.startswith("Снимок "))
            with ZipFile(archive) as snapshot:
                self.assertIn("manifest.json", snapshot.namelist())
                self.assertTrue(
                    any(name.endswith(".md") for name in snapshot.namelist())
                )
            self.assertEqual(
                kwargs,
                {
                    "broker_url": self.cfg.OAUTH_BROKER_URL,
                    "connection_id": self.cfg.OAUTH_BROKER_CONNECTION_ID,
                    "api_key": self.cfg.OAUTH_BROKER_API_KEY,
                    "cf_access_client_id": self.cfg.CLOUDFLARE_ACCESS_CLIENT_ID,
                    "cf_access_client_secret": self.cfg.CLOUDFLARE_ACCESS_CLIENT_SECRET,
                    "folder_id": self.cfg.GOOGLE_DRIVE_SNAPSHOT_FOLDER_ID,
                    "index_prefix": self.cfg.ZIP_INDEX_PREFIX,
                    "timeout": 1,
                    "retries": 0,
                },
            )
            self.assertEqual(
                self.read_json("data/progress.json")["stage"], "google_drive_snapshot"
            )
            indexed = archive.with_name(
                f"{self.cfg.ZIP_INDEX_PREFIX}0032 {archive.name}"
            )
            os.replace(archive, indexed)
            return "cards-id", indexed

        with patch.object(
            self.sync.google_api, "upload_snapshot", side_effect=upload
        ) as upload_mock:
            self.run_sync()
        upload_mock.assert_called_once()
        progress = self.read_json("data/progress.json")
        self.assertEqual(progress["stage"], "done")
        self.assertEqual(progress["google_drive_snapshot_status"], "uploaded")
        self.assertEqual(progress["google_drive_snapshot_file_id"], "cards-id")
        self.assertEqual(
            progress["zip"], "05.0002.0002.0001.0032 Снимок 2026_11_23_12_00.zip"
        )
        self.assertTrue((self.root / "export" / progress["zip"]).is_file())

    def test_snapshot_drive_failure_keeps_zip_state_and_sqlite_upload_result(self):
        self.cfg.GOOGLE_DRIVE_SNAPSHOT_ENABLED = True
        self.cfg.SNAPSHOT_SQLITE_ENABLED = self.cfg.GOOGLE_DRIVE_ENABLED = True
        with (
            patch.object(
                self.sync.google_api, "upload_database", return_value="database-id"
            ),
            patch.object(
                self.sync.google_api, "upload_snapshot", side_effect=OSError("secret")
            ),
        ):
            self.run_sync()
        progress = self.read_json("data/progress.json")
        self.assertEqual(progress["stage"], "done")
        self.assertEqual(progress["google_drive_status"], "uploaded")
        self.assertEqual(progress["google_drive_snapshot_status"], "error")
        self.assertNotIn("secret", json.dumps(progress))
        self.assertTrue((self.root / "data" / "state.json").is_file())
        self.assertTrue(list((self.root / "export").glob("*.zip")))
        self.assertTrue(Path(self.cfg.SNAPSHOT_SQLITE_PATH).is_file())

    def test_snapshot_drive_upload_survives_sqlite_import_or_upload_failure(self):
        self.cfg.GOOGLE_DRIVE_SNAPSHOT_ENABLED = True
        self.cfg.SNAPSHOT_SQLITE_ENABLED = self.cfg.GOOGLE_DRIVE_ENABLED = True
        for target in (
            (self.sync.snapshot_sqlite, "import_snapshot"),
            (self.sync.google_api, "upload_database"),
        ):
            with (
                self.subTest(target=target[1]),
                patch.object(*target, side_effect=OSError("synthetic failure")),
                patch.object(
                    self.sync.google_api,
                    "upload_snapshot",
                    side_effect=lambda archive, **kwargs: ("cards-id", archive),
                ) as upload,
            ):
                self.run_sync()
            upload.assert_called_once()
            self.assertEqual(
                self.read_json("data/progress.json")["google_drive_snapshot_status"],
                "uploaded",
            )

    def test_snapshot_drive_skips_disabled_upload_or_absent_zip(self):
        for enabled, make_zip, empty in (
            (False, True, False),
            (True, False, False),
            (True, True, True),
        ):
            with self.subTest(enabled=enabled, make_zip=make_zip, empty=empty):
                self.cfg.GOOGLE_DRIVE_SNAPSHOT_ENABLED = enabled
                self.cfg.MAKE_SNAPSHOT_ZIP = make_zip
                if empty:
                    self.cfg.EXPORT_TYPE = "full"
                    self.client.rows = {"deal": [], "lead": []}
                with patch.object(self.sync.google_api, "upload_snapshot") as upload:
                    self.run_sync()
                upload.assert_not_called()
                self.assertNotIn(
                    "google_drive_snapshot_status", self.read_json("data/progress.json")
                )

    def test_incremental_snapshot(self):
        self.run_sync()
        self.client.omit_closed = True
        self.client.trace.clear()
        manifest = self.run_sync()
        self.assertEqual(manifest["countries"], ["RB", "UNKNOWN"])
        self.assertEqual(manifest["update_mode"], "INCREMENTAL")
        self.assertEqual(manifest["overlap_from"], "2026-11-22T12:00:00+03:00")
        for ent in ("deals", "leads"):
            self.assertEqual(manifest[ent]["total"], 3)
            self.assertEqual(manifest[ent]["groups"]["completed"]["reused"], 1)
            self.assertEqual(manifest[ent]["groups"]["technical"]["reused"], 1)
        calls = [
            p for _, method, p in self.client.trace if method == "crm.activity.list"
        ]
        self.assertTrue(calls)
        self.assertTrue(all(p["filter"]["OWNER_ID"] == 1 for p in calls))
        self.assertEqual(
            self.digest(),
            "2e56c560d0633b3bdf293a13d21362e82e26357894053e62ac9b1a7da7042885",
        )

    def test_country_uses_category_or_source_and_preserves_crm_fields(self):
        export = self.sync.export_llm
        for category, expected in (
            (0, "RB"),
            (34, "RB"),
            (36, "RB"),
            (6, "RB"),
            (28, "RF"),
            (32, "RF"),
            (38, "RF"),
        ):
            for value in (category, str(category)):
                record = {
                    "ID": "1",
                    "CATEGORY_ID": value,
                    "_source": "Россия ON",
                    "_country": "OLD",
                    "UF_COUNTRY": "1",
                    "_fields": {"UF_COUNTRY": {"title": "Страна", "value": "РБ"}},
                }
                before = copy.deepcopy(record)
                with self.subTest(category=value):
                    self.assertEqual(export.entity_country(record), expected)
                    self.assertEqual(record, before)
        for value in (None, "", "bad", 22, 30, 999):
            with self.subTest(unknown_category=value):
                self.assertEqual(
                    export.entity_country(
                        {
                            "CATEGORY_ID": value,
                            "_source": "РБ ON",
                            "_fields": {
                                "UF_COUNTRY": {"title": "Страна", "value": "РБ"}
                            },
                        }
                    ),
                    "UNKNOWN",
                )
        for source, expected in (
            ("РБ ON, Сайт", "RB"),
            (" Россия OFF ", "RF"),
            ("рф ON", "RF"),
            ("РБреклама", "UNKNOWN"),
            ("Сайт Россия", "UNKNOWN"),
            (None, "UNKNOWN"),
        ):
            record = {"_source": source, "CATEGORY_ID": "28", "_country": "OLD"}
            before = copy.deepcopy(record)
            with self.subTest(source=source):
                self.assertEqual(export.entity_country(record, "lead"), expected)
                self.assertEqual(record, before)
        with self.assertRaises(ValueError):
            export.entity_country({}, "contact")

    def test_country_full_export_does_not_fill_empty_crm_country(self):
        for entity in ("deal", "lead"):
            self.client.rows[entity][0]["CATEGORY_ID"] = "28"
            self.client.rows[entity][0]["SOURCE_ID"] = "Россия ON, Сайт"
            self.client.rows[entity][1]["CATEGORY_ID"] = "6"
            self.client.rows[entity][1]["SOURCE_ID"] = "РБ ON, Сайт"
            self.client.rows[entity][1]["UF_COUNTRY"] = ""
        manifest = self.run_sync()
        self.assertEqual(manifest["countries"], ["RB", "RF", "UNKNOWN"])
        for entity in ("deal", "lead"):
            for did, expected in ((1, "RF"), (2, "RB")):
                record = self.sync.store.load_deal(did, entity=entity)
                self.assertEqual(record["_country"], expected)
                self.assertEqual(
                    self.sync.store.load_stats(did, entity=entity)["country"], expected
                )
                md = self.sync.store.load_md(did, entity=entity)
                self.assertIn(
                    f"- Страна: {expected}\n", md.split("## Лента касаний")[0]
                )
                fields_text = md.split("## Поля ")[1]
                if did == 1:
                    self.assertEqual(record["UF_COUNTRY"], "1")
                    self.assertEqual(record["_fields"]["UF_COUNTRY"]["value"], "РБ")
                    self.assertIn("- Страна: РБ\n", fields_text)
                else:
                    self.assertEqual(record["UF_COUNTRY"], "")
                    self.assertNotIn("UF_COUNTRY", record["_fields"])
                    self.assertNotIn("- Страна:", fields_text)
                filename = self.sync.export_llm.card_filename(
                    record, self.sync.export_llm.ExportContext(), entity=entity
                )
                self.assertIn(f"_{expected}_", filename)
                self.assertTrue(list((self.root / "export/snapshot").rglob(filename)))

    def test_reused_country_is_recalculated_without_changing_store(self):
        for entity in ("deal", "lead"):
            self.client.rows[entity][1]["CATEGORY_ID"] = "28"
            self.client.rows[entity][1]["SOURCE_ID"] = "Россия ON, Сайт"
        self.run_sync()
        originals = {}
        for entity in ("deal", "lead"):
            record = self.sync.store.load_deal(2, entity=entity)
            record["_country"] = "RB"
            md = self.sync.store.load_md(2, entity=entity).replace(
                "- Страна: RF\n", "- Страна: RB\n", 1
            )
            stats = self.sync.store.load_stats(2, entity=entity)
            stats["country"] = "RB"
            self.sync.store.save_artifacts(
                record,
                md,
                self.sync.store.load_tps(2, entity=entity),
                stats,
                entity=entity,
            )
            originals[entity] = md
        store_before = {
            p: p.read_bytes() for p in (self.root / "data/store").rglob("2.*")
        }
        for omit in (False, True):
            self.client.omit_closed = omit
            self.client.trace.clear()
            manifest = self.run_sync()
            self.assertTrue(manifest["is_complete"])
            for entity in ("deal", "lead"):
                ent_dir = self.sync.export_llm.ENTITY_DIR[entity]
                cards = list(
                    (self.root / "export/snapshot" / ent_dir).rglob("*_2_SNAP_*.md")
                )
                self.assertEqual(len(cards), 1)
                self.assertIn("_RF_", cards[0].name)
                self.assertEqual(
                    cards[0].read_text(encoding="utf-8"),
                    originals[entity].replace("- Страна: RB\n", "- Страна: RF\n", 1),
                )
                index = self.root / f"export/index_{entity}_completed.jsonl"
                self.assertEqual(
                    json.loads(index.read_text(encoding="utf-8"))["country"], "RF"
                )
            for path, content in store_before.items():
                self.assertEqual(path.read_bytes(), content)
            calls = [
                p for _, method, p in self.client.trace if method == "crm.activity.list"
            ]
            self.assertTrue(all(p["filter"]["OWNER_ID"] == 1 for p in calls))

    def test_country_header_patch_preserves_body_and_line_endings(self):
        export = self.sync.export_llm
        for newline in ("\n", "\r\n"):
            for has_country in (False, True):
                for anchor in ("Текущая стадия", "Текущий статус", "Источник"):
                    header = f"# Карточка\n\n- {anchor}: Пример\n"
                    old = header + ("- Страна: RB\n" if has_country else "")
                    body = "- Создана: дата\n\n## Лента касаний\n- Страна: Текст сообщения\n\n## Поля сделки\n- Страна: РБ\n"
                    original = (old + body).replace("\n", newline)
                    expected = (header + "- Страна: RF\n" + body).replace("\n", newline)
                    self.assertEqual(
                        export.update_card_country(original, "RF"), expected
                    )

    def test_refresh_names_recalculates_country(self):
        for entity in ("deal", "lead"):
            self.client.rows[entity][0]["CATEGORY_ID"] = "28"
            self.client.rows[entity][0]["SOURCE_ID"] = "Россия ON, Сайт"
        self.run_sync()
        for entity in ("deal", "lead"):
            record = self.sync.store.load_deal(1, entity=entity)
            record["_country"] = "RB"
            stats = self.sync.store.load_stats(1, entity=entity)
            stats["country"] = "RB"
            self.sync.store.save_artifacts(
                record,
                self.sync.store.load_md(1, entity=entity),
                self.sync.store.load_tps(1, entity=entity),
                stats,
                entity=entity,
            )
        refresh = load_script("refresh_names")
        self.client.trace.clear()
        with patch.object(sys, "argv", ["scripts/refresh_names.py", "--offline"]):
            refresh.main()
        self.assertFalse(self.client.trace)
        for entity in ("deal", "lead"):
            record = self.sync.store.load_deal(1, entity=entity)
            self.assertEqual(record["_country"], "RF")
            self.assertEqual(record["_fields"]["UF_COUNTRY"]["value"], "РБ")
            self.assertEqual(
                self.sync.store.load_stats(1, entity=entity)["country"], "RF"
            )
            md = self.sync.store.load_md(1, entity=entity)
            self.assertIn("- Страна: RF\n", md.split("## Лента касаний")[0])
            self.assertIn("- Страна: РБ\n", md.split("## Поля ")[1])

    def test_reused_lead_keeps_cached_source_if_dictionary_is_unavailable(self):
        self.run_sync()
        record = self.sync.store.load_deal(2, entity="lead")
        record["_source"] = "Россия ON, Сайт"
        self.sync.store.save_artifacts(
            record,
            self.sync.store.load_md(2, entity="lead"),
            self.sync.store.load_tps(2, entity="lead"),
            self.sync.store.load_stats(2, entity="lead"),
            entity="lead",
        )
        answer = self.client.answer

        def without_sources(kind, method, params):
            if (
                method == "crm.status.list"
                and params.get("filter", {}).get("ENTITY_ID") == "SOURCE"
            ):
                return []
            return answer(kind, method, params)

        with patch.object(self.client, "answer", side_effect=without_sources):
            manifest = self.run_sync()
        self.assertTrue(manifest["is_complete"])
        path = next(
            (self.root / "export/snapshot/Лиды/Завершенные").glob("*_2_SNAP_*.md")
        )
        self.assertIn("_RF_", path.name)
        self.assertIn(
            "- Страна: RF\n",
            path.read_text(encoding="utf-8").split("## Лента касаний")[0],
        )

    def test_country_copy_survives_failed_atomic_replace(self):
        export = self.sync.export_llm
        record = {"ID": "1", "CATEGORY_ID": "28", "_country": "RF"}
        md = "# Карточка\n\n- Страна: RB\n\n## Поля сделки\n- Страна: РБ\n"
        ctx = export.ExportContext()
        path = Path(export.write_deal_markdown_copy(md, record, "completed", ctx, {}))
        before = path.read_bytes()
        with (
            patch("os.replace", side_effect=OSError("Замена недоступна")),
            self.assertRaises(OSError),
        ):
            export.write_deal_markdown_copy(md, record, "completed", ctx, {})
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(Path(str(path) + ".tmp").exists())

    def test_reuse_requires_matching_schema_and_all_artifacts(self):
        self.run_sync()
        reg = self.read_json("data/registry.json")
        reg["2"]["schema_version"] = 1
        self.write_json("data/registry.json", reg)
        (self.root / "data/store/lead/tps/2.jsonl").unlink()
        self.client.trace.clear()
        manifest = self.run_sync()
        for ent in ("deals", "leads"):
            self.assertEqual(manifest[ent]["groups"]["completed"]["reused"], 0)
            self.assertEqual(manifest[ent]["groups"]["technical"]["reused"], 1)
        owners = {
            p["filter"]["OWNER_ID"]
            for _, m, p in self.client.trace
            if m == "crm.activity.list"
        }
        self.assertEqual(owners, {1, 2})

    def test_changed_closed_reexport_policy(self):
        self.run_sync()
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                for ent in ("deal", "lead"):
                    self.client.rows[ent][1]["DATE_MODIFY"] = (
                        "2026-11-23T12:01:00+03:00" if enabled else ISO
                    )
                self.cfg.REEXPORT_CLOSED_ON_CHANGE = enabled
                manifest = self.run_sync()
                for ent in ("deals", "leads"):
                    self.assertEqual(
                        manifest[ent]["groups"]["completed"]["reused"],
                        0 if enabled else 1,
                    )

    def test_entity_error_continues_and_is_retried(self):
        self.client.fail_ids = {2}
        manifest = self.run_sync()
        self.assertFalse(manifest["is_complete"])
        self.assertEqual(manifest["errors_count"], 2)
        self.assertEqual(manifest["deals"]["groups"]["technical"]["ids"], [3])
        self.assertEqual(
            self.read_json("data/state.json")["errors"], {"deals": [2], "leads": [2]}
        )
        self.client.fail_ids.clear()
        self.client.omit_closed = True
        self.client.trace.clear()
        manifest = self.run_sync()
        self.assertTrue(manifest["is_complete"])
        retries = [
            m for _, m, p in self.client.trace if p.get("filter", {}).get("@ID") == [2]
        ]
        self.assertEqual(retries, ["crm.deal.list", "crm.lead.list"])

    def test_arguments_are_rejected_before_api_or_export(self):
        for arguments in (
            ["--limit", "1"],
            ["--lead-limit", "1"],
            ["--deals", "1"],
            ["--leads", "1"],
            ["--no-transcribe"],
            ["--skip-transcribe"],
            ["--help"],
            ["unexpected"],
        ):
            with (
                self.subTest(arguments=arguments),
                patch.object(sys, "argv", ["sync.py", *arguments]),
                self.assertRaisesRegex(SystemExit, "не принимает аргументы"),
            ):
                self.sync.main()
        self.sync.B24Client.assert_not_called()
        self.assertEqual(self.cfg.DEAL_IDS, [])
        self.assertEqual(self.cfg.LEAD_IDS, [])
        self.assertEqual(self.cfg.DEALS_LIMIT, 0)
        self.assertEqual(self.cfg.LEADS_LIMIT, 0)
        self.assertFalse(list(self.root.rglob("*.json")))

    def test_config_limits_do_not_change_state_or_registry(self):
        self.run_sync()
        before = {
            p: (self.root / p).read_bytes()
            for p in ("data/state.json", "data/registry.json")
        }
        self.cfg.DEALS_LIMIT = self.cfg.LEADS_LIMIT = 1
        self.cfg.TRANSCRIBE_ENABLED = False
        manifest = self.run_sync()
        self.assertEqual(manifest["update_mode"], "FULL")
        self.assertEqual(manifest["deals"]["total"], 1)
        self.assertEqual(manifest["leads"]["total"], 1)
        for path, content in before.items():
            self.assertEqual((self.root / path).read_bytes(), content)
        tps = self.sync.store.load_tps(1)
        self.assertEqual(
            next(t for t in tps if t["event_type"] == "call")["content"][
                "transcript_status"
            ],
            "pending",
        )

    def test_deal_ids_skip_leads_without_explicit_lead_limit(self):
        self.cfg.DEAL_IDS = [1]
        self.cfg.TRANSCRIBE_ENABLED = False
        manifest = self.run_sync()
        self.assertEqual(manifest["deals"]["total"], 1)
        self.assertEqual(manifest["leads"]["total"], 0)
        self.assertFalse((self.root / "data/state.json").exists())
        self.assertFalse((self.root / "data/registry.json").exists())

    def test_config_lead_ids_enable_leads_in_limited_deal_run(self):
        self.cfg.DEAL_IDS = [1]
        self.cfg.LEAD_IDS = [2]
        manifest = self.run_sync()
        self.assertEqual(manifest["update_mode"], "FULL")
        self.assertEqual(manifest["deals"]["total"], 1)
        self.assertEqual(manifest["leads"]["total"], 1)
        self.assertTrue(self.sync.store.has_deal(2, entity="lead"))
        self.assertFalse((self.root / "data/state.json").exists())
        self.assertFalse((self.root / "data/registry.json").exists())

    def test_config_disables_transcription(self):
        self.cfg.DEAL_IDS = [1]
        self.cfg.TRANSCRIBE_ENABLED = False
        with patch.object(self.sync.transcribe, "transcribe_call") as external:
            self.run_sync()
            call = next(
                t for t in self.sync.store.load_tps(1) if t["event_type"] == "call"
            )
            self.assertEqual(call["content"]["transcript_status"], "pending")
            self.assertEqual(call["content"]["text"], "")
            external.assert_not_called()

    def test_disabled_groups_and_sources(self):
        self.cfg.PROCESS_TECHNICAL = False
        self.cfg.INCLUDE_COMMENTS = self.cfg.INCLUDE_TASKS = False
        self.cfg.INCLUDE_EMAILS = self.cfg.INCLUDE_MEETINGS = False
        manifest = self.run_sync()
        self.assertEqual(len(manifest["skipped"]), 2)
        for ent in ("deals", "leads"):
            self.assertEqual(manifest[ent]["total"], 2)
            self.assertEqual(manifest[ent]["groups"]["technical"]["ids"], [])
        self.assertEqual(
            {t["event_type"] for t in self.sync.store.load_tps(1)},
            {"stage_change", "call", "message"},
        )
        self.assertFalse(
            any(
                m in ("tasks.task.list", "crm.timeline.comment.list")
                for _, m, _ in self.client.trace
            )
        )

    def test_explicit_incremental_without_state_falls_back_to_full(self):
        self.cfg.EXPORT_TYPE = "incremental"
        self.assertEqual(self.run_sync()["update_mode"], "FULL")

    def test_main_chat_history_includes_old_sessions_pages_and_index_crm_links(self):
        module = self.sync.fetch_openlines
        original = self.client.result
        sessions = [
            {"id": 319, "chatId": 61, "dateCreate": "2024-01-01T00:00:00+00:00"},
            {"id": 321, "chatId": 61, "dateCreate": "2026-11-01T00:00:00+03:00"},
            {
                "id": 330,
                "chatId": 62,
                "dateCreate": "2026-11-02T00:00:00+03:00",
                "crmEntityType": "lead",
                "crmEntityId": "1",
                "source": "livechat",
            },
        ]
        listed = self.session_compare_source(module, sessions)
        calls = []

        def result(method, params=None):
            calls.append((method, copy.deepcopy(params)))
            if method == module.SESSION_LIST:
                return listed(method, params)
            if method == "imopenlines.session.history.get":
                sid = params["SESSION_ID"]
                if sid == 319:
                    page = (
                        self.chat_page("9", more=True, next_id=9, next_date=100)
                        if "LAST_ID" not in params
                        else self.chat_page("3")
                    )
                    for msg in page["message"].values():
                        msg.update(senderid="55", date="2024-01-01T01:00:00+00:00")
                    page.update(
                        chatId=61, sessionId=319, users={"55": {"name": "Оператор"}}
                    )
                    return page
                if sid == 330:
                    page = self.chat_page("7")
                    page.update(chatId=62, sessionId=330)
                    return page
                page = original(method, params)
                page["message"]["3"] = {
                    "id": "3",
                    "senderid": "55",
                    "date": "2024-01-01T01:00:00+00:00",
                    "text": "Сообщение 3",
                }
                return page
            return original(method, params)

        self.cfg.DATE_FROM = "2026-11-01"
        with patch.object(self.client, "result", side_effect=result):
            manifest = self.run_sync()
        self.assertTrue(manifest["is_complete"])
        for entity in ("deal", "lead"):
            for did in (1, 2, 3):
                messages = [
                    t
                    for t in self.sync.store.load_tps(did, entity=entity)
                    if t["event_type"] == "message"
                ]
                expected = {1, 3, 9, 7} if (entity, did) == ("lead", 1) else {1, 3, 9}
                self.assertEqual(
                    {int(t["source"]["message_id"]) for t in messages}, expected
                )
                self.assertEqual(len(messages), len(expected))
                self.assertEqual(
                    next(t for t in messages if int(t["source"]["message_id"]) == 3)[
                        "actor"
                    ]["user_id"],
                    55,
                )
                raw = self.read_json(f"raw/{entity}_{did}.json")["ol_chats"]
                self.assertEqual(raw[0]["session_ids"], [319, 321])
        histories = [
            params
            for method, params in calls
            if method == "imopenlines.session.history.get"
        ]
        self.assertEqual(
            Counter(p["SESSION_ID"] for p in histories), {319: 2, 321: 1, 330: 1}
        )
        self.assertTrue(all("CHAT_ID" not in params for params in histories))
        probes = [
            params
            for method, params in calls
            if method == module.SESSION_LIST and "dateCreateFrom" not in params
        ]
        self.assertEqual(len(probes), 1)

    def test_main_session_list_denied_once_marks_entities_for_retry_and_preserves_store(
        self,
    ):
        self.run_sync()
        before = Path(self.cfg.DATA_DIR) / "store" / "tps" / "1.jsonl"
        contents = before.read_bytes()
        original = self.client.result
        calls = []

        def result(method, params=None):
            calls.append(method)
            if method == self.sync.fetch_openlines.SESSION_LIST:
                raise self.sync.BitrixError(method, "TARIFF_RESTRICTION")
            return original(method, params)

        with patch.object(self.client, "result", side_effect=result):
            manifest = self.run_sync()
        self.assertFalse(manifest["is_complete"])
        self.assertEqual(manifest["errors_count"], 2)
        self.assertEqual(calls.count(self.sync.fetch_openlines.SESSION_LIST), 1)
        self.assertNotIn("imopenlines.session.history.get", calls)
        self.assertEqual(before.read_bytes(), contents)
        self.assertEqual(
            self.read_json("data/state.json")["errors"], {"deals": [1], "leads": [1]}
        )
        self.assertTrue(self.run_sync()["is_complete"])

    def test_main_chat_binding_error_and_invisible_sessions_are_not_empty_history(self):
        original = self.client.result
        for failure in ("bindings", "no_sessions"):
            with self.subTest(failure=failure):

                def result(method, params=None, failure=failure):
                    if failure == "bindings" and method == "imopenlines.crm.chat.get":
                        raise self.sync.BitrixError(method, "ACCESS_DENIED")
                    if (
                        failure == "no_sessions"
                        and method == self.sync.fetch_openlines.SESSION_LIST
                    ):
                        return {"sessions": [], "hasNextPage": False}
                    return original(method, params)

                with patch.object(self.client, "result", side_effect=result):
                    manifest = self.run_sync()
                self.assertFalse(manifest["is_complete"])
                self.assertEqual(manifest["errors_count"], 6)
                self.assertFalse(self.sync.store.has_deal(1))

    def test_old_session_failure_preserves_previous_raw_and_store(self):
        self.run_sync()
        before = {
            name: (self.root / name).read_bytes()
            for entity in ("deal", "lead")
            for name in (
                f"raw/{entity}_1.json",
                f"data/store/{'lead/' if entity == 'lead' else ''}tps/1.jsonl",
            )
        }
        self.cfg.DEAL_IDS = self.cfg.LEAD_IDS = [1]
        module = self.sync.fetch_openlines
        original = self.client.result
        sessions = [
            {"id": sid, "chatId": 61, "dateCreate": "2026-11-01T00:00:00+03:00"}
            for sid in (319, 321)
        ]
        listed = self.session_compare_source(module, sessions)

        def result(method, params=None):
            if method == module.SESSION_LIST:
                return listed(method, params)
            if (
                method == "imopenlines.session.history.get"
                and params["SESSION_ID"] == 319
            ):
                raise self.sync.BitrixError(method, "ACCESS_DENIED")
            return original(method, params)

        with patch.object(self.client, "result", side_effect=result):
            manifest = self.run_sync()
        self.assertFalse(manifest["is_complete"])
        self.assertEqual(manifest["errors_count"], 2)
        for name, data in before.items():
            self.assertEqual((self.root / name).read_bytes(), data)

    def test_no_chats_and_empty_session_list_is_complete(self):
        original = self.client.result

        def result(method, params=None):
            if method == self.sync.fetch_openlines.SESSION_LIST:
                return {"sessions": [], "hasNextPage": False}
            if method == "imopenlines.crm.chat.get":
                return []
            return original(method, params)

        with patch.object(self.client, "result", side_effect=result):
            self.assertTrue(self.run_sync()["is_complete"])
        self.assertEqual(self.read_json("raw/deal_1.json")["ol_chats"], [])

    def test_session_list_call_limit_and_invalid_rows_fail_closed(self):
        module = self.sync.fetch_openlines
        client = Mock()
        session = {"id": 1, "chatId": 61, "dateCreate": "2026-01-01T00:00:00+00:00"}
        client.result.return_value = {"sessions": [session], "hasNextPage": False}
        with self.assertRaisesRegex(module.SessionListError, "SESSION_LIST_CALL_LIMIT"):
            module.collect_sessions(client, module.stamp(ISO), max_calls=1)
        self.assertEqual(client.result.call_count, 1)
        for value in (0, -1, True, 1.5):
            client.reset_mock()
            with self.subTest(value=value), self.assertRaises(ValueError):
                module.collect_sessions(client, module.stamp(ISO), max_calls=value)
            client.result.assert_not_called()
        for row in (
            None,
            {},
            {**session, "chatId": True},
            {**session, "id": 1.5},
            {**session, "dateCreate": "2026-01-01"},
        ):
            client.result.return_value = {"sessions": [row], "hasNextPage": False}
            with self.subTest(row=row), self.assertRaises(module.SessionListError):
                module.collect_sessions(client, module.stamp(ISO))

    def test_chat_jsonl_readers_preserve_unicode_separators(self):
        rows = [
            {"id": 1, "text": "Сообщение\u0085продолжение\u2028строка\u2029абзац"},
            {"id": 2, "text": "Вторая запись\nс обычным переносом"},
        ]
        path = self.root / "messages.jsonl"
        readers = (
            importlib.import_module("chat_refresh").read_jsonl,
            load_script("compare_chat_sessions").read_jsonl,
        )
        for newline in ("\n", "\r\n"):
            for final_newline in (False, True):
                content = newline.join(
                    [
                        "",
                        json.dumps(rows[0], ensure_ascii=False),
                        " \t",
                        json.dumps(rows[1], ensure_ascii=False),
                    ]
                ) + (newline if final_newline else "")
                data = content.encode("utf-8")
                path.write_bytes(data)
                for reader in readers:
                    with self.subTest(
                        reader=reader.__module__,
                        newline=repr(newline),
                        final_newline=final_newline,
                    ):
                        self.assertEqual(reader(path), rows)
                        self.assertEqual(path.read_bytes(), data)

    def test_chat_jsonl_readers_reject_truncated_json(self):
        path = self.root / "truncated.jsonl"
        data = '{"id": 1}\n{"text": "Оборванное сообщение'.encode()
        path.write_bytes(data)
        readers = (
            importlib.import_module("chat_refresh").read_jsonl,
            load_script("compare_chat_sessions").read_jsonl,
        )
        for reader in readers:
            with self.subTest(reader=reader.__module__):
                with self.assertRaises(json.JSONDecodeError):
                    reader(path)
                self.assertEqual(path.read_bytes(), data)

    def prepare_chat_update(self, *, missing=False, denied=False, supplemental=False):
        """Старый снимок со служебной строкой; новая история содержит старую сессию."""
        self.cfg.SNAPSHOT_SQLITE_ENABLED = True
        with patch.object(
            self.sync.fetch_openlines, "is_system_message", return_value=False
        ):
            self.run_sync()
        module = importlib.import_module("chat_refresh")
        output = self.root / "data/chat_refresh/refresh_test"
        databases = ["data/sqlite3_snapshots.db"]
        if supplemental:
            import source_sqlite
            from import_snapshot import import_snapshot

            manifest = self.read_json("export/snapshot/manifest.json")
            metadata = {
                entity: self.read_json(f"data/{entity}_fields_meta.json")
                for entity in ("deal", "lead")
            }
            source_sqlite.write_snapshot(
                self.root / "data/sqlite3_structured.db",
                manifest,
                lambda: source_sqlite.store_records(
                    self.root / "data", self.root / "export", manifest
                ),
                metadata,
            )
            import_snapshot(
                next((self.root / "export").glob("*.zip")),
                self.root / "data/sqlite3.db",
            )
            databases += ["data/sqlite3_structured.db", "data/sqlite3.db"]
        # Рендер не должен менять шапку даже при обновившемся локальном справочнике.
        users = self.read_json("data/users_cache.json")
        users["42"]["name"] = "Новое имя ответственного"
        self.write_json("data/users_cache.json", users)
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        original = self.client.result
        sessions = [
            {"id": sid, "chatId": 61, "dateCreate": "2026-11-01T00:00:00+03:00"}
            for sid in (319, 321)
        ]
        pages = self.session_compare_source(self.sync.fetch_openlines, sessions)
        client = Mock()

        def result(method, params=None):
            if method == self.sync.fetch_openlines.SESSION_LIST:
                return pages(method, params)
            if method == "imopenlines.session.history.get":
                if denied:
                    raise self.sync.BitrixError(
                        method, "ACCESS_DENIED", "https://example.invalid/private-value"
                    )
                if params["SESSION_ID"] == 319:
                    page = self.chat_page("3")
                    page.update(chatId=61, sessionId=319)
                    page["message"]["3"]["senderid"] = "17"
                    page["message"]["3"]["text"] = ""
                    page["message"]["3"]["params"] = {"fileId": [777]}
                    page["files"] = {
                        "777": {"urldownload": "https://example.invalid/refresh"}
                    }
                    return page
                page = original(method, params)
                page["message"]["1"]["text"] = "Уточнённое сообщение"
                if missing:
                    page["message"].pop("1")
                return page
            if method != "imopenlines.crm.chat.get":
                raise AssertionError(f"Посторонний источник: {method}")
            return original(method, params)

        client.result.side_effect = result
        report = module.prepare(self.root, output, client, databases=databases)
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.assertNotIn("private-value", json.dumps(report))
        return module, output, report, before

    def test_refresh_chats_prepare_apply_and_rollback_preserve_other_data(self):
        module, output, report, before = self.prepare_chat_update()
        self.assertEqual(report["status"], "ready")
        self.assertEqual(
            report["summary"],
            {
                "added": 6,
                "changed": 6,
                "removed_service": 6,
                "missing": 0,
                "entities": 6,
            },
        )
        old_tps = {
            (entity, did): self.sync.store.load_tps(did, entity=entity)
            for entity in ("deal", "lead")
            for did in (1, 2, 3)
        }
        old_md = {
            key: self.sync.store.load_md(key[1], entity=key[0]) for key in old_tps
        }
        self.assertEqual(module.apply(self.root, output)["status"], "applied")
        self.assertEqual(module.apply(self.root, output)["status"], "applied")
        self.assertEqual(
            (self.root / "data/state.json").read_bytes(),
            before[self.root / "data/state.json"],
        )
        for (entity, did), old in old_tps.items():
            tps = self.sync.store.load_tps(did, entity=entity)
            self.assertEqual(
                [t for t in tps if not module.message_key(t)],
                [t for t in old if not module.message_key(t)],
            )
            self.assertEqual(
                {int(t["source"]["message_id"]) for t in tps if module.message_key(t)},
                {1, 3},
            )
            self.assertIn(
                "https://example.invalid/refresh",
                self.sync.store.load_md(did, entity=entity),
            )
            self.assertEqual(
                self.read_json(f"raw/{entity}_{did}.json")["ol_chats"][0][
                    "session_ids"
                ],
                [319, 321],
            )
            self.assertEqual(
                self.sync.store.load_md(did, entity=entity).split("## Лента касаний")[
                    0
                ],
                old_md[entity, did].split("## Лента касаний")[0],
            )
        with closing(sqlite3.connect(self.cfg.SNAPSHOT_SQLITE_PATH)) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM snapshots").fetchone(), (2,)
            )
        manifest = self.read_json("export/snapshot/manifest.json")
        self.assertEqual(manifest["update_mode"], "CHAT_REFRESH")
        self.assertEqual(manifest["deals"]["total"], 3)
        self.assertTrue((self.root / report["archive"]).is_file())
        self.assertEqual(module.rollback(self.root, output)["status"], "rolled_back")
        self.assertEqual(module.rollback(self.root, output)["status"], "rolled_back")
        actual = {
            p: p.read_bytes()
            for p in self.root.rglob("*")
            if p.is_file() and not p.is_relative_to(output)
        }
        self.assertEqual(actual, before)

    def test_refresh_chats_blocks_missing_message_and_api_denial(self):
        module, output, report, before = self.prepare_chat_update(missing=True)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual(report["summary"]["missing"], 6)
        with self.assertRaisesRegex(module.RefreshError, "PREPARATION_NOT_READY"):
            module.apply(self.root, output)
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_refresh_chats_blocks_api_denial_without_data_loss(self):
        module, output, report, before = self.prepare_chat_update(denied=True)
        self.assertEqual(report["status"], "blocked")
        self.assertEqual({e["code"] for e in report["errors"]}, {"ACCESS_DENIED"})
        with self.assertRaises(module.RefreshError):
            module.apply(self.root, output)
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_refresh_chats_refuses_stale_sources_and_modified_candidate(self):
        module, output, report, before = self.prepare_chat_update()
        path = self.root / "data/state.json"
        original = path.read_bytes()
        path.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(module.RefreshError, "SOURCES_CHANGED"):
            module.apply(self.root, output)
        path.write_bytes(original)
        target = next(op for op in report["operations"] if op["after"] is not None)
        (output / "candidate" / target["path"]).write_bytes(b"tampered")
        with self.assertRaisesRegex(module.RefreshError, "CANDIDATE_CHANGED"):
            module.apply(self.root, output)
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_refresh_chats_apply_failure_rolls_back_and_can_retry(self):
        module, output, _, before = self.prepare_chat_update()
        copy_file = module.atomic_copy
        failed = False

        def fail_once(source, target):
            nonlocal failed
            if target == self.root / "data/store/tps/2.jsonl" and not failed:
                failed = True
                raise OSError("synthetic")
            return copy_file(source, target)

        with (
            patch.object(module, "atomic_copy", side_effect=fail_once),
            self.assertRaises(OSError),
        ):
            module.apply(self.root, output)
        self.assertTrue(failed)
        self.assertEqual(
            module.read_json(output / "journal.json")["status"], "rolled_back"
        )
        actual = {
            p: p.read_bytes()
            for p in self.root.rglob("*")
            if p.is_file() and not p.is_relative_to(output)
        }
        self.assertEqual(actual, before)
        self.assertEqual(module.apply(self.root, output)["status"], "applied")
        path = self.root / "data/state.json"
        path.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(module.RefreshError, "SOURCES_CHANGED_AFTER_APPLY"):
            module.rollback(self.root, output)

    def test_refresh_chats_cli_plan_is_read_only_and_offline_commands_need_no_config(
        self,
    ):
        module, output, _, before = self.prepare_chat_update()
        with patch.dict(sys.modules, {"config": None}), redirect_stdout(io.StringIO()):
            self.assertEqual(module.main([], root=self.root), 0)
            self.assertEqual(module.main(["--apply", str(output)], root=self.root), 0)
            self.assertEqual(
                module.main(["--rollback", str(output)], root=self.root), 0
            )
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_refresh_chats_updates_optional_sqlite_databases_and_rolls_back(self):
        module, output, report, before = self.prepare_chat_update(supplemental=True)
        self.assertEqual(report["status"], "ready", report["errors"])
        module.apply(self.root, output)
        for name in report["databases"]:
            with closing(sqlite3.connect(self.root / name)) as db:
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM snapshots").fetchone(), (2,)
                )
        module.rollback(self.root, output)
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_refresh_chats_interrupted_apply_requires_rollback(self):
        module, output, report, before = self.prepare_chat_update()
        # Имитировать завершённые резервные копии и одну запись до аварии процесса.
        for op in report["operations"]:
            if op["before"] is not None:
                module.atomic_copy(
                    self.root / op["path"], output / "backup" / op["path"]
                )
        op = next(op for op in report["operations"] if op["after"] is not None)
        module.atomic_copy(output / "candidate" / op["path"], self.root / op["path"])
        module.save_json(output / "journal.json", {"status": "applying"})
        with self.assertRaisesRegex(module.RefreshError, "ROLLBACK_REQUIRED"):
            module.apply(self.root, output)
        module.rollback(self.root, output)
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_refresh_chats_rejects_path_escape_and_busy_sqlite(self):
        module, output, _, _ = self.prepare_chat_update()
        report = module.read_json(output / "report.json")
        report["operations"][0]["path"] = "../config.py"
        module.save_json(output / "report.json", report)
        with self.assertRaisesRegex(module.RefreshError, "UNSAFE_PATH"):
            module.apply(self.root, output)
        wal = self.root / "data/sqlite3_snapshots.db-wal"
        wal.write_bytes(b"busy")
        client = Mock()
        with self.assertRaisesRegex(module.RefreshError, "SQLITE_BUSY"):
            module.prepare(
                self.root, output, client, databases=["data/sqlite3_snapshots.db"]
            )
        client.result.assert_not_called()

    def test_refresh_chats_cli_prepare_closes_client_and_keeps_shared_logs(self):
        self.run_sync()
        module = importlib.import_module("chat_refresh")
        client = Mock()
        client.result.side_effect = self.client.result
        for filename in ("debug.log", "error.log"):
            (self.root / filename).write_text("before", encoding="utf-8")
        with (
            patch("api_client.B24Client", return_value=client),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(module.main(["--prepare"], root=self.root), 0)
        client.session.close.assert_called_once()
        for filename in ("debug.log", "error.log"):
            self.assertEqual((self.root / filename).read_text(), "before")
        runs = list((self.root / "data/chat_refresh").iterdir())
        self.assertEqual(len(runs), 1)
        self.assertEqual(module.read_json(runs[0] / "report.json")["status"], "ready")
        self.assertFalse((self.root / "data/workspace.lock").exists())

    def test_refresh_chats_refuses_wrong_portal_before_api(self):
        self.run_sync()
        module = importlib.import_module("chat_refresh")
        self.cfg.PORTAL_URL = "https://another.invalid"
        client = Mock()
        with self.assertRaisesRegex(module.RefreshError, "PORTAL_MISMATCH"):
            module.prepare(self.root, self.root / "data/chat_refresh/check", client)
        client.result.assert_not_called()

    def test_refresh_chats_keeps_crlf_header_and_fields(self):
        self.run_sync()
        module = importlib.import_module("chat_refresh")
        original = (
            self.sync.store.load_md(1).replace("\r\n", "\n").replace("\n", "\r\n")
        )
        rendered = (
            original.replace("\r\n", "\n")
            .replace("- Ответственный:", "- Другой ответственный:")
            .replace("  Сообщение", "  Изменённое сообщение")
        )
        refreshed = module.timeline_only(original, rendered, "deal")
        self.assertEqual(
            refreshed.split("## Лента касаний")[0],
            original.split("## Лента касаний")[0],
        )
        self.assertEqual(
            refreshed.split("## Поля сделки")[1], original.split("## Поля сделки")[1]
        )
        self.assertIn("Изменённое сообщение", refreshed)
        self.assertEqual(refreshed.count("\n"), refreshed.count("\r\n"))

    def test_workspace_lock_blocks_sync_before_api(self):
        lock = importlib.import_module("workspace_lock")
        with (
            lock.exclusive_workspace(Path(self.cfg.DATA_DIR)),
            self.assertRaisesRegex(RuntimeError, "WORKSPACE_BUSY"),
        ):
            self.run_sync()
        self.assertEqual(self.client.trace, [])
        self.assertFalse((self.root / "data/workspace.lock").exists())

    def test_chat_system_templates_and_existing_filters(self):
        texts = (
            "Начат новый диалог №123",
            "Обращение направлено на всех участников очереди",
            "Обращение направлено на Оператор Тестовый (ответственного в CRM)",
            "Обращение также направлено Оператор Тестовый",
            "Оператор Тестовый начал работу с диалогом",
            "Оператор Тестовый начала работу с диалогом",
            "Оператор Тестовый завершил работу с диалогом",
            "Оператор Тестовый завершила работу с диалогом",
            "Оператор Тестовый завершил текущий диалог",
            "Оператор Тестовый переадресовал диалог на Второй Оператор",
            "Оператор Тестовый переадресовала диалог на Второй Оператор",
            "К чату присоединился Оператор Тестовый",
            "К чату присоединилась Оператор Тестовый",
            "Автоматическое завершение диалога",
            "Диалог завершен.",
            "Диалог завершён.",
            "Диалог снят с оператора, так как оператор уволен",
            "У Оператор Тестовый начался рабочий день. Теперь этот оператор тоже может видеть обращение",
            "В данном канале у оператора ограничено время на ответ. Подробнее в статье.",
            "Создан новый лид",
            "Создана новая сделка",
            "Оценка работы оператора",
            "A new lead has been created",
            "Рейтинг диалога",
            " [b]НАЧАТ\u00a0НОВЫЙ[/b]\n диалог №123 ",
        )
        for text in texts:
            for sender in ("0", 0):
                with self.subTest(text=text, sender=sender):
                    self.assertTrue(
                        self.sync.fetch_openlines.is_system_message(
                            {"sender_id": sender, "text": text, "params": {}}
                        )
                    )
        self.assertTrue(
            self.sync.fetch_openlines.is_system_message(
                {"sender_id": "0", "text": "Карточка CRM", "params": {"attach": [1]}}
            )
        )

    def test_chat_filter_preserves_authored_and_unknown_zero_sender_messages(self):
        for text in (
            "Начат новый диалог №123",
            "Оператор Тестовый завершил работу с диалогом",
            "Создан новый лид",
        ):
            for sender in ("17", 17, "42578"):
                with self.subTest(text=text, sender=sender):
                    self.assertFalse(
                        self.sync.fetch_openlines.is_system_message(
                            {
                                "sender_id": sender,
                                "text": text,
                                "params": {"attach": [1]},
                            }
                        )
                    )
        for text in (
            "Здравствуйте! Нужна мебель",
            "Спасибо, что обратились в нашу компанию.",
            "Здравствуйте, это чат-бот компании. Какой у вас вопрос?",
            "Что означает «Начат новый диалог №123»?",
            "Начат новый диалог №123 — это уведомление, которое я вижу",
            "Я завершил работу с диалогом и хочу уточнить заказ",
            "Диалог завершён, но заказ ещё не готов",
            "Переданы дополнительные данные: ссылка на исходный пост",
            "Неизвестное уведомление",
            "",
        ):
            with self.subTest(text=text):
                self.assertFalse(
                    self.sync.fetch_openlines.is_system_message(
                        {"sender_id": "0", "text": text, "params": {}}
                    )
                )
        self.assertFalse(
            self.sync.fetch_openlines.is_system_message(
                {"text": "Начат новый диалог №123"}
            )
        )

    def test_main_export_filters_service_messages_but_keeps_them_in_raw(self):
        self.cfg.DEAL_IDS = self.cfg.LEAD_IDS = [1]
        original = self.client.result

        def result(method, params=None):
            response = original(method, params)
            if method == "imopenlines.session.history.get":
                for mid, sender, text in (
                    (10, "0", "Начат новый диалог №123"),
                    (11, "0", "Обращение направлено на всех участников очереди"),
                    (12, "0", "Оператор Тестовый завершил работу с диалогом"),
                    (20, "0", "Здравствуйте! Нужна мебель"),
                    (21, "17", "Начат новый диалог №123"),
                ):
                    response["message"][str(mid)] = {
                        "id": str(mid),
                        "senderid": sender,
                        "date": ISO,
                        "text": text,
                    }
            return response

        with patch.object(self.client, "result", side_effect=result):
            self.run_sync()
        for entity in ("deal", "lead"):
            messages = [
                t
                for t in self.sync.store.load_tps(1, entity=entity)
                if t["event_type"] == "message"
            ]
            self.assertEqual(
                {int(t["source"]["message_id"]) for t in messages}, {1, 20, 21}
            )
            actors = {
                int(t["source"]["message_id"]): t["actor"]["type"] for t in messages
            }
            self.assertEqual(actors, {1: "manager", 20: "client", 21: "manager"})
            raw = self.read_json(f"raw/{entity}_1.json")["ol_chats"][0]["messages"]
            self.assertEqual({int(m["id"]) for m in raw}, {1, 2, 10, 11, 12, 20, 21})

    @staticmethod
    def chat_page(*ids, more=False, next_id=None, next_date=None):
        """Синтетическая страница документированного ответа истории сессии."""
        return {
            "sessionId": 321,
            "hasNextPage": more,
            "nextId": next_id,
            "nextDate": next_date,
            "message": {
                str(mid): {"id": mid, "date": ISO, "text": f"Сообщение {mid}"}
                for mid in ids
            },
            "users": {},
        }

    def test_chat_session_pages_merge_users_deduplicate_and_sort_numeric_ids(self):
        first = self.chat_page("10", "9", more=True, next_id="9", next_date="100")
        first["users"] = {"17": {"name": "Менеджер"}}
        last = self.chat_page(9, "2")
        last["users"] = {"20": {"name": "Коннектор", "connector": True}}
        client = Mock()
        client.result.side_effect = [first, last]
        messages, users = self.sync.fetch_openlines.get_chat_history(client, "61")
        self.assertEqual([int(m["id"]) for m in messages], [2, 9, 10])
        self.assertEqual(users["17"], {"name": "Менеджер", "is_bot": False})
        self.assertTrue(users["20"]["is_bot"])
        self.assertEqual(
            [c.args for c in client.result.call_args_list],
            [
                ("imopenlines.session.history.get", {"CHAT_ID": 61}),
                (
                    "imopenlines.session.history.get",
                    {"SESSION_ID": 321, "LAST_ID": 9, "LAST_DATE": 100},
                ),
            ],
        )

    def test_chat_session_short_page_continues_until_explicit_end(self):
        client = Mock()
        client.result.side_effect = [
            self.chat_page("10", more=True, next_id=10, next_date=100),
            self.chat_page(),
        ]
        messages, _ = self.sync.fetch_openlines.get_chat_history(client, 61)
        self.assertEqual([m["id"] for m in messages], ["10"])
        self.assertEqual(client.result.call_count, 2)

    def test_chat_files_are_joined_across_pages_and_missing_ids_remain(self):
        first = self.chat_page(10, more=True, next_id=10, next_date=100)
        first["message"]["10"]["params"] = {"fileId": [501, 502, 503]}
        first["files"] = {
            "501": {"id": 501, "urldownload": "https://example.invalid/501"}
        }
        last = self.chat_page()
        last["files"] = {
            "502": {"id": 502, "urldownload": "https://example.invalid/502"}
        }
        client = Mock()
        client.result.side_effect = [first, last]
        messages, _ = self.sync.fetch_openlines.get_chat_history(client, 61)
        self.assertEqual([f["id"] for f in messages[0]["files"]], [501, 502, 503])
        self.assertEqual(
            messages[0]["files"][1]["urldownload"], "https://example.invalid/502"
        )
        self.assertEqual(messages[0]["files"][2], {"id": 503})

    def test_attachments_survive_sync_for_deals_and_leads(self):
        original = self.client.answer

        def answer(kind, method, params):
            response = original(kind, method, params)
            if method == "imopenlines.session.history.get":
                response["message"]["80"] = {
                    "id": "80",
                    "senderid": "17",
                    "date": ISO,
                    "text": "",
                    "params": {"fileId": [501, 502]},
                }
                response["files"] = {
                    "501": {
                        "id": 501,
                        "type": "image",
                        "urldownload": "https://example.invalid/chat",
                    },
                    "502": {
                        "id": 502,
                        "name": "document.pdf",
                        "urldownload": "https://example.invalid/doc",
                    },
                }
            if method == "crm.timeline.comment.list":
                response[0]["FILES"] = {
                    "601": {
                        "id": 601,
                        "urlDownload": "https://example.invalid/comment",
                    },
                    "602": {"id": 602, "urlDownload": "https://example.invalid/second"},
                }
            return response

        with patch.object(self.client, "answer", side_effect=answer):
            self.run_sync()
        for entity in ("deal", "lead"):
            rows = self.sync.store.load_tps(1, entity=entity)
            msg = next(t for t in rows if str(t["source"].get("message_id")) == "80")
            comment = next(t for t in rows if t["event_type"] == "comment")
            self.assertEqual(
                [f["id"] for f in msg["content"]["attachments"]], [501, 502]
            )
            self.assertEqual(
                [f["id"] for f in comment["content"]["attachments"]], [601, 602]
            )
            raw = self.read_json(f"raw/{entity}_1.json")
            raw_msg = next(m for m in raw["ol_chats"][0]["messages"] if m["id"] == "80")
            self.assertEqual(
                raw_msg["files"][0]["urldownload"], "https://example.invalid/chat"
            )
            card = self.sync.store.load_md(1, entity=entity)
            for url in ("chat", "doc", "comment", "second"):
                self.assertIn(f"https://example.invalid/{url}", card)

    def test_chat_session_repeated_cursor_and_page_limit_are_errors(self):
        page = self.chat_page("10", more=True, next_id=10, next_date=100)
        for max_pages, calls, reason in (
            (1, 1, "предел страниц"),
            (5, 2, "повтор курсора"),
        ):
            with self.subTest(max_pages=max_pages):
                client = Mock()
                client.result.return_value = page
                with self.assertRaisesRegex(self.sync.BitrixError, reason):
                    self.sync.fetch_openlines.get_chat_history(client, 61, max_pages)
                self.assertEqual(client.result.call_count, calls)

    def test_chat_session_invalid_cursor_and_missing_end_flag_are_errors(self):
        pages = [
            None,
            [],
            {"message": {}, "users": {}},
            {**self.chat_page(), "hasNextPage": "false"},
            {**self.chat_page(), "message": {"bad": {"id": "bad"}}},
            {**self.chat_page(), "message": ["bad"]},
            {**self.chat_page(), "users": ["bad"]},
            {**self.chat_page(), "users": {"17": None}},
        ]
        for field in ("nextId", "nextDate", "sessionId"):
            for value in (None, 0, -1, True, "bad", 1.5):
                page = self.chat_page("10", more=True, next_id=10, next_date=100)
                page[field] = value
                pages.append(page)
        for page in pages:
            with self.subTest(page=page):
                client = Mock()
                client.result.return_value = page
                with self.assertRaisesRegex(
                    self.sync.BitrixError, "INCOMPLETE_HISTORY"
                ):
                    self.sync.fetch_openlines.get_chat_history(client, 61)
                self.assertEqual(client.result.call_count, 1)

    def test_chat_session_change_is_an_error(self):
        for session_id in (322, None):
            with self.subTest(session_id=session_id):
                client = Mock()
                last = self.chat_page("2")
                last["sessionId"] = session_id
                client.result.side_effect = [
                    self.chat_page("10", more=True, next_id=10, next_date=100),
                    last,
                ]
                with self.assertRaisesRegex(self.sync.BitrixError, "сессии"):
                    self.sync.fetch_openlines.get_chat_history(client, 61)

    def test_explicit_chat_session_uses_session_id_and_checks_chat(self):
        page = self.chat_page("10")
        page["chatId"] = 61
        client = Mock()
        client.result.return_value = page
        messages, _ = self.sync.fetch_openlines.get_chat_history(
            client, 61, session_id=321
        )
        self.assertEqual(len(messages), 1)
        client.result.assert_called_once_with(
            "imopenlines.session.history.get", {"SESSION_ID": 321}
        )
        for chat_id in (62, None):
            with self.subTest(chat_id=chat_id):
                page["chatId"] = chat_id
                with self.assertRaisesRegex(self.sync.BitrixError, "чату"):
                    self.sync.fetch_openlines.get_chat_history(
                        client, 61, session_id=321
                    )

    def session_compare_source(self, module, sessions):
        """Страницы списка по одному элементу, включая дробные границы периодов."""

        def result(method, params):
            self.assertEqual(method, module.SESSION_LIST)
            if "dateCreateFrom" not in params:
                return {"sessions": sessions[:1], "hasNextPage": len(sessions) > 1}
            start, end = (
                module.stamp(params["dateCreateFrom"]),
                module.stamp(params["dateCreateTo"]),
            )
            self.assertLessEqual(end - start, timedelta(days=365))
            self.assertLessEqual(params["offset"], module.MAX_OFFSET)
            selected = [
                s for s in sessions if start <= module.stamp(s["dateCreate"]) <= end
            ]
            offset = params["offset"]
            return {
                "sessions": selected[offset : offset + 1],
                "hasNextPage": offset + 1 < len(selected),
            }

        return result

    def test_session_compare_lists_full_history_with_overlapping_year_windows(self):
        module = self.sync.fetch_openlines
        dates = (
            "2024-01-01T00:00:00+00:00",
            "2024-12-31T00:00:00.500+00:00",
            "2025-04-01T00:00:00+00:00",
        )
        sessions = [
            {"id": i, "chatId": 61, "dateCreate": date}
            for i, date in enumerate(dates, 1)
        ]
        client = Mock()
        client.result.side_effect = self.session_compare_source(module, sessions)
        result = module.collect_sessions(
            client, module.stamp("2025-05-01T00:00:00+00:00")
        )
        self.assertEqual(set(result), {1, 2, 3})
        self.assertGreater(client.result.call_count, 3)

    def test_session_compare_splits_window_before_offset_limit(self):
        module = self.sync.fetch_openlines
        sessions = [
            {"id": i, "chatId": 61, "dateCreate": f"2026-01-0{i}T00:00:00+00:00"}
            for i in range(1, 5)
        ]
        client = Mock()
        with patch.object(module, "MAX_OFFSET", 2):
            client.result.side_effect = self.session_compare_source(module, sessions)
            result = module.collect_sessions(
                client, module.stamp("2026-01-04T00:00:00+00:00")
            )
        self.assertEqual(set(result), {1, 2, 3, 4})
        self.assertTrue(
            any(
                c.args[1].get("dateCreateFrom") not in (None, sessions[0]["dateCreate"])
                for c in client.result.call_args_list
            )
        )

    def test_session_compare_repeated_or_invalid_pages_and_budget_are_errors(self):
        module = self.sync.fetch_openlines
        session = {"id": 1, "chatId": 61, "dateCreate": "2026-01-01T00:00:00+00:00"}
        client = Mock()
        client.result.return_value = {"sessions": [session], "hasNextPage": True}
        with self.assertRaisesRegex(module.SessionListError, "REPEATED_SESSION_PAGE"):
            module.collect_sessions(client, module.stamp("2026-01-02T00:00:00+00:00"))
        for result in (
            None,
            {"sessions": [], "hasNextPage": True},
            {"sessions": [], "hasNextPage": "false"},
        ):
            client.result.return_value = result
            with (
                self.subTest(result=result),
                self.assertRaises(module.SessionListError),
            ):
                module.list_page(client, {})
        comparison = load_script("compare_chat_sessions")
        limited = comparison.BudgetClient(client, 1)
        limited.result("first")
        with self.assertRaisesRegex(comparison.ComparisonError, "CALL_BUDGET_EXCEEDED"):
            limited.result("second")

    def test_session_compare_dense_second_is_reported_as_incomplete(self):
        module = self.sync.fetch_openlines
        sessions = [
            {"id": i, "chatId": 61, "dateCreate": "2026-01-01T00:00:00+00:00"}
            for i in range(1, 5)
        ]
        client = Mock()
        client.result.side_effect = self.session_compare_source(module, sessions)
        with (
            patch.object(module, "MAX_OFFSET", 2),
            self.assertRaisesRegex(module.SessionListError, "SESSION_WINDOW_TOO_DENSE"),
        ):
            module.collect_sessions(client, module.stamp("2026-01-01T00:00:00+00:00"))

    def compare_existing_snapshot(
        self,
        *,
        fail_list=False,
        fail_history=False,
        missing_old=False,
        new_chat=False,
        service_messages=False,
    ):
        """Изменять разрешено только новый каталог; рабочая выгрузка неизменна."""
        self.run_sync()
        module = load_script("compare_chat_sessions")
        module.ROOT = self.root
        baseline = module.load_baseline(self.root)
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        sessions = [
            {"id": 320, "chatId": 61, "dateCreate": "2026-11-01T00:00:00+03:00"},
            {"id": 321, "chatId": 61, "dateCreate": "2026-11-02T00:00:00+03:00"},
        ]
        if new_chat:
            sessions.append(
                {
                    "id": 330,
                    "chatId": 62,
                    "dateCreate": "2026-11-03T00:00:00+03:00",
                    "crmEntityType": "deal",
                    "crmEntityId": 1,
                    "source": "telegrambot",
                }
            )
        paged = self.session_compare_source(self.sync.fetch_openlines, sessions)
        api = Mock()

        def result(method, params):
            if method == self.sync.fetch_openlines.SESSION_LIST:
                if fail_list:
                    raise self.sync.BitrixError(
                        method, "TARIFF_RESTRICTION", "https://example.invalid/secret"
                    )
                return paged(method, params)
            if method == "imopenlines.session.history.get":
                if params["SESSION_ID"] == 330:
                    page = self.chat_page("5")
                    page.update(chatId=62, sessionId=330)
                    return page
                if fail_history and params["SESSION_ID"] == 320:
                    raise self.sync.BitrixError(
                        method, "ACCESS_DENIED", "authorization=private-value"
                    )
                page = (
                    self.chat_page("1")
                    if params["SESSION_ID"] == 321
                    else self.chat_page("3")
                )
                page["sessionId"] = params["SESSION_ID"]
                page["chatId"] = 61
                if service_messages:
                    for mid, sender, text in (
                        (6, "0", "Начат новый диалог №123"),
                        (7, "0", "Здравствуйте! Нужна мебель"),
                        (8, "17", "Начат новый диалог №123"),
                    ):
                        page["message"][str(mid)] = {
                            "id": str(mid),
                            "senderid": sender,
                            "date": ISO,
                            "text": text,
                        }
                if params["SESSION_ID"] == 320:
                    page["message"]["3"]["date"] = "2026-11-01T12:00:00+03:00"
                else:
                    page["message"]["4"] = {
                        "id": "4",
                        "senderid": "17",
                        "date": "2026-11-24T12:00:00+03:00",
                        "text": "Новое после снимка",
                    }
                    if missing_old:
                        page["message"].pop("1")
                return page
            return self.client.result(method, params)

        api.result.side_effect = result
        output = self.root / "data/session_comparisons/test"
        report = module.rebuild(api, baseline, output)
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.assertEqual(
            module.read_json(output / "report.json"), json.loads(json.dumps(report))
        )
        serialized = json.dumps(report)
        for secret in ("https://example.invalid/secret", "private-value"):
            self.assertNotIn(secret, serialized)
        return module, api, baseline, output, report

    def test_session_compare_rebuilds_old_and_new_messages_without_touching_snapshot(
        self,
    ):
        module, api, baseline, output, report = self.compare_existing_snapshot()
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["summary"]["changed_entities"], 6)
        self.assertEqual(report["summary"]["added_messages"], 12)
        self.assertEqual(report["summary"]["added_before_baseline"], 6)
        self.assertEqual(report["summary"]["added_after_baseline"], 6)
        calls = [
            c
            for c in api.result.call_args_list
            if c.args[0] == "imopenlines.session.history.get"
        ]
        self.assertEqual(len(calls), 2)
        for (entity, did), old in baseline["entities"].items():
            rebuilt = module.read_jsonl(output / entity / old["group"] / f"{did}.jsonl")
            self.assertTrue(all(tp in rebuilt for tp in old["tps"]))
            self.assertEqual(len(rebuilt), len(old["tps"]) + 2)
            self.assertTrue((output / entity / old["group"] / f"{did}.md").is_file())

    def test_session_compare_filters_new_service_messages_and_preserves_raw(self):
        module, _, baseline, output, report = self.compare_existing_snapshot(
            service_messages=True
        )
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["summary"]["added_messages"], 24)
        for (entity, did), old in baseline["entities"].items():
            rebuilt = module.read_jsonl(output / entity / old["group"] / f"{did}.jsonl")
            ids = {
                int(t["source"]["message_id"]) for t in rebuilt if module.message_key(t)
            }
            self.assertEqual(ids, {1, 3, 4, 7, 8})
        for sid in (320, 321):
            messages = module.read_json(output / "sessions" / f"{sid}.json")["messages"]
            self.assertIn(6, {int(m["id"]) for m in messages})

    def test_session_compare_denied_list_is_partial_not_no_new_dialogs(self):
        _, _, _, output, report = self.compare_existing_snapshot(fail_list=True)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["errors"], ["TARIFF_RESTRICTION"])
        self.assertEqual(list((output / "deal").rglob("*.md")), [])
        self.assertEqual(list((output / "lead").rglob("*.md")), [])
        self.assertIn(
            "Сравнение неполное", (output / "comparison.md").read_text(encoding="utf-8")
        )

    def test_session_compare_denied_history_continues_with_partial_result(self):
        _, _, _, _, report = self.compare_existing_snapshot(fail_history=True)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["summary"]["entities"], 6)
        self.assertTrue(all("ACCESS_DENIED" in e["errors"] for e in report["entities"]))

    def test_session_compare_preserves_messages_not_returned_by_api(self):
        module, _, baseline, output, report = self.compare_existing_snapshot(
            missing_old=True
        )
        self.assertEqual(report["status"], "partial")
        self.assertTrue(
            all(e["not_returned_message_ids"] == [(61, 1)] for e in report["entities"])
        )
        for (entity, did), old in baseline["entities"].items():
            rebuilt = module.read_jsonl(output / entity / old["group"] / f"{did}.jsonl")
            self.assertTrue(all(tp in rebuilt for tp in old["tps"]))

    def test_session_compare_finds_new_chat_from_session_crm_binding(self):
        _, _, _, _, report = self.compare_existing_snapshot(new_chat=True)
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["summary"]["new_chats"], 1)
        deal = next(
            e for e in report["entities"] if (e["entity"], e["id"]) == ("deal", 1)
        )
        self.assertEqual(deal["new_chat_ids"], [62])
        self.assertEqual(deal["chat_sessions"]["62"], 1)

    def test_session_compare_plan_does_not_call_api_or_write_files(self):
        self.run_sync()
        module = load_script("compare_chat_sessions")
        module.ROOT = self.root
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with (
            redirect_stdout(io.StringIO()),
            patch.object(
                self.sync, "B24Client", side_effect=AssertionError("API запрещён")
            ),
        ):
            self.assertEqual(module.main([]), 0)
        self.assertEqual(
            {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}, before
        )

    def test_chat_session_api_error_propagates_on_any_page(self):
        method = "imopenlines.session.history.get"
        for page_number in (1, 2):
            with self.subTest(page_number=page_number):
                client = Mock()
                failure = self.sync.BitrixError(method, "DENIED")
                pages = [self.chat_page("10", more=True, next_id=10, next_date=100)]
                client.result.side_effect = pages[: page_number - 1] + [failure]
                with self.assertRaises(self.sync.BitrixError) as raised:
                    self.sync.fetch_openlines.get_chat_history(client, 61)
                self.assertIs(raised.exception, failure)
                self.assertEqual(client.result.call_count, page_number)
                self.assertTrue(
                    all(c.args[0] == method for c in client.result.call_args_list)
                )

    def test_chat_session_page_failure_marks_entity_partial_and_retries(self):
        self.check_chat_session_failure_and_retry(first_page=False)

    def test_chat_session_first_page_failure_marks_entity_partial_and_retries(self):
        self.check_chat_session_failure_and_retry(first_page=True)

    def check_chat_session_failure_and_retry(self, *, first_page):
        """Сбой истории не сохраняет сущность, остальные продолжаются; затем повтор."""
        original = self.client.result
        session_requests = 0

        def result(method, params=None):
            nonlocal session_requests
            if (
                method == "imopenlines.crm.chat.get"
                and params["CRM_ENTITY_TYPE"] == "deal"
                and params["CRM_ENTITY"] == 1
            ):
                return []
            if method == "imopenlines.session.history.get":
                session_requests += 1
                if session_requests == 1 and not first_page:
                    page = self.chat_page("10", more=True, next_id=10, next_date=100)
                    page["chatId"] = 61
                    return page
                if session_requests == (1 if first_page else 2):
                    raise self.sync.BitrixError(method, "DENIED")
            return original(method, params)

        with patch.object(self.client, "result", side_effect=result):
            manifest = self.run_sync()
        self.assertFalse(manifest["is_complete"])
        self.assertEqual(manifest["errors_count"], 1)
        self.assertEqual(
            self.read_json("data/state.json")["errors"], {"deals": [2], "leads": []}
        )
        self.assertFalse(self.sync.store.has_deal(2))
        self.assertEqual(manifest["deals"]["groups"]["technical"]["ids"], [3])
        self.client.omit_closed = True
        self.client.trace.clear()
        self.assertTrue(self.run_sync()["is_complete"])
        self.assertTrue(self.sync.store.has_deal(2))
        self.assertTrue(
            any(p.get("filter", {}).get("@ID") == [2] for _, _, p in self.client.trace)
        )

    def test_chat_session_invalid_page_limit_fails_before_api(self):
        for limit in (0, -1, True, 1.5):
            with self.subTest(limit=limit):
                client = Mock()
                with self.assertRaises(ValueError):
                    self.sync.fetch_openlines.get_chat_history(client, 61, limit)
                client.result.assert_not_called()

    def test_empty_group_directories_are_archived(self):
        self.cfg.DEALS_LIMIT = self.cfg.LEADS_LIMIT = 1
        self.run_sync()
        md = self.sync.store.load_md(1)
        self.assertIn("Сообщение", md)
        with ZipFile(next((self.root / "export").glob("*.zip"))) as archive:
            for ent in ("Сделки", "Лиды"):
                self.assertIn(f"{ent}/Завершенные/", archive.namelist())
                self.assertIn(f"{ent}/Технические/", archive.namelist())

    def test_metadata_expected_values(self):
        expected = {
            "UF_COUNTRY": {
                "title": "Страна",
                "type": "enumeration",
                "list": {"1": "РБ"},
            },
            "UF_MANAGER": {"title": "Сотрудник", "type": "employee"},
            "UF_TAGS": {
                "title": "Метки",
                "type": "enumeration",
                "list": {"2": "Второй", "3": "Третий"},
            },
            "MOVED_BY_ID": {"title": "Кем передвинута", "type": "employee"},
            "SOURCE_ID": {
                "title": "Источник",
                "type": "crm_status",
                "statusType": "SOURCE",
            },
            "CATEGORY_ID": {"title": "Воронка", "type": "crm_category"},
            "OPENED": {"title": "Доступен для всех", "type": "char"},
            "UF_FLAG": {"title": "Флаг", "type": "boolean"},
            "UF_EMPTY": {"title": "UF_EMPTY", "type": ""},
        }
        for ent, loader in (
            ("deal", self.sync.fetch_deals.load_deal_fields_meta),
            ("lead", self.sync.fetch_leads.load_lead_fields_meta),
        ):
            with self.subTest(entity=ent):
                self.assertEqual(loader(self.client), expected)
                self.assertEqual(
                    self.read_json(f"data/{ent}_fields_meta.json"), expected
                )

    def test_metadata_cache_survives_failed_update(self):
        for ent, loader in (
            ("deal", self.sync.fetch_deals.load_deal_fields_meta),
            ("lead", self.sync.fetch_leads.load_lead_fields_meta),
        ):
            with self.subTest(entity=ent):
                loader(self.client)
                path = self.root / f"data/{ent}_fields_meta.json"
                before = path.read_bytes()
                # Ошибка после начала JSON-записи не должна обнулить старый кэш.
                invalid = {"UF_BAD": {"items": [{"ID": "1", "VALUE": object()}]}}
                with (
                    patch.object(self.client, "result", return_value=invalid),
                    self.assertRaises(TypeError),
                ):
                    loader(self.client)
                self.assertEqual(path.read_bytes(), before)
                self.assertFalse(path.with_suffix(".json.tmp").exists())
                with (
                    patch("os.replace", side_effect=OSError("Замена недоступна")),
                    self.assertRaisesRegex(OSError, "Замена недоступна"),
                ):
                    loader(self.client)
                self.assertEqual(path.read_bytes(), before)
                self.assertFalse(path.with_suffix(".json.tmp").exists())

    def test_full_does_not_sweep_old_closed_from_registry(self):
        self.run_sync()
        self.cfg.EXPORT_TYPE = "full"
        self.client.rows = {ent: rows[:1] for ent, rows in self.client.rows.items()}
        manifest = self.run_sync()
        self.assertEqual(manifest["update_mode"], "FULL")
        for ent in ("deals", "leads"):
            self.assertEqual(manifest[ent]["total"], 1)
            self.assertEqual(manifest[ent]["groups"]["completed"]["ids"], [])
        self.assertTrue(self.sync.store.has_deal(2))
        self.assertTrue(self.sync.store.has_deal(2, entity="lead"))

    def test_empty_export_does_not_create_zip(self):
        self.client.rows = {"deal": [], "lead": []}
        manifest = self.run_sync()
        self.assertEqual(manifest["deals"]["total"], 0)
        self.assertEqual(manifest["leads"]["total"], 0)
        self.assertFalse(list((self.root / "export").glob("*.zip")))
        self.assertIsNone(self.read_json("data/progress.json")["zip"])
        for ent in ("Сделки", "Лиды"):
            for group in ("Активные", "Завершенные", "Технические"):
                self.assertTrue((self.root / "export/snapshot" / ent / group).is_dir())

    def test_load_users_keeps_client_retries(self):
        api = importlib.import_module("api_client")
        client = api.B24Client()
        self.addCleanup(client.session.close)
        response = Mock(status_code=200)
        response.json.return_value = {
            "result": [{"ID": "17", "NAME": "Иван", "LAST_NAME": "Тест"}]
        }
        with patch.object(
            client.session,
            "post",
            side_effect=[requests.ConnectionError("Синтетический сбой"), response],
        ) as post:
            users = self.sync.load_users(client)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(users, {17: {"name": "Тест И.", "position": ""}})
        self.assertEqual(self.read_json("data/users_cache.json"), {"17": users[17]})

    def test_load_users_stops_after_client_retry_budget_and_preserves_cache(self):
        api = importlib.import_module("api_client")
        client = api.B24Client()
        self.addCleanup(client.session.close)
        cached = {"17": {"name": "Сохранённое имя", "position": ""}}
        self.write_json("data/users_cache.json", cached)
        with (
            patch.object(
                client.session,
                "post",
                side_effect=requests.ConnectionError("Синтетический сбой"),
            ) as post,
            self.assertRaisesRegex(api.BitrixError, "RETRIES_EXCEEDED"),
        ):
            self.sync.load_users(client)
        self.assertEqual(post.call_count, self.cfg.MAX_RETRIES)
        self.assertEqual(self.read_json("data/users_cache.json"), cached)

    def test_transcript_missing_recording_disabled_and_failed(self):
        self.assertEqual(
            self.sync.resolve_transcript(self.client, 1, {}),
            {"text": None, "status": "no_recording"},
        )
        call = {"activity_id": "91", "file_ids": [501]}
        self.cfg.TRANSCRIBE_ENABLED = False
        self.assertEqual(
            self.sync.resolve_transcript(self.client, 1, call)["status"],
            "pending",
        )
        self.cfg.TRANSCRIBE_ENABLED = True
        with patch.object(self.sync.transcribe, "transcribe_call", return_value=None):
            self.assertEqual(
                self.sync.resolve_transcript(self.client, 1, call)["status"],
                "no_transcript",
            )

    def test_refresh_names_offline_and_recovery(self):
        self.run_sync()
        before = {
            p: (self.root / p).read_bytes()
            for p in ("data/state.json", "data/registry.json")
        }
        refresh = load_script("refresh_names")
        self.client.trace.clear()
        with patch.object(sys, "argv", ["scripts/refresh_names.py", "--offline"]):
            refresh.main()
        self.assertFalse(self.client.trace)
        for path, content in before.items():
            self.assertEqual((self.root / path).read_bytes(), content)
        self.assertEqual(len(list((self.root / "export/snapshot").rglob("*.md"))), 6)
        self.assertIn("Участников И.", self.sync.store.load_md(1, entity="lead"))
        reg = self.read_json("data/registry.json")
        del reg["lead:2"]
        self.write_json("data/registry.json", reg)
        recovery = load_script("recover_registry")
        with patch("builtins.print"):
            recovery.main()
        recovered = self.read_json("data/registry.json")
        self.assertEqual(set(recovered), set(json.loads(before["data/registry.json"])))
        self.assertEqual(recovered["lead:2"]["exported_at"], "RECOVERED_FROM_STORE")

    def test_transcript_settings_cache_and_assemblyai(self):
        call = {"activity_id": "91", "file_ids": [501]}
        self.cfg.TRANSCRIBE_ENABLED = False
        self.assertEqual(
            self.sync.resolve_transcript(self.client, 1, call)["status"],
            "pending",
        )
        self.cfg.TRANSCRIBE_ENABLED = True
        self.cfg.ASSEMBLYAI_DIRECT_URL = False
        audio = self.root / "audio/synthetic.mp3"
        audio.write_bytes(b"synthetic")
        call["local_audio"] = str(audio)
        with patch.object(
            self.sync.transcribe, "_transcribe_assemblyai", return_value="Текст"
        ) as mocked:
            self.assertEqual(
                self.sync.resolve_transcript(self.client, 1, call),
                {"text": "Текст", "status": "assemblyai"},
            )
            self.sync.resolve_transcript(self.client, 1, call)
            mocked.assert_called_once()
        self.assertFalse(self.client.trace)

    def test_direct_transcript_falls_back_to_file_upload(self):
        call = {"activity_id": "92", "file_ids": [501]}
        audio = self.root / "audio/synthetic.mp3"
        audio.write_bytes(b"synthetic")
        with (
            patch.object(
                self.sync.transcribe,
                "_transcribe_assemblyai_direct",
                side_effect=RuntimeError("Недоступно"),
            ),
            patch.object(
                self.sync.transcribe, "download_call_recording", return_value=str(audio)
            ) as download,
            patch.object(
                self.sync.transcribe,
                "_transcribe_assemblyai",
                return_value="Запасной путь",
            ) as upload,
        ):
            path = self.sync.transcribe.transcribe_call(self.client, 1, call)
            self.assertEqual(Path(path).read_text(encoding="utf-8"), "Запасной путь")
            download.assert_called_once()
            upload.assert_called_once_with(str(audio))

    def test_download_url_is_used_without_auth_changes(self):
        client = Mock()
        client.result.return_value = {
            "NAME": "record.mp3",
            "DOWNLOAD_URL": "https://example.invalid/audio",
        }
        with patch.object(
            self.sync.transcribe, "download_recording", return_value="audio"
        ) as download:
            self.assertEqual(
                self.sync.transcribe.download_call_recording(
                    client, 1, {"activity_id": "91", "file_ids": [501]}
                ),
                "audio",
            )
            self.assertEqual(
                download.call_args.args[0], "https://example.invalid/audio"
            )
        with (
            patch.object(
                self.sync.transcribe,
                "get_disk_file",
                return_value=client.result.return_value,
            ),
            patch.object(
                self.sync.transcribe, "_transcribe_assemblyai_url", return_value="Текст"
            ) as direct,
        ):
            self.assertEqual(
                self.sync.transcribe._transcribe_assemblyai_direct(
                    client, {"file_ids": [501]}
                ),
                "Текст",
            )
            direct.assert_called_once_with("https://example.invalid/audio")

    def test_download_closes_response_and_reuses_complete_audio(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.iter_content.return_value = iter([b"ID3", b"synthetic"])
        destination = str(self.root / "audio" / "record.mp3")
        with patch.object(
            self.sync.transcribe.requests, "get", return_value=response
        ) as get:
            self.assertEqual(
                self.sync.transcribe.download_recording(
                    "https://example.invalid/audio", destination
                ),
                destination,
            )
            self.sync.transcribe.download_recording(
                "https://example.invalid/audio", destination
            )
        self.assertEqual(Path(destination).read_bytes(), b"ID3synthetic")
        self.assertFalse(Path(destination + ".part").exists())
        get.assert_called_once_with(
            "https://example.invalid/audio", timeout=1, stream=True
        )
        response.__exit__.assert_called_once()

    def test_failed_download_removes_partial_audio_and_closes_response(self):
        def chunks():
            yield b"ID3"
            raise requests.ReadTimeout("Синтетический сбой")

        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.iter_content.return_value = chunks()
        destination = str(self.root / "audio" / "record.mp3")
        with (
            patch.object(self.sync.transcribe.requests, "get", return_value=response),
            self.assertRaises(requests.ReadTimeout),
        ):
            self.sync.transcribe.download_recording(
                "https://example.invalid/audio", destination
            )
        self.assertFalse(Path(destination).exists())
        self.assertFalse(Path(destination + ".part").exists())
        response.__exit__.assert_called_once()

    def test_failed_touchpoint_write_preserves_previous_jsonl(self):
        store = self.sync.store
        store.save_artifacts({"ID": "1"}, "Карточка", [{"text": "Ранее"}], {})
        path = Path(store._path("tps", 1))
        before = path.read_bytes()
        for failure in ("serialize", "replace"):
            with self.subTest(failure=failure):
                context = (
                    patch.object(store.os, "replace", side_effect=OSError("Недоступно"))
                    if failure == "replace"
                    else ExitStack()
                )
                with context, self.assertRaises((TypeError, OSError)):
                    store.save_artifacts(
                        {"ID": "1"},
                        "Карточка",
                        [{"text": "Новый"}]
                        if failure == "replace"
                        else [{"bad": object()}],
                        {},
                    )
                self.assertEqual(path.read_bytes(), before)
                self.assertFalse(Path(str(path) + ".tmp").exists())

    def test_api_pagination_and_retries(self):
        api = importlib.import_module("api_client")
        client = api.B24Client()
        self.addCleanup(client.session.close)
        for nested in (None, "items", "tasks"):
            with self.subTest(result=nested):
                page = [{"ID": "1"}]
                with patch.object(
                    client,
                    "call",
                    side_effect=[
                        {"result": {nested: page} if nested else page, "next": 50},
                        {
                            "result": {nested: [{"ID": "2"}]}
                            if nested
                            else [{"ID": "2"}]
                        },
                    ],
                ) as call:
                    self.assertEqual(
                        client.call_list("list"), [{"ID": "1"}, {"ID": "2"}]
                    )
                    self.assertEqual(call.call_count, 2)
        limited = Mock(status_code=429)
        query_limit = Mock(status_code=200)
        query_limit.json.return_value = {"error": "QUERY_LIMIT_EXCEEDED"}
        ok = Mock(status_code=200)
        ok.json.return_value = {"result": [1]}
        for failure in (limited, query_limit, requests.ConnectionError("synthetic")):
            with (
                self.subTest(failure=type(failure).__name__),
                patch.object(client.session, "post", side_effect=[failure, ok]) as post,
            ):
                self.assertEqual(client.result("list"), [1])
                self.assertEqual(post.call_count, 2)
                self.assertEqual(post.call_args.kwargs["timeout"], 1)
        with (
            patch.object(client.session, "post", return_value=limited),
            self.assertRaisesRegex(api.BitrixError, "RETRIES_EXCEEDED"),
        ):
            client.call("list")

    def test_profile_timing_failure_and_run_isolation(self):
        performance = importlib.import_module("performance")
        failure = RuntimeError("synthetic")

        @performance.profile_run
        def failed():
            with performance.measure("outer"), performance.measure("inner"):
                performance.count("attempts")
                raise failure

        with (
            patch.object(performance.RunMetrics, "report", autospec=True) as report,
            patch.object(performance, "perf_counter", side_effect=[0, 1, 2, 5, 8, 10]),
            self.assertRaises(RuntimeError) as raised,
        ):
            failed()
        self.assertIs(raised.exception, failure)
        metrics, elapsed, completed = report.call_args.args
        self.assertEqual((elapsed, completed), (10, False))
        self.assertEqual(
            metrics.timings["inner"], {"calls": 1, "errors": 1, "seconds": 3}
        )
        self.assertEqual(
            metrics.timings["outer"], {"calls": 1, "errors": 1, "seconds": 7}
        )
        self.assertEqual(metrics.counters, {"attempts": 1})
        performance.count("outside")
        with performance.measure("outside"):
            pass
        self.assertEqual(metrics.counters, {"attempts": 1})
        self.assertNotIn("outside", metrics.timings)
        with patch.object(performance.RunMetrics, "report", autospec=True) as report:
            self.assertEqual(performance.profile_run(lambda: 42)(), 42)
        fresh, _, completed = report.call_args.args
        self.assertTrue(completed)
        self.assertEqual(fresh.timings, {})
        self.assertEqual(fresh.counters, {})

    def test_api_profile_distinguishes_calls_attempts_and_delays(self):
        api = importlib.import_module("api_client")
        performance = importlib.import_module("performance")
        client = api.B24Client()
        self.addCleanup(client.session.close)
        limited = Mock(status_code=429)
        ok = Mock(status_code=200)
        ok.json.return_value = {"result": [1]}
        with (
            patch.object(performance.RunMetrics, "report", autospec=True) as report,
            patch.object(
                client.session,
                "post",
                side_effect=[
                    limited,
                    requests.ConnectionError("synthetic"),
                    ok,
                ],
            ),
        ):
            self.assertEqual(
                performance.profile_run(lambda: client.result("list"))(), [1]
            )
        metrics = report.call_args.args[0]
        self.assertEqual(metrics.timings["bitrix.call.list"]["calls"], 1)
        self.assertEqual(metrics.timings["bitrix.call.list"]["errors"], 0)
        self.assertEqual(metrics.timings["bitrix.http.list"]["calls"], 3)
        self.assertEqual(metrics.timings["bitrix.http.list"]["errors"], 1)
        self.assertEqual(metrics.timings["bitrix.backoff.list"]["calls"], 2)
        self.assertEqual(metrics.timings["bitrix.pause.list"]["calls"], 1)
        self.assertEqual(metrics.counters["bitrix.retry.list"], 2)
        self.assertEqual(metrics.counters["bitrix.http_429.list"], 1)
        self.assertEqual(metrics.counters["bitrix.network_error.list"], 1)
        with (
            patch.object(performance.RunMetrics, "report", autospec=True) as report,
            patch.object(client.session, "post", return_value=limited),
            self.assertRaises(api.BitrixError),
        ):
            performance.profile_run(lambda: client.call("list"))()
        metrics = report.call_args.args[0]
        self.assertEqual(metrics.timings["bitrix.call.list"]["errors"], 1)
        self.assertEqual(metrics.counters["bitrix.retry.list"], 2)
        self.assertEqual(metrics.counters["bitrix.http_429.list"], 3)

    def test_profile_stages_and_audio_cache_without_sensitive_data(self):
        performance = importlib.import_module("performance")
        output = io.StringIO()
        sink = logger.add(output, format="{message}")
        self.addCleanup(logger.remove, sink)
        self.run_sync()
        profile = output.getvalue().split("Профиль выгрузки:", 1)[1]
        for name in (
            "stage.reference_books",
            "stage.selection",
            "stage.deals",
            "stage.leads",
            "source.calls",
            "source.chats",
            "stage.zip",
            "stage.entity_artifacts",
        ):
            self.assertIn(name, profile)
        self.assertNotIn("https://", profile)
        self.assertNotIn("Пример", profile)
        self.assertNotIn("Здравствуйте", profile)

        call = {"activity_id": "91", "file_ids": [501]}
        path = Path(self.sync.transcribe.transcript_path(1, call))
        path.write_text("Секретный текст", encoding="utf-8")
        with (
            patch.object(performance.RunMetrics, "report", autospec=True) as report,
            patch.object(requests, "post") as post,
            patch.object(requests, "get") as get,
        ):
            result = performance.profile_run(
                lambda: self.sync.transcribe.transcribe_call(self.client, 1, call)
            )()
        self.assertEqual(result, str(path))
        post.assert_not_called()
        get.assert_not_called()
        self.assertEqual(
            report.call_args.args[0].counters, {"audio.transcript_cache_hit": 1}
        )

    def test_audio_profile_counts_polling_and_preserves_errors(self):
        performance = importlib.import_module("performance")
        transcribe = self.sync.transcribe
        submitted = Mock()
        submitted.json.return_value = {"id": "synthetic-job"}
        pending = Mock()
        pending.json.return_value = {"status": "processing"}
        completed = Mock()
        completed.json.return_value = {
            "status": "completed",
            "text": "Синтетический текст",
        }
        failed = Mock()
        failed.json.return_value = {"status": "error", "error": "synthetic-error"}
        for final, raises in ((completed, False), (failed, True)):
            with (
                self.subTest(error=raises),
                patch.object(performance.RunMetrics, "report", autospec=True) as report,
                patch.object(requests, "post", return_value=submitted),
                patch.object(requests, "get", side_effect=[pending, final]),
            ):
                run = performance.profile_run(
                    lambda: transcribe._transcribe_assemblyai_url(
                        "https://example.invalid/audio"
                    )
                )
                if raises:
                    with self.assertRaisesRegex(RuntimeError, "synthetic-error"):
                        run()
                else:
                    self.assertEqual(run(), "Синтетический текст")
            metrics = report.call_args.args[0]
            self.assertEqual(metrics.counters["audio.jobs_submitted"], 1)
            self.assertEqual(metrics.counters["audio.poll_requests"], 2)
            self.assertEqual(
                metrics.counters.get("audio.jobs_completed", 0), int(not raises)
            )
            self.assertEqual(metrics.timings["audio.polling"]["errors"], int(raises))
            self.assertEqual(
                metrics.timings["audio.recognition"]["errors"], int(raises)
            )

    def test_logging_levels_append_and_reconfiguration(self):
        setup = importlib.import_module("logging_setup")
        setup.configure_logging()
        setup.log.opt().debug("Отладка: ID {}", 42)
        setup.log.info("Запуск снимка")
        setup.log.warning("Повтор запроса")
        setup.log.error("Ошибка сущности")
        setup.configure_logging()
        setup.log.info("Повторная настройка")
        logging.getLogger("synthetic_library").info("Шум библиотеки")
        logging.getLogger("synthetic_library").warning("Предупреждение библиотеки")
        logging.getLogger("synthetic_library").error("Ошибка библиотеки")
        setup.log.remove()

        debug = (self.root / "debug.log").read_text(encoding="utf-8")
        error = (self.root / "error.log").read_text(encoding="utf-8")
        for message in (
            "Отладка: ID 42",
            "Запуск снимка",
            "Повтор запроса",
            "Ошибка сущности",
            "Повторная настройка",
            "Предупреждение библиотеки",
            "Ошибка библиотеки",
        ):
            self.assertEqual(debug.count(message), 1)
        self.assertNotIn("Шум библиотеки", debug)
        self.assertIn("pid=", debug)
        self.assertIn("test_export:test_logging_levels", debug)
        self.assertEqual(error.count("Ошибка сущности"), 1)
        self.assertEqual(error.count("Ошибка библиотеки"), 1)
        self.assertNotIn("Предупреждение", error)
        self.assertNotIn("Отладка", error)
        self.assertNotIn("Запуск", error)
        self.assertEqual(
            sorted(p.name for p in self.root.glob("*.log")), ["debug.log", "error.log"]
        )

    def test_logging_redacts_messages_and_chained_tracebacks(self):
        setup = importlib.import_module("logging_setup")
        key = "assembly-key-for-test"
        bot_token = "123456:telegram-test-secret"
        self.cfg.ASSEMBLYAI_API_KEY = key
        with patch.dict(os.environ, {"TG_BOT_TOKEN": bot_token}):
            setup.configure_logging()
        url = (
            "https://example.invalid/rest/1/webhook-secret/download/?token=disk-secret"
        )
        setup.log.opt().warning("Ссылка {}; ключ {}; Telegram {}", url, key, bot_token)
        setup.log.warning("Authorization: Bearer unknown-bearer-secret")
        setup.log.warning("Authorization: Basic unknown-basic-secret")
        broker_secrets = (
            self.cfg.OAUTH_BROKER_API_KEY,
            self.cfg.CLOUDFLARE_ACCESS_CLIENT_ID,
            self.cfg.CLOUDFLARE_ACCESS_CLIENT_SECRET,
        )
        setup.log.opt().error("Реквизиты Broker: {}", " ".join(broker_secrets))

        def fail():
            private_value = "LOCAL-VALUE-MUST-NOT-BE-LOGGED"
            try:
                raise ValueError(f"token=disk-secret {key} {bot_token}")
            except ValueError as cause:
                self.assertTrue(private_value)
                raise RuntimeError(f"Скачивание {url}") from cause

        try:
            fail()
        except RuntimeError:
            setup.log.opt(exception=True).error("Сущность {} звонок {}: сбой", 7, 11)
        try:
            raise RuntimeError("/rest/1/another-secret/download/?token=path-secret")
        except RuntimeError:
            logging.getLogger("synthetic_library").exception("Сбой библиотеки")
        setup.log.remove()

        for filename in ("debug.log", "error.log"):
            content = (self.root / filename).read_text(encoding="utf-8")
            for secret in (
                url,
                key,
                bot_token,
                "disk-secret",
                "webhook-secret",
                "another-secret",
                "path-secret",
                "LOCAL-VALUE-MUST-NOT-BE-LOGGED",
                *broker_secrets,
            ):
                self.assertNotIn(secret, content)
            self.assertIn("[REDACTED]", content)
            self.assertIn("RuntimeError", content)
            self.assertIn("ValueError", content)
            self.assertIn("Traceback", content)
            self.assertIn("Сущность 7 звонок 11", content)
            self.assertNotIn("unknown-bearer-secret", content)
            self.assertNotIn("unknown-basic-secret", content)

    def test_cli_logs_failure_and_preserves_exit_codes(self):
        setup = importlib.import_module("logging_setup")

        def fail():
            raise RuntimeError("Синтетический сбой CLI")

        with self.assertRaises(SystemExit) as failure:
            setup.run_cli(fail)
        self.assertEqual(failure.exception.code, 1)
        with self.assertRaises(SystemExit) as success:
            setup.run_cli(lambda: 0)
        self.assertEqual(success.exception.code, 0)
        with self.assertRaises(SystemExit) as config_error:
            setup.run_cli(lambda: sys.exit("Нет настройки доступа"))
        self.assertEqual(config_error.exception.code, 1)
        setup.log.remove()
        content = (self.root / "error.log").read_text(encoding="utf-8")
        self.assertEqual(content.count("Аварийное завершение"), 1)
        self.assertIn("Синтетический сбой CLI", content)
        self.assertIn("Нет настройки доступа", content)

    def test_transcription_failure_is_logged_with_call_id(self):
        setup = importlib.import_module("logging_setup")
        setup.configure_logging()
        transcribe = importlib.import_module("transcribe")
        call = {"activity_id": 123, "local_audio": "synthetic.mp3"}
        with patch.object(
            transcribe, "transcribe_file", side_effect=RuntimeError("AA failed")
        ):
            self.assertIsNone(transcribe.transcribe_call(self.client, 7, call))
        setup.log.remove()
        error = (self.root / "error.log").read_text(encoding="utf-8")
        self.assertIn("Сущность 7 звонок 123", error)
        self.assertIn("AA failed", error)


if __name__ == "__main__":
    unittest.main()
