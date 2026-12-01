"""
Одна кнопка «▶️ Запустить выгрузку»:
  - запускает sync.py подпроцессом;
  - повторный запуск во время работы запрещён (lock-файл с PID);
  - раз в 5 сек проверяет прогресс и обновляет сообщение
    (читает data/progress.json, который пишет sync.py);
  - по завершении присылает ZIP-архив снимка (если <= ~45 МБ,
    иначе — путь на сервере).
Ежедневный запуск через APScheduler: занятый прогон пропускается до завтра.
По расписанию сообщения и ZIP не отправляются; ошибки — кратко в ADMIN_ID.
"""

import asyncio
import glob
import json
import os
import subprocess
import sys
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler

import config  # загружает .env / .env.dev и даёт пути DATA_DIR/EXPORT_DIR
from logging_setup import log, run_cli

TOKEN = os.environ.get("TG_BOT_TOKEN", "")
ALLOWED = {
    int(x) for x in os.environ.get("TG_CHAT_ID", "").replace(" ", "").split(",") if x
}

BASE = os.path.dirname(os.path.abspath(__file__))
LOCK = os.path.join(config.DATA_DIR, "sync.lock")
PROGRESS = os.path.join(config.DATA_DIR, "progress.json")

KB = InlineKeyboardMarkup(
    inline_keyboard=[
        [InlineKeyboardButton(text="▶️ Запустить выгрузку", callback_data="run")]
    ]
)

MAX_TG_FILE = 45 * 1024 * 1024  # лимит Bot API ~50 МБ, берём с запасом
POLL_SEC = 5  # период обновления прогресса в чате
START_LOCK = asyncio.Lock()


# ------------------------------------------------------------------ helpers
def allowed(chat_id: int) -> bool:
    return bool(ALLOWED) and chat_id in ALLOWED


def running_pid():
    """PID живого sync.py из lock-файла, иначе None."""
    try:
        with open(LOCK, "r", encoding="utf-8") as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)  # жив ли процесс
        return pid
    except (OSError, ValueError):
        return None


def read_progress():
    try:
        with open(PROGRESS, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def start_sync():
    """Запустить выгрузку и атомарно записать PID; вызывается в рабочем потоке."""
    try:
        os.remove(PROGRESS)
    except OSError:
        pass
    proc = subprocess.Popen(
        [sys.executable, "sync.py"], cwd=BASE, env=os.environ.copy()
    )
    temporary = LOCK + ".tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as f:
            f.write(str(proc.pid))
        os.replace(temporary, LOCK)
    except BaseException:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        raise
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)
    return proc


def latest_zip():
    zips = glob.glob(os.path.join(config.EXPORT_DIR, "*.zip"))
    return max(zips, key=os.path.getmtime) if zips else None


def fmt_progress(p):
    """Текст сообщения о прогрессе из progress.json."""
    if not p:
        return "⏳ Выгрузка запущена, подготовка (справочники, выборка)…"
    ent = p.get("entity")
    if ent:
        title = "Сделки" if ent == "deal" else "Лиды"
        return (
            f"⚙️ {title}: {p.get('stage', '')}\n"
            f"Обработано: {p.get('processed', 0)} / {p.get('total', 0)}\n"
            f"Из store без обработки: {p.get('reused', 0)}\n"
            f"Ошибок: {p.get('errors', 0)}"
        )
    if p.get("stage") == "google_drive":
        return "⏳ Архивация SQLite и загрузка на Google Drive…"
    if p.get("stage") == "google_drive_snapshot":
        return "⏳ Загрузка ZIP карточек на Google Drive…"
    return "⏳ Финальная сборка (manifest, архив)…"


