"""Изолированные проверки запуска выгрузки из бота без Telegram и подпроцессов."""

import importlib.util
import os
import sys
import tempfile
import types
import unittest
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo


class BotTests(unittest.TestCase):
    """Проверить PID-файл, ручной запуск и ежедневное расписание."""

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(
            patch.dict(os.environ, {"TG_CHAT_ID": "7"}, clear=True)
        )
        cfg = types.ModuleType("config")
        cfg.DATA_DIR = cfg.EXPORT_DIR = str(self.root)
        cfg.EXPORT_SCHEDULE_HOUR = 21
        cfg.EXPORT_SCHEDULE_MINUTE = 0
        cfg.EXPORT_SCHEDULE_TZ = "Europe/Minsk"
        cfg.ADMIN_ID = 99
        logging = types.ModuleType("logging_setup")
        logging.log = Mock()
        logging.run_cli = Mock()
        aiogram = types.ModuleType("aiogram")
        aiogram.Bot = Mock()
        aiogram.F = Mock()
        dispatcher = Mock()
        dispatcher.message.side_effect = lambda *args: lambda function: function
        dispatcher.callback_query.side_effect = lambda *args: lambda function: function
        aiogram.Dispatcher = Mock(return_value=dispatcher)
        exceptions = types.ModuleType("aiogram.exceptions")
        exceptions.TelegramAPIError = type("TelegramAPIError", (Exception,), {})
        filters = types.ModuleType("aiogram.filters")
        filters.CommandStart = Mock()
        telegram_types = types.ModuleType("aiogram.types")
        for name in (
            "CallbackQuery",
            "FSInputFile",
            "InlineKeyboardButton",
            "InlineKeyboardMarkup",
            "Message",
        ):
            setattr(telegram_types, name, Mock())
        self.stack.enter_context(
            patch.dict(
                sys.modules,
                {
                    "config": cfg,
                    "logging_setup": logging,
                    "aiogram": aiogram,
                    "aiogram.exceptions": exceptions,
                    "aiogram.filters": filters,
                    "aiogram.types": telegram_types,
                },
            )
        )
        self.stack.enter_context(
            patch("socket.socket.connect", side_effect=AssertionError("Сеть запрещена"))
        )
        self.stack.enter_context(
            patch("socket.getaddrinfo", side_effect=AssertionError("DNS запрещён"))
        )
        self.process = Mock(pid=123, returncode=0)
        self.process.poll.return_value = 0
        self.popen = self.stack.enter_context(
            patch("subprocess.Popen", return_value=self.process)
        )
        spec = importlib.util.spec_from_file_location(
            "isolated_bot", Path(__file__).resolve().parents[1] / "bot.py"
        )
        self.bot = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.bot)

    def finish(self, coroutine):
        """Выполнить корутину с немедленными моками без сетевого event loop."""
        try:
            with self.assertRaises(StopIteration):
                coroutine.send(None)
        finally:
            coroutine.close()

    async def inline_thread(self, function, *args):
        """Проверить общую блокировку перед запуском подменённого потока."""
        self.assertTrue(self.bot.START_LOCK.locked())
        return function(*args)

    def test_schedule_skips_busy_export_and_can_run_next_day(self):
        telegram = Mock(send_message=AsyncMock())
        with (
            patch.object(self.bot, "running_pid", side_effect=[123, None]),
            patch.object(self.bot, "start_sync", return_value=self.process) as start,
            patch.object(self.bot.asyncio, "to_thread", side_effect=self.inline_thread),
            patch.object(self.bot, "monitor", AsyncMock(return_value=None)) as monitor,
        ):
            self.finish(self.bot.scheduled_run(telegram))
            start.assert_not_called()
            telegram.send_message.assert_not_awaited()
            monitor.assert_not_awaited()
            self.finish(self.bot.scheduled_run(telegram))
        start.assert_called_once_with()
        monitor.assert_awaited_once_with([], self.process)
        telegram.send_message.assert_not_awaited()

    def test_schedule_skips_workspace_lock(self):
        lock = self.root / "workspace.lock"
        lock.write_text("busy", encoding="utf-8")
        with (
            patch.object(self.bot, "running_pid", return_value=None),
            patch.object(self.bot.asyncio, "to_thread", side_effect=self.inline_thread),
        ):
            self.finish(self.bot.scheduled_run(Mock()))
        self.popen.assert_not_called()
        self.assertEqual(lock.read_text(encoding="utf-8"), "busy")

    def test_schedule_does_not_wait_for_manual_start(self):
        self.finish(self.bot.START_LOCK.acquire())
        try:
            with patch.object(self.bot, "running_pid") as running:
                self.finish(self.bot.scheduled_run(Mock()))
            running.assert_not_called()
            self.popen.assert_not_called()
            self.assertTrue(self.bot.START_LOCK.locked())
        finally:
            self.bot.START_LOCK.release()

    def test_schedule_is_silent_and_does_not_send_archive(self):
        telegram = Mock(send_message=AsyncMock(), send_document=AsyncMock())
        self.process.poll.side_effect = [None, 0]
        Path(self.bot.LOCK).write_text("123", encoding="utf-8")
        with (
            patch.object(self.bot, "ALLOWED", {7, 8}),
            patch.object(self.bot, "running_pid", return_value=None),
            patch.object(self.bot.asyncio, "to_thread", side_effect=self.inline_thread),
            patch.object(self.bot.asyncio, "sleep", new_callable=AsyncMock),
            patch.object(self.bot, "read_progress", return_value={"stage": "done"}),
            patch.object(self.bot, "send_result", new_callable=AsyncMock) as result,
            patch.object(self.bot, "latest_zip") as latest_zip,
        ):
            self.finish(self.bot.scheduled_run(telegram))
        self.popen.assert_called_once()
        telegram.send_message.assert_not_awaited()
        telegram.send_document.assert_not_awaited()
        result.assert_not_awaited()
        latest_zip.assert_not_called()
        self.assertFalse(Path(self.bot.LOCK).exists())

    def test_schedule_reports_failures_only_to_admin(self):
        for returncode, progress, expected in (
            (1, None, "процесс завершился с кодом 1"),
            (0, {"errors": 3}, "ошибки обработки объектов"),
            (0, {"sqlite_status": "error"}, "не удалось сохранить SQLite"),
            (
                0,
                {"google_drive_status": "error"},
                "не удалось загрузить базу на Google Drive",
            ),
            (
                0,
                {"google_drive_snapshot_status": "error"},
                "не удалось загрузить ZIP на Google Drive",
            ),
        ):
            with self.subTest(progress=progress, returncode=returncode):
                telegram = Mock(send_message=AsyncMock(), send_document=AsyncMock())
                self.process.returncode = returncode
                with (
                    patch.object(self.bot, "running_pid", return_value=None),
                    patch.object(
                        self.bot.asyncio, "to_thread", side_effect=self.inline_thread
                    ),
                    patch.object(self.bot, "read_progress", return_value=progress),
                    patch.object(
                        self.bot, "send_result", new_callable=AsyncMock
                    ) as result,
                ):
                    self.finish(self.bot.scheduled_run(telegram))
                telegram.send_message.assert_awaited_once_with(
                    99, f"⚠️ Выгрузка по расписанию: {expected}."
                )
                telegram.send_document.assert_not_awaited()
                result.assert_not_awaited()

    def test_schedule_combines_errors_without_details(self):
        progress = {
            "errors": 2,
            "sqlite_status": "error",
            "sqlite_error": "secret exception details",
            "google_drive_snapshot_status": "error",
            "zip": "private.zip",
        }
        self.assertEqual(
            self.bot.scheduled_error(progress, 0),
            "ошибки обработки объектов; не удалось сохранить SQLite; "
            "не удалось загрузить ZIP на Google Drive",
        )

    def test_schedule_logs_exceptions_and_sends_only_brief_reason(self):
        for target, expected in (
            ("start_sync", "не удалось запустить выгрузку"),
            ("read_progress", "ошибка контроля выгрузки"),
        ):
            with self.subTest(target=target):
                telegram = Mock(send_message=AsyncMock())
                self.bot.log.reset_mock()
                with (
                    patch.object(self.bot, "running_pid", return_value=None),
                    patch.object(
                        self.bot.asyncio, "to_thread", side_effect=self.inline_thread
                    ),
                    patch.object(
                        self.bot, target, side_effect=OSError("secret\n" * 1000)
                    ),
                ):
                    self.finish(self.bot.scheduled_run(telegram))
                self.bot.log.exception.assert_called_once()
                telegram.send_message.assert_awaited_once_with(
                    99, f"⚠️ Выгрузка по расписанию: {expected}."
                )
                self.assertFalse(self.bot.START_LOCK.locked())

    def test_admin_delivery_failure_is_logged_without_broadcast(self):
        telegram = Mock(
            send_message=AsyncMock(side_effect=self.bot.TelegramAPIError("Недоступно"))
        )
        self.finish(self.bot.notify_admin(telegram, "не удалось запустить выгрузку"))
        telegram.send_message.assert_awaited_once()
        self.assertEqual(telegram.send_message.await_args.args[0], 99)
        self.bot.log.exception.assert_called_once()

    def test_bot_requires_admin_id(self):
        with (
            patch.object(self.bot, "TOKEN", "test-token"),
            patch.object(self.bot.config, "ADMIN_ID", 0),
            self.assertRaisesRegex(SystemExit, "Не задан ADMIN_ID"),
        ):
            self.bot.main()
        self.bot.Bot.assert_not_called()

    def test_manual_result_still_sends_archive(self):
        message = Mock(
            edit_text=AsyncMock(), answer=AsyncMock(), answer_document=AsyncMock()
        )
        with (
            patch.object(self.bot, "latest_zip", return_value="snapshot.zip"),
            patch.object(self.bot.os.path, "getsize", return_value=1024),
        ):
            self.finish(self.bot.send_result(message, {"zip": "snapshot.zip"}, 0))
        message.edit_text.assert_awaited_once()
        message.answer_document.assert_awaited_once()
        message.answer.assert_not_awaited()

    def test_manual_start_is_blocked_after_scheduled_start(self):
        query = types.SimpleNamespace(
            answer=AsyncMock(),
            message=types.SimpleNamespace(
                chat=types.SimpleNamespace(id=7), edit_text=AsyncMock()
            ),
        )
        with (
            patch.object(self.bot, "running_pid", side_effect=[None, 123]),
            patch.object(self.bot.asyncio, "to_thread", side_effect=self.inline_thread),
            patch.object(self.bot, "monitor", AsyncMock(return_value=None)),
        ):
            self.finish(self.bot.scheduled_run(Mock(send_message=AsyncMock())))
            self.finish(self.bot.on_run(query))
        self.popen.assert_called_once()
        self.assertIn("уже идёт", query.message.edit_text.call_args.args[0])

    def test_daily_schedule_and_shutdown_on_polling_failure(self):
        scheduler = self.bot.AsyncIOScheduler(timezone="Europe/Minsk")
        telegram = Mock()
        with (
            patch.object(self.bot, "AsyncIOScheduler", return_value=scheduler),
            patch.object(scheduler, "start") as start,
            patch.object(scheduler, "shutdown") as shutdown,
            patch.object(
                self.bot.dp,
                "start_polling",
                AsyncMock(side_effect=RuntimeError("poll")),
            ),
            self.assertRaisesRegex(RuntimeError, "poll"),
        ):
            self.finish(self.bot.run_bot(telegram))
        start.assert_called_once_with()
        shutdown.assert_called_once_with(wait=False)
        job = scheduler.get_job("daily_export")
        self.assertIs(job.func, self.bot.scheduled_run)
        self.assertEqual(job.args, (telegram,))
        self.assertEqual(job.max_instances, 1)
        self.assertTrue(job.coalesce)
        self.assertEqual(job.misfire_grace_time, 60)
        tz = ZoneInfo("Europe/Minsk")
        for day, hour, minute, expected_day in ((1, 20, 59, 1), (1, 21, 1, 2)):
            now = datetime(2026, 12, day, hour, minute, tzinfo=tz)
            self.assertEqual(
                job.trigger.get_next_fire_time(None, now),
                datetime(2026, 12, expected_day, 21, tzinfo=tz),
            )

    def test_monitor_cleans_lock_even_without_available_chats(self):
        Path(self.bot.LOCK).write_text("123", encoding="utf-8")
        self.process.poll.return_value = 0
        self.process.returncode = 0
        self.finish(self.bot.monitor([], self.process))
        self.assertFalse(Path(self.bot.LOCK).exists())

    def test_google_drive_result_is_visible_in_final_message(self):
        for status, expected in (
            ("uploaded", "архив базы обновлён"),
            ("error", "загрузка базы не удалась"),
        ):
            with self.subTest(status=status):
                self.assertIn(
                    expected, self.bot.fmt_done({"google_drive_status": status}, 0)
                )
        self.assertIn("Google Drive", self.bot.fmt_progress({"stage": "google_drive"}))
        for status, expected in (
            ("uploaded", "ZIP карточек добавлен новым файлом"),
            ("error", "загрузка ZIP карточек не удалась"),
        ):
            with self.subTest(snapshot_status=status):
                self.assertIn(
                    expected,
                    self.bot.fmt_done({"google_drive_snapshot_status": status}, 0),
                )
        self.assertIn(
            "ZIP карточек",
            self.bot.fmt_progress({"stage": "google_drive_snapshot"}),
        )

    def test_start_holds_lock_until_pid_is_published(self):
        queries = [
            types.SimpleNamespace(
                answer=AsyncMock(),
                message=types.SimpleNamespace(
                    chat=types.SimpleNamespace(id=7), edit_text=AsyncMock()
                ),
            )
            for _ in range(2)
        ]

        async def inline_thread(function, *args):
            # Моки завершают await сразу: цикл событий с socketpair не требуется.
            self.assertTrue(self.bot.START_LOCK.locked())
            return function(*args)

        def discard_monitor(coroutine):
            coroutine.close()

        with (
            patch.object(self.bot, "running_pid", side_effect=[None, 123]),
            patch.object(self.bot, "start_sync", return_value=self.process) as start,
            patch.object(self.bot.asyncio, "to_thread", side_effect=inline_thread),
            patch.object(
                self.bot.asyncio, "create_task", side_effect=discard_monitor
            ) as monitor,
        ):
            for query in queries:
                coroutine = self.bot.on_run(query)
                try:
                    with self.assertRaises(StopIteration):
                        coroutine.send(None)
                finally:
                    coroutine.close()
        start.assert_called_once_with()
        monitor.assert_called_once()
        self.assertFalse(self.bot.START_LOCK.locked())
        self.assertTrue(
            any("уже идёт" in q.message.edit_text.call_args.args[0] for q in queries)
        )

    def test_start_publishes_pid_and_clears_progress(self):
        Path(self.bot.PROGRESS).write_text("old", encoding="utf-8")
        self.assertIs(self.bot.start_sync(), self.process)
        self.assertEqual(Path(self.bot.LOCK).read_text(encoding="utf-8"), "123")
        self.assertFalse(Path(self.bot.LOCK + ".tmp").exists())
        self.assertFalse(Path(self.bot.PROGRESS).exists())
        self.popen.assert_called_once_with(
            [sys.executable, "sync.py"], cwd=self.bot.BASE, env=os.environ.copy()
        )

    def test_failed_pid_replace_stops_process_and_preserves_lock(self):
        Path(self.bot.LOCK).write_text("old", encoding="utf-8")
        with (
            patch.object(self.bot.os, "replace", side_effect=OSError("Недоступно")),
            self.assertRaises(OSError),
        ):
            self.bot.start_sync()
        self.process.terminate.assert_called_once_with()
        self.process.wait.assert_called_once_with(timeout=5)
        self.assertEqual(Path(self.bot.LOCK).read_text(encoding="utf-8"), "old")
        self.assertFalse(Path(self.bot.LOCK + ".tmp").exists())
