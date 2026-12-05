import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from textwrap import shorten
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import Message

from moderation import DEFAULT_RULES, FormatRules, legacy_local_format, redact_legacy
from storage import HomeworkStore, Task


logger = logging.getLogger(__name__)
REMINDER_HOUR = 19
ALBUM_PAUSE = 0.9


def display_text(task: Task, rules: FormatRules = DEFAULT_RULES) -> str:
    candidate = task.formatted_text
    if candidate is not None and candidate == legacy_local_format(task.text):
        candidate = None
    return redact_legacy(rules.render(task.text, candidate))


@dataclass
class Album:
    messages: dict[int, Message] = field(default_factory=dict)
    last_arrival: float = 0.0


class AlbumBuffer:
    def __init__(self, isolation: SimpleEventIsolation):
        self.isolation = isolation
        self.albums: dict[tuple[int, str], Album] = {}
        self.work: set[asyncio.Task] = set()

    def add(
        self, message: Message, state: FSMContext, finish: Callable[[list[Message]], Awaitable[None]],
    ) -> None:
        key = (message.chat.id, message.media_group_id)
        if key not in self.albums:
            self.albums[key] = Album()
            task = asyncio.create_task(self.flush(key, state, finish))
            self.work.add(task)
            task.add_done_callback(self.work.discard)
        album = self.albums[key]
        album.messages[message.message_id] = message
        album.last_arrival = asyncio.get_running_loop().time()

    async def flush(self, key: tuple[int, str], state: FSMContext, finish) -> None:
        album = self.albums[key]
        loop = asyncio.get_running_loop()
        try:
            while True:
                await asyncio.sleep(max(0, album.last_arrival + ALBUM_PAUSE - loop.time()))
                async with self.isolation.lock(state.key):
                    if loop.time() < album.last_arrival + ALBUM_PAUSE:
                        continue
                    await finish([album.messages[i] for i in sorted(album.messages)[:10]])
                    return
        except Exception:
            logger.exception("Не удалось обработать альбом.")
            if album.messages:
                try:
                    await next(iter(album.messages.values())).answer("Не удалось обработать альбом. Проверь список заданий.")
                except TelegramAPIError:
                    logger.warning("Не удалось сообщить об ошибке обработки альбома.")
        finally:
            self.albums.pop(key, None)

    async def close(self) -> None:
        for task in self.work:
            task.cancel()
        await asyncio.gather(*self.work, return_exceptions=True)


async def send_reminders(bot: Bot, store: HomeworkStore, now: datetime, rules: FormatRules = DEFAULT_RULES) -> None:
    if now.hour < REMINDER_HOUR:
        return
    today = now.date()
    due = today + timedelta(days=1)
    for user_id in store.reminder_users(due):
        tasks, _, pages = store.tasks(
            subject_id=None, author_id=None, archived=False, today=today, page=0, page_size=8,
            due_range=(due, due), pending_for=user_id,
        )
        if not tasks or not store.claim_reminder(user_id, due):
            continue
        lines = [f"🔔 На завтра, {due.strftime('%d.%m')}, осталось:"]
        for task in tasks:
            preview = shorten(display_text(task, rules) or "Фото задания", width=140, placeholder="…")
            subject = shorten(task.subject, width=70, placeholder="…")
            lines.append(f"• {subject} · {preview}")
        if pages > 1:
            lines.append("Остальные задания на завтра есть в разделе «Что задали».")
        try:
            await bot.send_message(user_id, "\n\n".join(lines), disable_web_page_preview=True)
        except TelegramRetryAfter as error:
            store.release_reminder(user_id, due)
            logger.info("Telegram ограничил отправку напоминаний на %s с.", error.retry_after)
            return
        except TelegramForbiddenError:
            store.set_subscription(user_id, False)
        except TelegramAPIError as error:
            logger.warning("Ошибка доставки напоминания: %s.", type(error).__name__)


async def reminder_loop(bot: Bot, store: HomeworkStore, timezone: ZoneInfo, rules: FormatRules) -> None:
    while True:
        try:
            await send_reminders(bot, store, datetime.now(timezone), rules)
        except Exception:
            logger.exception("Не удалось проверить вечерние напоминания.")
        await asyncio.sleep(60)
