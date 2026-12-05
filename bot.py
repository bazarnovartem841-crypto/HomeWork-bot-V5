import asyncio
import logging
import os
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from hmac import compare_digest
from pathlib import Path
from textwrap import shorten
from unicodedata import category
from zoneinfo import ZoneInfo

from aiohttp import ClientSession
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramUnauthorizedError
from aiogram.filters import Command, CommandStart
from aiogram.filters.command import CommandObject
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import (
    BotCommand, CallbackQuery, ErrorEvent, InlineKeyboardButton, InlineKeyboardMarkup,
    InputMediaPhoto, KeyboardButton, Message, ReplyKeyboardMarkup,
)

from calendar_store import ASSESSMENT_KINDS, CalendarStore
from calendar_ui import CalendarButton, CatchupButton, calendar_view, catchup_view, day_label, read_day, read_period
from delivery import AlbumBuffer, REMINDER_HOUR, display_text, reminder_loop
from media import read_media, transcribe_voice
from moderation import DEFAULT_RULES, MEDIA_LOCK, FormatRules, HomeworkModerator, load_format_rules, redact_legacy
from school import DAY_NAMES, Schedule, class_digest, spoken_deadline
from storage import HomeworkStore, Task


ROOT = Path(__file__).resolve().parent
PAGE_SIZE = 6
TEXT_CHUNK = 1800
ADD = "📝 Добавить ДЗ"
VIEW = "📋 Посмотреть ДЗ"
MINE = "📌 Мои задания"
AGENDA = "🗓 На неделю"
CALENDAR = "📅 Проверочные и контрольные"
CATCHUP = "⏪ Пропустил день"
RENAME = "✏️ Изменить имя"
REMINDERS = "🔔 Напоминания"
SEARCH_TEXT = "🔎 Поиск"
CANCEL = "❌ Отмена"
WEEK, SEARCH = -2, -4
MENU = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=ADD), KeyboardButton(text=VIEW)],
              [KeyboardButton(text=AGENDA), KeyboardButton(text=MINE)],
              [KeyboardButton(text=CATCHUP), KeyboardButton(text=CALENDAR)],
              [KeyboardButton(text=SEARCH_TEXT), KeyboardButton(text=REMINDERS)],
              [KeyboardButton(text=RENAME)]],
    resize_keyboard=True,
)
INPUT = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=CANCEL)]], resize_keyboard=True)
SUBMISSION_PROMPT = "Можешь отправить фото, альбом, текст или голосовое. Голосовое расшифровывает Pollinations."
logger = logging.getLogger(__name__)

router = Router()
class_router = Router()
publication_lock = asyncio.Lock()
router.message.filter(F.chat.type == ChatType.PRIVATE, F.from_user)
router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)


@dataclass(frozen=True)
class Settings:
    db_path: Path
    legacy_path: Path
    timezone: ZoneInfo
    admin_ids: frozenset[int]
    invite: str
    format_rules: FormatRules = DEFAULT_RULES
    schedule: Schedule = Schedule()
    class_chat_id: int | None = None

    @classmethod
    def from_env(cls):
        raw_chat = os.environ.get("CLASS_CHAT_ID", "").strip()
        try:
            class_chat_id = int(raw_chat) if raw_chat else None
            if class_chat_id is not None and class_chat_id >= 0:
                raise ValueError
        except ValueError:
            logger.warning("CLASS_CHAT_ID должен быть отрицательным ID группы Telegram. Публикация отключена.")
            class_chat_id = None
        return cls(
            db_path=Path(os.environ.get("BOT_DB_PATH") or ROOT / "bot_data.sqlite3"),
            legacy_path=Path(os.environ.get("BOT_LEGACY_JSON_PATH") or ROOT / "bot_data.json"),
            timezone=ZoneInfo(os.environ.get("BOT_TIMEZONE") or "Europe/Moscow"),
            admin_ids=frozenset(int(value) for value in os.environ.get("TELEGRAM_ADMIN_IDS", "").replace(",", " ").split()),
            invite=os.environ.get("CLASS_INVITE_CODE", "").strip(),
            format_rules=load_format_rules(ROOT / "format_rules.json"),
            schedule=Schedule.load(ROOT / "school_schedule.json"),
            class_chat_id=class_chat_id,
        )

    def today(self) -> date:
        return datetime.now(self.timezone).date()


class Flow(StatesGroup):
    invite = State()
    name = State()
    content = State()
    deadline = State()
    duplicate = State()
    preview = State()
    preview_deadline = State()
    search = State()
    report = State()
    publish = State()
    assessment_title = State()
    assessment_date = State()
    missed_period = State()


class SubjectButton(CallbackData, prefix="sub"):
    action: str
    subject_id: int = 0


class BrowseButton(CallbackData, prefix="list"):
    scope: int
    archived: bool = False
    page: int = 0
    pending: bool = False


class TaskButton(CallbackData, prefix="hw"):
    action: str
    task_id: int
    scope: int
    archived: bool = False
    page: int = 0
    pending: bool = False

    def browse(self) -> BrowseButton:
        return BrowseButton(scope=self.scope, archived=self.archived, page=self.page, pending=self.pending)

    def with_action(self, action: str):
        return self.model_copy(update={"action": action})


class ReminderButton(CallbackData, prefix="rem"):
    enable: bool


class DuplicateButton(CallbackData, prefix="dup"):
    source_id: int
    add: bool


class DraftButton(CallbackData, prefix="draft"):
    action: str
    draft_id: int


class PublicationButton(CallbackData, prefix="post"):
    source_id: int


class RegisteredCallback(BaseMiddleware):
    async def __call__(self, handler, event: CallbackQuery, data: dict):
        if not isinstance(event.message, Message):
            await event.answer("Сообщение недоступно. Открой меню через /start.", show_alert=True)
            return
        if data["store"].name(event.from_user.id) is None:
            await event.answer("Сначала зарегистрируйся через /start.", show_alert=True)
            return
        data["panel"] = event.message
        return await handler(event, data)


router.callback_query.middleware(RegisteredCallback())


def button(text: str, data: CallbackData) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data.pack())


def task_link(task_id: int, subject_id: int) -> str:
    return TaskButton(action="show", task_id=task_id, scope=subject_id).pack()


