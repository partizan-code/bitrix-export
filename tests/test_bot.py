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
        self.process = Mock(pid=123)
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
            patch.object(self.bot, "monitor", new_callable=AsyncMock) as monitor,
        ):
            self.finish(self.bot.scheduled_run(telegram))
            start.assert_not_called()
            telegram.send_message.assert_not_awaited()
            monitor.assert_not_awaited()
            self.finish(self.bot.scheduled_run(telegram))
        start.assert_called_once_with()
        monitor.assert_awaited_once_with(
            [telegram.send_message.return_value], self.process
        )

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

    def test_schedule_notifies_all_chats_despite_telegram_failure(self):
        message = Mock()
        telegram = Mock(
            send_message=AsyncMock(
                side_effect=[self.bot.TelegramAPIError("Недоступно"), message]
            )
        )
        with (
            patch.object(self.bot, "ALLOWED", {7, 8}),
            patch.object(self.bot, "running_pid", return_value=None),
            patch.object(self.bot.asyncio, "to_thread", side_effect=self.inline_thread),
            patch.object(self.bot, "monitor", new_callable=AsyncMock) as monitor,
        ):
            self.finish(self.bot.scheduled_run(telegram))
        self.popen.assert_called_once()
        self.assertEqual(
            [call.args[0] for call in telegram.send_message.await_args_list], [7, 8]
        )
        monitor.assert_awaited_once_with([message], self.process)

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
            patch.object(self.bot, "monitor", new_callable=AsyncMock),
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