def fmt_done(p, returncode):
    """Итоговое сообщение в HTML с именем архива в виде кода."""
    ok = returncode == 0
    lines = [
        "✅ Выгрузка завершена."
        if ok
        else f"⚠️ sync.py завершился с кодом {returncode} — см. лог."
    ]
    if p:
        lines.append(f"Сделок: {p.get('deals', 0)}, лидов: {p.get('leads', 0)}")
        if p.get("errors"):
            lines.append(
                f"Ошибок: {p['errors']} (объекты повторятся при следующем запуске)"
            )
    text = escape("\n".join(lines))
    if p and p.get("zip"):
        text += f"\nАрхив: <code>{escape(str(p['zip']))}</code>"
    if p and p.get("google_drive_status") == "uploaded":
        text += "\nGoogle Drive: архив базы обновлён."
    elif p and p.get("google_drive_status") == "error":
        text += "\n⚠️ Google Drive: загрузка базы не удалась — см. error.log."
    if p and p.get("google_drive_snapshot_status") == "uploaded":
        text += "\nGoogle Drive: ZIP карточек добавлен новым файлом."
    elif p and p.get("google_drive_snapshot_status") == "error":
        text += "\n⚠️ Google Drive: загрузка ZIP карточек не удалась — см. error.log."
    return text


# ------------------------------------------------------------------ мониторинг
async def monitor(messages: list[Message], proc: subprocess.Popen) -> dict | None:
    """Обновлять прогресс и отправлять результат в чаты запуска."""
    last_text = ""
    while proc.poll() is None:
        text = fmt_progress(read_progress()) if messages else ""
        if text != last_text:
            for msg in messages:
                try:
                    await msg.edit_text(text)
                except TelegramAPIError as e:
                    log.debug("edit progress: {}", e)
            last_text = text
        await asyncio.sleep(POLL_SEC)

    if proc.returncode:
        log.error("sync.py завершился с кодом {} (PID {})", proc.returncode, proc.pid)
    else:
        log.info("sync.py завершён (PID {})", proc.pid)

    try:
        os.remove(LOCK)
    except OSError:
        pass

    p = read_progress()
    for msg in messages:
        try:
            await send_result(msg, p, proc.returncode)
        except TelegramAPIError as e:
            log.warning("Не удалось отправить результат выгрузки: {}", e)
    return p


async def send_result(msg: Message, progress: dict | None, returncode: int) -> None:
    """Отправить итог и архив в один чат."""
    try:
        await msg.edit_text(
            fmt_done(progress, returncode), parse_mode="HTML", reply_markup=KB
        )
    except TelegramAPIError as e:
        log.debug("edit done: {}", e)

    zpath = latest_zip()
    if not zpath:
        await msg.answer("Архив не найден в export/ — проверьте лог прогона.")
        return
    size = os.path.getsize(zpath)
    if size <= MAX_TG_FILE:
        await msg.answer_document(
            FSInputFile(zpath, filename=os.path.basename(zpath)),
            caption=f"Снимок ({size / 1024 / 1024:.1f} МБ)",
        )
    else:
        await msg.answer(
            f"Архив {size / 1024 / 1024:.1f} МБ — больше лимита Telegram.\n"
            f"Заберите с сервера:\n<code>{escape(zpath)}</code>",
            parse_mode="HTML",
        )


def scheduled_error(progress: dict | None, returncode: int) -> str:
    """Краткая суть сбоя без содержимого карточек, путей и текстов исключений."""
    if returncode:
        return f"процесс завершился с кодом {returncode}"
    p = progress or {}
    errors = []
    if p.get("errors"):
        errors.append("ошибки обработки объектов")
    for key, description in (
        ("sqlite_status", "не удалось сохранить SQLite"),
        ("google_drive_status", "не удалось загрузить базу на Google Drive"),
        ("google_drive_snapshot_status", "не удалось загрузить ZIP на Google Drive"),
    ):
        if p.get(key) == "error":
            errors.append(description)
    return "; ".join(errors)


async def notify_admin(bot: Bot, error: str) -> None:
    """Отправить одно краткое уведомление; сбой доставки оставить в логах."""
    if not config.ADMIN_ID:
        log.error("Не задан ADMIN_ID: уведомление об ошибке расписания не отправлено")
        return
    try:
        await bot.send_message(config.ADMIN_ID, f"⚠️ Выгрузка по расписанию: {error}.")
    except TelegramAPIError:
        log.exception("Не удалось уведомить администратора об ошибке расписания")