def keyboard(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def subject_buttons(store: HomeworkStore, *, adding: bool) -> InlineKeyboardMarkup:
    buttons = [
        button(name, SubjectButton(action="add", subject_id=subject_id) if adding else BrowseButton(scope=subject_id))
        for subject_id, name in store.subjects()
    ]
    return keyboard([buttons[i:i + 2] for i in range(0, len(buttons), 2)])


def normalize_name(text: str) -> str | None:
    name = " ".join(text.split())
    if not 2 <= len(name) <= 35:
        return None
    if sum(category(char).startswith("L") for char in name) < 2:
        return None
    if all(category(char)[0] in "LM" or char in " -–.'’" for char in name):
        return name
    return None


def parse_deadline(text: str, today: date) -> date | None:
    if text == "-":
        return None
    if text.casefold() == "сегодня":
        return today
    if text.casefold() == "завтра":
        return today + timedelta(days=1)
    deadline = datetime.strptime(text, "%d.%m.%Y").date()
    if deadline < today:
        raise ValueError("Срок уже прошёл")
    return deadline


def format_date(value: str) -> str:
    return date.fromisoformat(value).strftime("%d.%m.%Y")


async def replace_panel(panel: Message, text: str, markup: InlineKeyboardMarkup | None) -> None:
    try:
        await panel.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except TelegramBadRequest as error:
        if "message is not modified" not in error.message:
            raise


async def registration(message: Message, state: FSMContext, settings: Settings) -> None:
    if settings.invite and message.from_user.id not in settings.admin_ids:
        await state.set_state(Flow.invite)
        await message.answer("Введи код приглашения, который дал администратор класса.", reply_markup=INPUT)
        return
    await ask_name(message, state)


async def ask_name(message: Message, state: FSMContext) -> None:
    await state.set_state(Flow.name)
    await message.answer("Как тебя подписывать под заданиями? Подойдёт имя или ник.", reply_markup=INPUT)


@router.message(CommandStart())
async def start(message: Message, state: FSMContext, store: HomeworkStore, settings: Settings) -> None:
    await state.clear()
    name = store.name(message.from_user.id)
    if name is None:
        await registration(message, state, settings)
        return
    await message.answer(f"Привет, {name}! Выбери действие в меню.", reply_markup=MENU)


@router.message(Command("id"))
async def show_id(message: Message) -> None:
    await message.answer(f"Твой Telegram ID: {message.from_user.id}")


@router.message(Command("schedule"))
async def show_schedule(message: Message, state: FSMContext, store: HomeworkStore, settings: Settings) -> None:
    if await require_user(message, state, store, settings):
        db = CalendarStore(store)
        today = settings.today()
        lines = ["Расписание на ближайшие семь дней"]
        for offset in range(7):
            day = today + timedelta(days=offset)
            lessons = db.lessons(settings.schedule, day)
            if lessons:
                listing = shorten(", ".join(lessons), width=220, placeholder="…")
                lines.append(f"{day:%d.%m} · {DAY_NAMES[day.weekday()]} · {listing}")
        if len(lines) == 1:
            lines.append("Расписание ещё не заполнено.")
        await message.answer("\n\n".join(lines), reply_markup=MENU)


@router.message(Command("publish"))
async def start_class_publication(message: Message, state: FSMContext, store: HomeworkStore, settings: Settings) -> None:
    if message.from_user.id not in settings.admin_ids:
        await message.answer("Опубликовать список может администратор.")
        return
    if not settings.class_chat_id:
        await message.answer("Сначала настрой CLASS_CHAT_ID. Узнать ID группы можно командой /chatid в чате класса.")
        return
    if not await require_user(message, state, store, settings):
        return
    due = settings.today() + timedelta(days=1)
    tasks = store.tasks_due_on(due)
    if not tasks:
        await message.answer("На завтра нет заданий со сроком.", reply_markup=MENU)
        return
    source_id = message.message_id
    text = class_digest(tasks, len(tasks), due, settings.format_rules)
    await state.set_data({"source_id": source_id, "due_on": due.isoformat(), "text": text})
    await state.set_state(Flow.publish)
    await message.answer("Предпросмотр сообщения для чата класса\n\n" + text, reply_markup=keyboard([
        [button("Отправить в чат класса", PublicationButton(source_id=source_id))],
    ]), disable_web_page_preview=True)


@router.message(Command("cancel"))
@router.message(F.text == CANCEL)
async def cancel(message: Message, state: FSMContext, store: HomeworkStore) -> None:
    await state.clear()
    if store.name(message.from_user.id) is None:
        await message.answer("Регистрация отменена. Чтобы начать снова, используй /start.")
        return
    await message.answer("Действие отменено.", reply_markup=MENU)


async def require_user(message: Message, state: FSMContext, store: HomeworkStore, settings: Settings) -> bool:
    await state.clear()
    if store.name(message.from_user.id) is None:
        await registration(message, state, settings)
        return False
    return True


@router.message(F.text == RENAME)
async def rename(message: Message, state: FSMContext, store: HomeworkStore, settings: Settings) -> None:
    if await require_user(message, state, store, settings):
        await ask_name(message, state)


@router.message(F.text.in_({ADD, VIEW, MINE, AGENDA, "🗓 Что задали", CALENDAR, CATCHUP, REMINDERS, SEARCH_TEXT}))
async def menu(message: Message, state: FSMContext, store: HomeworkStore, settings: Settings) -> None:
    if not await require_user(message, state, store, settings):
        return
    if message.text in {MINE, AGENDA, "🗓 Что задали"}:
        view = BrowseButton(scope=0 if message.text == MINE else WEEK)
        text, markup = browse_view(view, store, message.from_user.id, settings.today(), settings.format_rules)
        await message.answer(text, reply_markup=markup, disable_web_page_preview=True)
        return
    if message.text == REMINDERS:
        text, markup = reminders_view(store.subscribed(message.from_user.id), settings)
        await message.answer(text, reply_markup=markup)
        return
    if message.text == SEARCH_TEXT:
        await state.set_state(Flow.search)
        await message.answer("Ищи по слову, странице («стр. 42») или номеру записи («№42»). Поиск включает архив.", reply_markup=INPUT)
        return
    if message.text == CALENDAR:
        text, markup = calendar_view(store, settings, message.from_user.id)
        await message.answer(text, reply_markup=markup)
        return
    if message.text == CATCHUP:
        yesterday = settings.today() - timedelta(days=1)
        text, markup = catchup_view(store, settings, yesterday, yesterday, 0, task_link)
        await message.answer(text, reply_markup=markup)
        return
    adding = message.text == ADD
    text = "К какому предмету добавить задание?" if adding else "По какому предмету показать задания?"
    await message.answer(text, reply_markup=subject_buttons(store, adding=adding))


@router.message(Flow.invite, F.text)
async def accept_invite(message: Message, state: FSMContext, settings: Settings) -> None:
    if settings.invite and not compare_digest(message.text.strip().encode(), settings.invite.encode()):
        await message.answer("Код не подошёл. Сверь его с приглашением и попробуй снова.")
        return
    await ask_name(message, state)


@router.message(Flow.name, F.text)
async def set_name(message: Message, state: FSMContext, store: HomeworkStore) -> None:
    name = normalize_name(message.text)
    if name is None:
        await message.answer("Введи от 2 до 35 символов. Подойдут буквы, пробелы, дефис, точка и апостроф.")
        return
    store.save_name(message.from_user.id, name)
    await state.clear()
    await message.answer(f"Готово! Под заданиями будет подпись «{name}».", reply_markup=MENU)


def reminders_view(subscribed: bool, settings: Settings) -> tuple[str, InlineKeyboardMarkup]:
    status = "Включены" if subscribed else "Выключены"
    text = (f"Напоминания · {status}\n\nВ {REMINDER_HOUR:02}:00 ({settings.timezone.key}) "
            "бот присылает одно сообщение с невыполненными заданиями на завтра.")
    label = "Выключить напоминания" if subscribed else "Включить напоминания"
    return text, keyboard([[button(label, ReminderButton(enable=not subscribed))]])


@router.callback_query(ReminderButton.filter())
async def set_reminders(
    query: CallbackQuery, callback_data: ReminderButton, panel: Message, store: HomeworkStore, settings: Settings,
) -> None:
    store.set_subscription(query.from_user.id, callback_data.enable)
    await query.answer()
    text, markup = reminders_view(callback_data.enable, settings)
    await replace_panel(panel, text, markup)


@router.callback_query(SubjectButton.filter(F.action == "subjects"))
async def show_subjects(query: CallbackQuery, panel: Message, store: HomeworkStore) -> None:
    await query.answer()
    await replace_panel(panel, "По какому предмету показать задания?", subject_buttons(store, adding=False))


@router.callback_query(SubjectButton.filter(F.action == "add"))
async def choose_subject(
    query: CallbackQuery, callback_data: SubjectButton, panel: Message, state: FSMContext, store: HomeworkStore,
) -> None:
    subject = store.subject(callback_data.subject_id)
    if subject is None:
        await query.answer("Этот предмет недоступен.", show_alert=True)
        return
    await state.set_data({"subject_id": callback_data.subject_id, "input_id": query.id})
    await state.set_state(Flow.content)
    await query.answer()
    await panel.answer(f"{subject}\n\n{SUBMISSION_PROMPT}", reply_markup=INPUT)


@router.message(Flow.search, F.text)
async def submit_search(message: Message, state: FSMContext, store: HomeworkStore, settings: Settings) -> None:
    query = " ".join(message.text.split())
    if not any(char.isalnum() for char in query) or len(query) > 100:
        await message.answer("Введи слово или номер задания. Длина запроса до 100 символов.")
        return
    user_id = message.from_user.id
    store.set_search_query(user_id, query)
    await state.clear()
    await message.answer("Поиск по заданиям и архиву", reply_markup=MENU)
    text, markup = browse_view(BrowseButton(scope=SEARCH), store, user_id, settings.today(), settings.format_rules)
    await message.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(CalendarButton.filter())
async def calendar_action(
    query: CallbackQuery, callback_data: CalendarButton, panel: Message, state: FSMContext,
    store: HomeworkStore, settings: Settings,
) -> None:
    user_id = query.from_user.id
    action = callback_data.action
    if action == "show":
        text, markup = calendar_view(store, settings, user_id, callback_data.page)
        await query.answer()
        await replace_panel(panel, text, markup)
        return
    if user_id not in settings.admin_ids:
        await query.answer("Добавлять работы может администратор класса.", show_alert=True)
        return
    if action == "add":
        await state.clear()
        await query.answer()
        await panel.answer("Какую работу добавить?", reply_markup=keyboard([
            [button(kind, CalendarButton(action=kind)) for kind in ASSESSMENT_KINDS],
        ]))
        return
    if action not in ASSESSMENT_KINDS:
        await query.answer("Кнопка устарела. Открой календарь снова.", show_alert=True)
        return
    await state.set_data({"assessment_kind": action})
    await state.set_state(Flow.assessment_title)
    await query.answer()
    await panel.answer("Напиши предмет и, если знаешь, тему. Например, «Геометрия · окружность».", reply_markup=INPUT)


@router.message(Flow.assessment_title, F.text)
async def assessment_title(message: Message, state: FSMContext, settings: Settings) -> None:
    if message.from_user.id not in settings.admin_ids:
        await state.clear()
        await message.answer("Добавлять работы может администратор класса.", reply_markup=MENU)
        return
    title = " ".join(message.text.split())
    if not title or len(title) > 160:
        await message.answer("Введи предмет или тему длиной до 160 символов.")
        return
    await state.update_data(assessment_title=title)
    await state.set_state(Flow.assessment_date)
    await message.answer("Когда работа? Напиши дату, например 16.12, или «завтра».", reply_markup=INPUT)


@router.message(Flow.assessment_date, F.text)
async def assessment_date(message: Message, state: FSMContext, store: HomeworkStore, settings: Settings) -> None:
    user_id = message.from_user.id
    if user_id not in settings.admin_ids:
        await state.clear()
        await message.answer("Добавлять работы может администратор класса.", reply_markup=MENU)
        return
    today = settings.today()
    try:
        due = read_day(message.text, today)
        if due < today:
            raise ValueError
    except ValueError:
        await message.answer("Укажи сегодняшнюю или будущую дату, например 16.12 или 16.12.2026.")
        return
    draft = await state.get_data()
    CalendarStore(store).add_assessment(draft["assessment_kind"], draft["assessment_title"], due, today, user_id)
    await state.clear()
    await message.answer("Работа добавлена в календарь.", reply_markup=MENU)
    text, markup = calendar_view(store, settings, user_id)
    await message.answer(text, reply_markup=markup)


@router.callback_query(CatchupButton.filter())
async def catchup_action(
    query: CallbackQuery, callback_data: CatchupButton, panel: Message, state: FSMContext,
    store: HomeworkStore, settings: Settings,
) -> None:
    action = callback_data.action
    if action == "pick":
        await state.clear()
        await state.set_state(Flow.missed_period)
        await query.answer()
        await panel.answer("Напиши дату или период, например 04.12 или 01.12 – 04.12.", reply_markup=INPUT)
        return
    today = settings.today()
    if action in {"today", "yesterday"}:
        start = end = today - timedelta(days=int(action == "yesterday"))
    else:
        try:
            start = date.fromordinal(callback_data.start)
            end = date.fromordinal(callback_data.end)
            if end > today or not 0 <= (end - start).days <= 30:
                raise ValueError
        except ValueError:
            await query.answer("Открой «Пропустил день» снова.", show_alert=True)
            return
    await query.answer()
    text, markup = catchup_view(store, settings, start, end, callback_data.page, task_link)
    await replace_panel(panel, text, markup)


@router.message(Flow.missed_period, F.text)
async def missed_period(message: Message, state: FSMContext, store: HomeworkStore, settings: Settings) -> None:
    try:
        start, end = read_period(message.text, settings.today())
    except ValueError:
        await message.answer("Укажи прошедшую дату или период до 31 дня. Например, 01.12 – 04.12.")
        return
    await state.clear()
    await message.answer("Готово.", reply_markup=MENU)
    text, markup = catchup_view(store, settings, start, end, 0, task_link)
    await message.answer(text, reply_markup=markup, disable_web_page_preview=True)


def browse_view(
    view: BrowseButton, store: HomeworkStore, user_id: int, today: date, rules: FormatRules,
) -> tuple[str, InlineKeyboardMarkup]:
    is_search = view.scope == SEARCH
    is_week = view.scope == WEEK
    due_range = (today + timedelta(days=2), today + timedelta(days=8)) if is_week else None
    if is_search:
        query = store.search_query(user_id) or ""
        tasks, page, pages = store.search(query, page=view.page, page_size=PAGE_SIZE)
        lines = [f"Поиск · {redact_legacy(query)}"]
    else:
        title = "На неделю" if is_week else (store.subject(view.scope) if view.scope else "Мои задания")
        tasks, page, pages = store.tasks(
            subject_id=view.scope if view.scope > 0 else None, author_id=user_id if view.scope == 0 else None,
            archived=view.archived, today=today, page=view.page, page_size=PAGE_SIZE,
            due_range=due_range,
        )
        if due_range:
            section = f"Сроки с {due_range[0]:%d.%m} по {due_range[1]:%d.%m}. Начинаем с послезавтра."
        else:
            section = "Архив" if view.archived else "Актуальные задания"
        lines = [f"{title}\n{section}"]
    rows = []
    completed = store.completed(user_id)
    previous_due = None
    for task in tasks:
        if is_week and task.due_on != previous_due:
            lines.append(day_label(date.fromisoformat(task.due_on)))
            previous_due = task.due_on
        preview = shorten(display_text(task, rules) or "Фото задания", width=110, placeholder="…")
        author = shorten(redact_legacy(task.author), width=52, placeholder="…")
        details = [shorten(task.subject, width=60, placeholder="…")] if view.scope <= 0 else []
        details.append(author)
        if task.due_on and not is_week:
            details.append(f"до {format_date(task.due_on)}")
        if is_search and task.is_archived(today):
            details.append("архив")
        photo = " 📷" if task.photo_id else ""
        mark = "✓ " if task.id in completed else ""
        lines.append(f"{mark}№{task.id}{photo}  {preview}\n{' · '.join(details)}")
    for index in range(0, len(tasks), 3):
        rows.append([
            button(f"№{task.id}", TaskButton(
                action="show", task_id=task.id, scope=view.scope, archived=view.archived, page=page, pending=view.pending,
            ))
            for task in tasks[index:index + 3]
        ])
    if not tasks:
        lines.append("Совпадений нет." if is_search else "Здесь пока нет заданий.")
    if pages > 1:
        lines.append(f"Страница {page + 1} из {pages}")
        navigation = []
        if page > 0:
            navigation.append(button("‹ Назад", view.model_copy(update={"page": page - 1})))
        if page + 1 < pages:
            navigation.append(button("Дальше ›", view.model_copy(update={"page": page + 1})))
        rows.append(navigation)
    if not is_search and not is_week:
        rows.append([button("Актуальные" if view.archived else "Архив", BrowseButton(
            scope=view.scope, archived=not view.archived,
        ))])
    if view.scope > 0 or is_week:
        rows.append([button("‹ Предметы", SubjectButton(action="subjects"))])
    return "\n\n".join(lines), keyboard(rows)


@router.callback_query(BrowseButton.filter())
async def browse(
    query: CallbackQuery, callback_data: BrowseButton, panel: Message, store: HomeworkStore, settings: Settings,
) -> None:
    scope = callback_data.scope
    if (scope > 0 and store.subject(scope) is None) or (scope < 0 and scope not in {SEARCH, WEEK}):
        await query.answer("Этот список больше недоступен. Открой меню через /start.", show_alert=True)
        return
    text, markup = browse_view(callback_data, store, query.from_user.id, settings.today(), settings.format_rules)
    await query.answer()
    await replace_panel(panel, text, markup)


def task_view(
    task: Task, view: TaskButton, *, manageable: bool, today: date, rules: FormatRules, done: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    text = f"{shorten(task.subject, width=100, placeholder='…')} · задание №{task.id}"
    meta = [f"Автор: {shorten(redact_legacy(task.author), width=70, placeholder='…')}"]
    if task.created_on:
        meta.append(f"Добавлено: {format_date(task.created_on)}")
    if task.due_on:
        meta.append(f"Сдать до: {format_date(task.due_on)}")
    if task.is_archived(today):
        meta.append("В архиве")
    if done:
        meta.append("✓ Выполнено тобой")
    rendered = display_text(task, rules)
    content = rendered or "Фото задания"
    clipped = len(content) > TEXT_CHUNK
    if clipped:
        content = content[:TEXT_CHUNK].rstrip() + "…"
    rows = []
    if task.photo_id:
        label = f"📷 Открыть фото ({len(task.photos)})" if task.extra_photos else "📷 Открыть фото"
        rows.append([button(label, view.with_action("photo"))])
    if clipped:
        rows.append([button("Весь текст", view.with_action("full"))])
    if task.text and rendered != redact_legacy(task.text):
        rows.append([button("Исходный текст", view.with_action("original"))])
    rows.append([button("↩ Снять отметку" if done else "✓ Сделано", view.with_action("undone" if done else "done"))])
    if manageable:
        deadline_label = "Изменить срок" if task.due_on else "Указать срок"
        rows.append([button("Изменить", view.with_action("edit")), button(deadline_label, view.with_action("deadline"))])
        options = [button("Удалить", view.with_action("confirm"))]
        if task.archived and not task.is_overdue(today):
            options.insert(0, button("Вернуть из архива", view.with_action("restore")))
        elif not task.is_archived(today):
            options.insert(0, button("В архив", view.with_action("archive")))
        rows.append(options)
        rows.append([button("Замечания", view.with_action("reports"))])
    else:
        rows.append([button("Ошибка в задании", view.with_action("report"))])
    rows.append([button("‹ К списку", view.browse())])
    return "\n\n".join([text, "\n".join(meta), content]), keyboard(rows)


@router.callback_query(TaskButton.filter())
async def task_action(
    query: CallbackQuery, callback_data: TaskButton, panel: Message, state: FSMContext,
    store: HomeworkStore, settings: Settings,
) -> None:
    task = store.task(callback_data.task_id)
    if task is None:
        await query.answer("Это задание уже недоступно.", show_alert=True)
        return
    user_id = query.from_user.id
    is_admin = user_id in settings.admin_ids
    manageable = task.can_manage(user_id, is_admin)
    action = callback_data.action

    if action in {"show", "done", "undone"}:
        if action != "show":
            store.set_completed(user_id, task.id, action == "done")
        await query.answer()
        text, markup = task_view(
            task, callback_data, manageable=manageable, today=settings.today(),
            rules=settings.format_rules, done=bool(store.completed(user_id, task.id)),
        )
        await replace_panel(panel, text, markup)
        return
    if action in {"full", "original"}:
        text = redact_legacy(task.text) if action == "original" else display_text(task, settings.format_rules)
        await query.answer()
        await send_long_text(panel, text)
        return
    if action == "photo":
        if not task.photo_id:
            await query.answer("У задания нет фото.", show_alert=True)
            return
        await query.answer()
        try:
            await send_photos(panel, task.photos, f"{task.subject[:100]} · задание №{task.id}")
        except TelegramBadRequest:
            logger.warning("Telegram не смог отправить фото к заданию %s", task.id)
            await panel.answer("Не удалось открыть фото. Автор может загрузить его заново через «Изменить».")
        return
    if action == "report":
        if task.author_id == user_id:
            await query.answer("Ты можешь исправить своё задание через «Изменить».", show_alert=True)
            return
        await state.set_data({"task_id": task.id})
        await state.set_state(Flow.report)
        await query.answer()
        await panel.answer("Что нужно исправить? Укажи, например, верную страницу или дату.", reply_markup=INPUT)
        return
    if not manageable:
        await query.answer("Изменять это задание может автор или администратор.", show_alert=True)
        return
    if action == "reports":
        notes = store.reports(task.id)
        text = f"Последние замечания к заданию №{task.id}"
        if notes:
            text += "\n\n" + "\n\n".join(f"• {redact_legacy(note)}" for note in notes)
        else:
            text += "\n\nПока нет замечаний."
        await query.answer()
        await replace_panel(panel, text, keyboard([[button("‹ К заданию", callback_data.with_action("show"))]]))
        return
    if action in {"edit", "deadline"}:
        await state.set_data({
            "view": callback_data.with_action("show").model_dump(), "input_id": query.id,
            "photos": task.photos, "due_on": task.due_on,
        })
        await state.set_state(Flow.content if action == "edit" else Flow.deadline)
        await query.answer()
        prompt = (
            f"Задание №{task.id}. {SUBMISSION_PROMPT}"
            if action == "edit" else
            f"Когда сдавать задание №{task.id}? Введи дату в формате ДД.ММ.ГГГГ, «сегодня» или «завтра». "
            "Чтобы убрать срок, пришли знак «-»."
        )
        await panel.answer(prompt, reply_markup=INPUT)
        return
    if action == "confirm":
        await query.answer()
        await replace_panel(panel, f"Удалить задание №{task.id} по предмету «{task.subject[:100]}»?", keyboard([[
            button("Удалить", callback_data.with_action("delete")),
            button("Назад", callback_data.with_action("show")),
        ]]))
        return
    if action == "delete":
        changed = store.delete_task(task.id, user_id, is_admin)
        await query.answer("Задание удалено." if changed else "Задание уже недоступно.")
        text, markup = browse_view(callback_data.browse(), store, user_id, settings.today(), settings.format_rules)
        await replace_panel(panel, text, markup)
        return
    if action in {"archive", "restore"}:
        changed = store.set_archived(task.id, user_id, is_admin, archived=action == "archive")
        current = store.task(task.id) if changed else None
        if current is None:
            await query.answer("Задание уже недоступно.", show_alert=True)
            return
        await query.answer("В архиве." if current.is_archived(settings.today()) else "Задание актуально.")
        text, markup = task_view(
            current, callback_data, manageable=manageable, today=settings.today(),
            rules=settings.format_rules, done=bool(store.completed(user_id, current.id)),
        )
        await replace_panel(panel, text, markup)
        return
    await query.answer("Эта кнопка устарела. Открой задание снова.", show_alert=True)


@router.message(Flow.report, F.text)
async def submit_report(message: Message, state: FSMContext, store: HomeworkStore, settings: Settings) -> None:
    note = message.text.strip()
    if not note or len(note) > 400:
        await message.answer("Опиши ошибку одним сообщением до 400 символов.")
        return
    task = store.task((await state.get_data())["task_id"])
    user_id = message.from_user.id
    await state.clear()
    if task is None:
        await message.answer("Задание уже недоступно.", reply_markup=MENU)
        return
    if not store.add_report(task.id, user_id, note):
        await message.answer("По этому заданию уже есть твоё замечание.", reply_markup=MENU)
        return
    link = keyboard([[button("Открыть задание", TaskButton(action="show", task_id=task.id, scope=task.subject_id))]])
    backups = sorted(settings.admin_ids - {user_id, task.author_id})
    recipients = [task.author_id, *backups] if task.author_id is not None else backups
    delivered = False
    for recipient in recipients:
        try:
            await message.bot.send_message(
                recipient, f"Замечание к заданию №{task.id} · {task.subject[:90]}\n\n{redact_legacy(note)}",
                reply_markup=link, disable_web_page_preview=True,
            )
            delivered = True
            break
        except TelegramAPIError:
            logger.warning("Не удалось отправить уведомление о замечании к заданию %s.", task.id)
    if delivered:
        await message.answer("Замечание сохранено. Отправил уведомление.", reply_markup=MENU)
    else:
        await message.answer("Замечание сохранено в карточке задания.", reply_markup=MENU)


async def send_photos(message: Message, photos: tuple[str, ...], caption: str) -> None:
    if len(photos) == 1:
        await message.answer_photo(photos[0], caption=caption)
    elif photos:
        await message.answer_media_group([
            InputMediaPhoto(media=file_id, caption=caption if index == 0 else None)
            for index, file_id in enumerate(photos)
        ])


async def send_long_text(message: Message, text: str) -> None:
    for index in range(0, len(text), TEXT_CHUNK):
        await message.answer(text[index:index + TEXT_CHUNK], disable_web_page_preview=True)


@router.message(Flow.content, F.text | F.photo | F.voice)
async def save_content(
    message: Message, state: FSMContext, store: HomeworkStore, settings: Settings,
    moderator: HomeworkModerator, albums: AlbumBuffer,
) -> None:
    data = await state.get_data()
    if message.voice:
        if not moderator.available:
            await message.answer("Голосовые пока не настроены. Можешь отправить фото или текст.")
            return
        try:
            async with MEDIA_LOCK:
                audio, = await read_media(message.bot, (message.voice.file_id,))
                text = await transcribe_voice(moderator, audio)
        except (ValueError, TelegramAPIError, TimeoutError, OSError):
            await message.answer("Не удалось загрузить голосовое. Попробуй более короткую запись или отправь текст.")
            return
        if not text:
            await message.answer("Не удалось расшифровать голосовое. Попробуй записать ещё раз или отправь текст.")
            return
        if "due_on" not in data and (due := spoken_deadline(text, settings.today())):
            data = {**data, "due_on": due.isoformat()}
        await review_submission(message, message.from_user.id, state, store, settings, moderator, data, text, ())
        return
    if message.media_group_id and message.photo:
        async def finish(messages: list[Message]) -> None:
            if await state.get_state() != Flow.content or (await state.get_data()).get("input_id") != data["input_id"]:
                return
            captions = dict.fromkeys(item.caption.strip() for item in messages if item.caption and item.caption.strip())
            photos = tuple(item.photo[-1].file_id for item in messages)
            await review_submission(
                messages[0], message.from_user.id, state, store, settings, moderator, data, "\n\n".join(captions), photos,
            )

        albums.add(message, state, finish)
        return
    photos = (message.photo[-1].file_id,) if message.photo else ()
    text = (message.text or message.caption or "").strip()
    await review_submission(message, message.from_user.id, state, store, settings, moderator, data, text, photos)


async def review_submission(
    message: Message, user_id: int, state: FSMContext, store: HomeworkStore, settings: Settings,
    moderator: HomeworkModerator, data: dict, text: str, photos: tuple[str, ...],
) -> None:
    if store.name(user_id) is None:
        await state.clear()
        await message.answer("Сначала зарегистрируйся через /start.")
        return
    if not photos and not data.get("photos") and not text:
        await message.answer("Пришли текст задания или фото.")
        return
    review = await moderator.review(text)
    if review.rejection:
        warning = ("В тексте есть брань или оскорбление." if review.rejection == "offensive"
                   else "Проверка распознала спам или текст без задания.")
        await message.answer(f"{warning} Пришли исправленный текст или фото с новой подписью.")
        return
    formatted = review.text if review.used_ai and review.text != text else None
    draft = {
        **data, "text": text, "formatted": formatted, "photos": photos or data.get("photos", ()),
        "replace_photos": bool(photos) or data.get("replace_photos", False),
        "draft_id": data.get("draft_id", message.message_id), "duplicate_allowed": False,
    }
    if not await warn_duplicate(message, state, store, settings, draft):
        await show_draft(message, state, store, settings, moderator, draft)


async def warn_duplicate(message: Message, state: FSMContext, store: HomeworkStore, settings: Settings, draft: dict) -> bool:
    if "subject_id" not in draft or draft.get("duplicate_allowed"):
        return False
    subject_id = draft["subject_id"]
    duplicate_id = store.duplicate(subject_id, draft["text"], settings.today())
    if duplicate_id is None:
        return False
    source_id = draft["draft_id"]
    await state.set_data(draft)
    await state.set_state(Flow.duplicate)
    await message.answer(f"По этому предмету уже есть задание №{duplicate_id} с таким же текстом.", reply_markup=keyboard([
        [button(f"Посмотреть №{duplicate_id}", TaskButton(action="show", task_id=duplicate_id, scope=subject_id))],
        [button("Продолжить с дублем", DuplicateButton(source_id=source_id, add=True)),
         button("Отмена", DuplicateButton(source_id=source_id, add=False))],
    ]))
    return True


@router.callback_query(DuplicateButton.filter())
async def resolve_duplicate(
    query: CallbackQuery, callback_data: DuplicateButton, panel: Message, state: FSMContext,
    store: HomeworkStore, settings: Settings, moderator: HomeworkModerator,
) -> None:
    data = await state.get_data()
    if await state.get_state() != Flow.duplicate or data.get("draft_id") != callback_data.source_id:
        await query.answer("Это подтверждение устарело.", show_alert=True)
        return
    await query.answer()
    if callback_data.add:
        await show_draft(panel, state, store, settings, moderator, {**data, "duplicate_allowed": True})
    else:
        await state.clear()
        await panel.answer("Задание не добавлено.", reply_markup=MENU)


async def show_draft(
    message: Message, state: FSMContext, store: HomeworkStore, settings: Settings, moderator: HomeworkModerator,
    draft: dict,
) -> None:
    if "view" in draft:
        task = store.task(draft["view"]["task_id"])
        subject = task.subject if task else None
    else:
        subject = store.subject(draft["subject_id"])
    if subject is None:
        await state.clear()
        await message.answer("Предмет или задание больше недоступны.", reply_markup=MENU)
        return
    if "due_on" not in draft:
        suggested = CalendarStore(store).next_lesson(settings.schedule, subject, settings.today())
        draft = {**draft, "due_on": suggested.isoformat() if suggested else None, "suggested": bool(suggested)}
    await state.set_data(draft)
    await state.set_state(Flow.preview)

    subject = shorten(subject, width=70, placeholder="…")
    text = redact_legacy(settings.format_rules.render(draft["text"], draft["formatted"])) or "Задание на фото"
    clipped = len(text) > TEXT_CHUNK
    if clipped:
        text = text[:TEXT_CHUNK].rstrip() + "…"
    due = f"Срок: {format_date(draft['due_on'])}" if draft["due_on"] else "Без срока"
    if draft.get("suggested"):
        due += " · к следующему уроку"
    photos = draft["photos"]
    draft_id = draft["draft_id"]
    rows = [[button("Опубликовать" if "view" not in draft else "Сохранить правки", DraftButton(action="publish", draft_id=draft_id))],
            [button("Изменить черновик", DraftButton(action="edit", draft_id=draft_id)),
             button("Изменить срок", DraftButton(action="deadline", draft_id=draft_id))]]
    if clipped:
        rows.append([button("Весь текст", DraftButton(action="full", draft_id=draft_id))])
    if photos:
        media = [button(f"Фото ({len(photos)})", DraftButton(action="photos", draft_id=draft_id))]
        if moderator.available and not draft.get("ocr_used"):
            media.append(button("Распознать фото", DraftButton(action="ocr", draft_id=draft_id)))
        rows.append(media)
    rows.append([button("Отмена", DraftButton(action="cancel", draft_id=draft_id))])
    await message.answer(f"Предпросмотр · {subject}\n{due}\n\n{text}", reply_markup=keyboard(rows),
                         disable_web_page_preview=True)


@router.callback_query(DraftButton.filter())
async def draft_action(
    query: CallbackQuery, callback_data: DraftButton, panel: Message, state: FSMContext,
    store: HomeworkStore, settings: Settings, moderator: HomeworkModerator,
) -> None:
    data = await state.get_data()
    if await state.get_state() != Flow.preview or data.get("draft_id") != callback_data.draft_id:
        await query.answer("Этот черновик больше не активен.", show_alert=True)
        return
    action = callback_data.action
    await query.answer()
    if action == "cancel":
        await state.clear()
        await panel.answer("Черновик отменён.", reply_markup=MENU)
    elif action == "edit":
        await state.set_data({**data, "input_id": query.id})
        await state.set_state(Flow.content)
        await panel.answer(SUBMISSION_PROMPT, reply_markup=INPUT)
    elif action == "deadline":
        await state.set_state(Flow.preview_deadline)
        await panel.answer("Введи дату ДД.ММ.ГГГГ, «сегодня» или «завтра». Знак «-» уберёт срок.", reply_markup=INPUT)
    elif action == "photos":
        try:
            await send_photos(panel, data["photos"], "Фото черновика")
        except TelegramAPIError:
            await panel.answer("Не удалось открыть фото. Можно загрузить их заново.")
    elif action == "full":
        await send_long_text(panel, redact_legacy(settings.format_rules.render(data["text"], data["formatted"])))
    elif action == "ocr":
        if moderator.available and data["photos"] and not data.get("ocr_used"):
            await panel.answer(
                "При подтверждении фото черновика будет отправлено в Pollinations для распознавания.",
                reply_markup=keyboard([[button("Распознать", DraftButton(action="ocr_confirm", draft_id=callback_data.draft_id))]]),
            )
    elif action == "ocr_confirm":
        await recognize_draft(panel, query.from_user.id, state, store, settings, moderator, data)
    elif action == "publish":
        due_on = date.fromisoformat(data["due_on"]) if data.get("due_on") else None
        if due_on and due_on < settings.today() and ("view" not in data or data.get("update_due")):
            await panel.answer("Срок уже прошёл. Измени его в черновике перед публикацией.")
        elif not await warn_duplicate(panel, state, store, settings, data):
            await commit_submission(panel, query.from_user.id, state, store, settings, data, due_on)


async def recognize_draft(
    panel: Message, user_id: int, state: FSMContext, store: HomeworkStore, settings: Settings,
    moderator: HomeworkModerator, data: dict,
) -> None:
    if not moderator.available or not data["photos"] or data.get("ocr_used"):
        await panel.answer("Распознавание сейчас недоступно.")
        return
    try:
        async with MEDIA_LOCK:
            images = await read_media(panel.bot, data["photos"])
            recognized = await moderator.recognize(images)
    except (ValueError, TelegramAPIError, TimeoutError, OSError):
        await panel.answer("Не удалось подготовить фото для распознавания. Попробуй меньше файлов или введи текст вручную.")
        return
    if not recognized:
        await panel.answer("Не удалось распознать текст. Черновик сохранён, текст можно ввести вручную.")
        return
    draft_text = "\n\n".join(dict.fromkeys(filter(None, (data["text"], recognized))))
    await panel.answer("Проверь распознанные номера, страницы и формулы перед публикацией.")
    await review_submission(panel, user_id, state, store, settings, moderator, {**data, "ocr_used": True}, draft_text, ())


@router.message(Flow.preview_deadline, F.text)
async def draft_deadline(
    message: Message, state: FSMContext, store: HomeworkStore, settings: Settings, moderator: HomeworkModerator,
) -> None:
    try:
        due = parse_deadline(message.text.strip(), settings.today())
    except ValueError:
        await message.answer("Укажи сегодняшнюю или будущую дату в формате ДД.ММ.ГГГГ. Знак «-» уберёт срок.")
        return
    data = await state.get_data()
    await show_draft(message, state, store, settings, moderator, {
        **data, "due_on": due.isoformat() if due else None, "suggested": False, "update_due": True,
    })


async def commit_submission(
    message: Message, user_id: int, state: FSMContext, store: HomeworkStore, settings: Settings,
    data: dict, due_on: date | None,
) -> None:
    text, photos, formatted = data["text"], data["photos"], data["formatted"]
    photo_id = photos[0] if photos else None
    extra_photos = tuple(photos[1:])
    today = settings.today()
    if "view" in data:
        view = TaskButton.model_validate(data["view"])
        is_admin = user_id in settings.admin_ids
        if not store.edit_content(
            view.task_id, user_id, is_admin, text, photo_id if data.get("replace_photos") else None,
            extra_photos=extra_photos, formatted_text=formatted, due_on=due_on, update_due=data.get("update_due", False),
        ):
            await state.clear()
            await message.answer("Задание больше недоступно для редактирования.", reply_markup=MENU)
            return
        confirmation = "Задание обновлено."
    else:
        subject_id = data["subject_id"]
        task_id = store.add_task(
            subject_id, user_id, text, photo_id, today, extra_photos=extra_photos, formatted_text=formatted, due_on=due_on,
        )
        view = TaskButton(action="show", task_id=task_id, scope=subject_id)
        confirmation = f"Задание №{task_id} добавлено."
    await state.clear()
    await message.answer(confirmation, reply_markup=MENU)
    task = store.task(view.task_id)
    if task:
        card, markup = task_view(
            task, view, manageable=True, today=today, rules=settings.format_rules, done=bool(store.completed(user_id, task.id)),
        )
        await message.answer(card, reply_markup=markup, disable_web_page_preview=True)


@router.message(Flow.deadline, F.text)
async def save_deadline(message: Message, state: FSMContext, store: HomeworkStore, settings: Settings) -> None:
    today = settings.today()
    try:
        deadline = parse_deadline(message.text.strip(), today)
    except ValueError:
        await message.answer("Укажи сегодняшнюю или будущую дату в формате ДД.ММ.ГГГГ. Знак «-» уберёт срок.")
        return
    user_id = message.from_user.id
    is_admin = user_id in settings.admin_ids
    view = TaskButton.model_validate((await state.get_data())["view"])
    changed = store.name(user_id) is not None and store.set_due(view.task_id, user_id, is_admin, deadline)
    await state.clear()
    if not changed:
        await message.answer("Задание больше недоступно для редактирования.", reply_markup=MENU)
        return
    await message.answer(f"Срок сохранён: {format_date(deadline.isoformat())}." if deadline else "Срок убран.", reply_markup=MENU)
    task = store.task(view.task_id)
    if task:
        card, markup = task_view(
            task, view, manageable=True, today=today, rules=settings.format_rules, done=bool(store.completed(user_id, task.id)),
        )
        await message.answer(card, reply_markup=markup, disable_web_page_preview=True)


@class_router.message(Command("chatid"), F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def group_chat_id(message: Message, settings: Settings) -> None:
    if message.from_user and message.from_user.id in settings.admin_ids:
        await message.reply(f"ID чата для CLASS_CHAT_ID: {message.chat.id}")


async def send_subject_to_group(message: Message, subject: str, store: HomeworkStore, settings: Settings) -> None:
    if not settings.class_chat_id or message.chat.id != settings.class_chat_id:
        return
    name = " ".join(subject.split()).casefold()
    found = next(((key, label) for key, label in store.subjects() if label.casefold() == name), None)
    if found is None:
        await message.reply("Укажи название предмета, например «Алгебра» или «Русский язык».")
        return
    subject_id, title = found
    tasks, _, pages = store.tasks(
        subject_id=subject_id, author_id=None, archived=False, today=settings.today(), page=0, page_size=12,
    )
    lines = [f"📚 {title} · актуальные задания"]
    for task in tasks:
        text = shorten(display_text(task, settings.format_rules), width=112, placeholder="…") or "Фото в боте"
        due = f" · до {format_date(task.due_on)}" if task.due_on else ""
        lines.append(f"• №{task.id} · {text}{due}")
    if not tasks:
        lines.append("Актуальных заданий пока нет.")
    if pages > 1:
        lines.append("Остальные задания есть в боте.")
    username = (await message.bot.me()).username
    link = keyboard([[InlineKeyboardButton(text="Открыть бота", url=f"https://t.me/{username}")]]) if username else None
    await message.reply("\n\n".join(lines), reply_markup=link, disable_web_page_preview=True)


@class_router.message(Command("dz"), F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def group_subject_command(message: Message, command: CommandObject, store: HomeworkStore, settings: Settings) -> None:
    await send_subject_to_group(message, command.args or "", store, settings)


@class_router.message(F.text.startswith("@"), F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def group_subject_mention(message: Message, store: HomeworkStore, settings: Settings) -> None:
    if message.chat.id != settings.class_chat_id:
        return
    username = (await message.bot.me()).username
    mention, _, subject = message.text.strip().partition(" ")
    if username and mention.casefold() == f"@{username}".casefold():
        await send_subject_to_group(message, subject, store, settings)


@router.callback_query(PublicationButton.filter())
async def confirm_class_publication(
    query: CallbackQuery, callback_data: PublicationButton, panel: Message, state: FSMContext,
    store: HomeworkStore, settings: Settings,
) -> None:
    if query.from_user.id not in settings.admin_ids or not settings.class_chat_id:
        await query.answer("Публикация недоступна.", show_alert=True)
        return
    data = await state.get_data()
    if await state.get_state() != Flow.publish or data.get("source_id") != callback_data.source_id:
        await query.answer("Этот предпросмотр устарел. Открой /publish снова.", show_alert=True)
        return
    due = settings.today() + timedelta(days=1)
    if data["due_on"] != due.isoformat():
        await state.clear()
        await query.answer("Дата изменилась. Открой /publish снова.", show_alert=True)
        return
    await query.answer()
    async with publication_lock:
        tasks = store.tasks_due_on(due)
        text = class_digest(tasks, len(tasks), due, settings.format_rules)
        if not tasks or text != data["text"]:
            await state.clear()
            await panel.answer("Список успел измениться. Открой /publish снова и проверь новый вариант.", reply_markup=MENU)
            return
        chat_id = settings.class_chat_id
        previous = store.publication(chat_id, due)
        try:
            if previous is not None:
                try:
                    await panel.bot.edit_message_text(text, chat_id=chat_id, message_id=previous, disable_web_page_preview=True)
                except TelegramBadRequest as error:
                    if "message to edit not found" in error.message:
                        previous = None
                    elif "message is not modified" not in error.message:
                        raise
            if previous is None:
                posted = await panel.bot.send_message(chat_id, text, disable_web_page_preview=True)
                store.save_publication(chat_id, due, posted.message_id)
        except TelegramAPIError:
            await panel.answer("Не удалось отправить список. Проверь ID чата и право бота отправлять сообщения.")
            return
        await state.clear()
    await panel.answer("Список опубликован в чате класса.", reply_markup=MENU)


@router.message()
async def fallback(message: Message, state: FSMContext, store: HomeworkStore, settings: Settings) -> None:
    current = await state.get_state()
    if current == Flow.content:
        await message.answer(SUBMISSION_PROMPT)
    elif current == Flow.duplicate:
        await message.answer("Подтверди добавление дубликата кнопкой или используй /cancel.")
    elif current in (Flow.preview, Flow.publish):
        await message.answer("Используй кнопки под предпросмотром. Выйти можно через /cancel.")
    elif current:
        await message.answer("На этом шаге нужен текст. Выйти можно через /cancel.")
    elif store.name(message.from_user.id) is None:
        await registration(message, state, settings)
    else:
        await message.answer("Выбери действие в меню.", reply_markup=MENU)


@router.callback_query()
async def stale_button(query: CallbackQuery) -> None:
    await query.answer("Кнопка устарела. Открой меню через /start.", show_alert=True)


@router.error()
async def report_error(event: ErrorEvent) -> None:
    logger.error("Ошибка обработки Telegram-обновления %s", event.update.update_id, exc_info=event.exception)
    callback = event.update.callback_query
    message = event.update.message or (callback.message if callback else None)
    if isinstance(message, Message) and message.chat.type == ChatType.PRIVATE:
        await message.answer("Не удалось завершить действие. Открой список заданий, чтобы проверить результат.")


async def set_commands(bot: Bot) -> None:
    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Открыть меню"),
            BotCommand(command="cancel", description="Отменить действие"),
            BotCommand(command="id", description="Показать свой Telegram ID"),
            BotCommand(command="schedule", description="Показать расписание уроков"),
            BotCommand(command="publish", description="Опубликовать ДЗ в чат класса (администратор)"),
        ])
    except TelegramAPIError:
        logger.warning("Telegram не принял обновление списка команд.")


async def main() -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Задай TELEGRAM_BOT_TOKEN в переменных окружения.")
    settings = Settings.from_env()
    store = HomeworkStore(settings.db_path, settings.legacy_path)
    isolation = SimpleEventIsolation()
    albums = AlbumBuffer(isolation)
    dispatcher = Dispatcher(events_isolation=isolation)
    dispatcher.include_router(router)
    dispatcher.include_router(class_router)
    dispatcher.startup.register(set_commands)
    async with Bot(token) as bot, ClientSession() as session:
        moderator = HomeworkModerator(os.environ.get("POLLINATIONS_API_KEY", "").strip(), session)
        try:
            await bot.me()
        except TelegramUnauthorizedError:
            raise SystemExit("Telegram отклонил TELEGRAM_BOT_TOKEN. Обнови секрет и запусти бота снова.") from None
        reminders = asyncio.create_task(reminder_loop(bot, store, settings.timezone, settings.format_rules))
        try:
            await dispatcher.start_polling(
                bot, store=store, settings=settings, moderator=moderator, albums=albums, close_bot_session=False,
                tasks_concurrency_limit=8,
            )
        finally:
            reminders.cancel()
            with suppress(asyncio.CancelledError):
                await reminders
            await albums.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    asyncio.run(main())