async def scheduled_run(bot: Bot) -> None:
    """Запустить без сообщений и ZIP; при сбое кратко уведомить администратора."""
    phase = "не удалось запустить выгрузку"
    try:
        if START_LOCK.locked():
            log.info("Выгрузка по расписанию пропущена: выполняется запуск выгрузки")
            return
        async with START_LOCK:
            pid = await asyncio.to_thread(running_pid)
            if pid or os.path.exists(os.path.join(config.DATA_DIR, "workspace.lock")):
                log.info("Выгрузка по расписанию пропущена: рабочий каталог занят")
                return
            proc = await asyncio.to_thread(start_sync)
        log.info("sync.py запущен по расписанию, PID {}", proc.pid)
        phase = "ошибка контроля выгрузки"
        progress = await monitor([], proc)
        error = scheduled_error(progress, proc.returncode)
    except Exception:  # noqa: BLE001 — сбой задания не должен останавливать бота
        log.exception("Ошибка выгрузки по расписанию: {}", phase)
        error = phase
    if error:
        await notify_admin(bot, error)


async def run_bot(bot: Bot) -> None:
    """Запустить polling и ежедневное задание в одном цикле asyncio."""
    scheduler = AsyncIOScheduler(timezone=config.EXPORT_SCHEDULE_TZ)
    scheduler.add_job(
        scheduled_run,
        "cron",
        hour=config.EXPORT_SCHEDULE_HOUR,
        minute=config.EXPORT_SCHEDULE_MINUTE,
        second=0,
        args=[bot],
        id="daily_export",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
    )
    scheduler.start()
    log.info(
        "Ежедневная выгрузка: {:02d}:{:02d} ({})",
        config.EXPORT_SCHEDULE_HOUR,
        config.EXPORT_SCHEDULE_MINUTE,
        config.EXPORT_SCHEDULE_TZ,
    )
    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)


# ------------------------------------------------------------------ handlers
dp = Dispatcher()


@dp.message(CommandStart())
async def cmd_start(m: Message):
    if not allowed(m.chat.id):
        log.warning("Чужой чат {}", m.chat.id)
        return
    pid = running_pid()
    text = (
        f"⚙️ Выгрузка сейчас идёт (PID {pid})." if pid else "Сервис выгрузки из Bitrix24"
    )
    await m.answer(text, reply_markup=KB)


@dp.callback_query(F.data == "run")
async def on_run(q: CallbackQuery):
    await q.answer()
    if not allowed(q.message.chat.id):
        log.warning("Чужой чат {}", q.message.chat.id)
        return

    async with START_LOCK:
        pid = await asyncio.to_thread(running_pid)
        if pid:
            await q.message.edit_text(
                f"⚠️ Выгрузка уже идёт (PID {pid}) — дождись завершения.",
                reply_markup=KB,
            )
            return
        proc = await asyncio.to_thread(start_sync)
    log.info("sync.py запущен из бота, PID {}", proc.pid)

    messages = []
    try:
        messages.append(await q.message.edit_text("🚀 Выгрузка запущена…"))
    except TelegramAPIError as e:
        log.warning("Не удалось уведомить о запуске выгрузки: {}", e)
    asyncio.create_task(monitor(messages, proc))


# ------------------------------------------------------------------ main
def main():
    if not TOKEN:
        raise SystemExit(
            "Не задан TG_BOT_TOKEN. Укажите его в .env (для разработки — .env.dev) "
            "рядом с config.py."
        )
    if not ALLOWED:
        raise SystemExit(
            "Не задан TG_CHAT_ID. Укажите его в .env (для разработки — .env.dev) "
            "рядом с config.py — "
            "без него кнопкой мог бы воспользоваться любой"
        )
    if not config.ADMIN_ID:
        raise SystemExit(
            "Не задан ADMIN_ID. Укажите ID чата администратора в .env/.env.dev."
        )
    bot = Bot(TOKEN)
    log.info("Бот запущен: разрешённых чатов {}", len(ALLOWED))
    asyncio.run(run_bot(bot))


if __name__ == "__main__":
    run_cli(main)
