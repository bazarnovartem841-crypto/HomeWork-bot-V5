import re
from datetime import date, datetime, time, timedelta
from textwrap import shorten

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from calendar_store import CalendarStore
from delivery import display_text
from moderation import redact_legacy
from school import DAY_NAMES


PAGE_SIZE = 6


class CalendarButton(CallbackData, prefix="assessment"):
    action: str = "show"
    page: int = 0


class CatchupButton(CallbackData, prefix="missed"):
    action: str = "show"
    start: int = 0
    end: int = 0
    page: int = 0


def button(label: str, data: CallbackData) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, callback_data=data.pack())


def day_label(day: date) -> str:
    return f"{DAY_NAMES[day.weekday()]} · {day:%d.%m.%Y}"


def read_day(text: str, today: date) -> date:
    word = text.strip().casefold()
    relative = {"вчера": -1, "сегодня": 0, "завтра": 1, "послезавтра": 2}
    if word in relative:
        return today + timedelta(days=relative[word])
    if re.fullmatch(r"\d{1,2}\.\d{1,2}", word):
        return datetime.strptime(f"{word}.{today.year}", "%d.%m.%Y").date()
    if re.fullmatch(r"\d{1,2}\.\d{1,2}\.\d{4}", word):
        return datetime.strptime(word, "%d.%m.%Y").date()
    return date.fromisoformat(word)


def read_period(text: str, today: date) -> tuple[date, date]:
    parts = re.split(r"\s+(?:-|–|—)\s+|\|", text)
    if not 1 <= len(parts) <= 2:
        raise ValueError
    start, end = read_day(parts[0], today), read_day(parts[-1], today)
    if end > today or not 0 <= (end - start).days <= 30:
        raise ValueError
    return start, end


def page_slice(items: list, page: int) -> tuple[list, int, int]:
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    return items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], page, pages


def page_buttons(data: CalendarButton | CatchupButton, page: int, pages: int) -> list:
    rows = []
    if page > 0:
        rows.append(button("‹ Назад", data.model_copy(update={"page": page - 1})))
    if page + 1 < pages:
        rows.append(button("Дальше ›", data.model_copy(update={"page": page + 1})))
    return rows


def calendar_view(store, settings, user_id: int, page: int = 0) -> tuple[str, InlineKeyboardMarkup | None]:
    items, page, pages = page_slice(CalendarStore(store).assessments(settings.today()), page)
    lines = ["Проверочные и контрольные"]
    for event in items:
        title = shorten(redact_legacy(event["title"]), width=126, placeholder="…")
        lines.append(f"{day_label(date.fromisoformat(event['due']))}\n{event['kind']} · {title}")
    if not items:
        lines.append("Пока ничего не запланировано.")
    rows = []
    if user_id in settings.admin_ids:
        rows.append([button("➕ Добавить работу", CalendarButton(action="add"))])
    elif not settings.admin_ids:
        lines.append("Для добавления работы укажи свой ID в TELEGRAM_ADMIN_IDS на хостинге. ID можно узнать командой /id.")
    else:
        lines.append("Добавляет администратор класса.")
    if pages > 1:
        lines.append(f"Страница {page + 1} из {pages}")
        rows.append(page_buttons(CalendarButton(), page, pages))
    return "\n\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def change_text(row) -> str:
    lines = [f"Правка · {row['subject']} · №{row['task_id']}"]
    if row["before_text"] != row["after_text"]:
        before = shorten(redact_legacy(row["before_text"]), width=90, placeholder="…") or "фото"
        after = shorten(redact_legacy(row["after_text"]), width=90, placeholder="…") or "фото"
        lines += [f"Было: {before}", f"Стало: {after}"]
    if row["before_due"] != row["after_due"]:
        dates = [date.fromisoformat(row[key]).strftime("%d.%m.%Y") if row[key] else "без срока"
                 for key in ("before_due", "after_due")]
        lines.append(f"Срок: {dates[0]} → {dates[1]}")
    return "\n".join(lines)


def catchup_view(store, settings, start: date, end: date, page: int, task_link) -> tuple[str, InlineKeyboardMarkup]:
    calendar = CalendarStore(store)
    start_at = int(datetime.combine(start, time.min, tzinfo=settings.timezone).timestamp())
    end_at = int(datetime.combine(end + timedelta(days=1), time.min, tzinfo=settings.timezone).timestamp())
    entries = []
    for task in store.assigned_between(start, end):
        preview = shorten(display_text(task, settings.format_rules), width=95, placeholder="…") or "Фото задания"
        photo = " · фото" if task.photos else ""
        subject = shorten(task.subject, width=48, placeholder="…")
        text = f"ДЗ · {subject} · №{task.id}{photo}\n{preview}"
        entries.append((date.fromisoformat(task.created_on), text, (task.id, task.subject_id)))
    for row in calendar.changes_between(start_at, end_at):
        day = datetime.fromtimestamp(row["at"], settings.timezone).date()
        entries.append((day, change_text(row), (row["task_id"], row["subject_id"])))
    for event in calendar.assessments(start, end, announced=True):
        title = shorten(redact_legacy(event["title"]), width=95, placeholder="…")
        text = f"Объявили · {event['kind']} · {title}\nДата работы: {date.fromisoformat(event['due']):%d.%m.%Y}"
        entries.append((date.fromisoformat(event["created_on"]), text, None))

    period = day_label(start) if start == end else f"{start:%d.%m.%Y} – {end:%d.%m.%Y}"
    lines = [f"Пропустил день\n{period}"]
    visible, page, pages = page_slice(sorted(entries, key=lambda entry: entry[0]), page)
    links = {}
    previous_day = None
    for day, text, target in visible:
        if start != end and day != previous_day:
            lines.append(day_label(day))
            previous_day = day
        lines.append(text)
        if target:
            links[target[0]] = InlineKeyboardButton(text=f"Открыть №{target[0]}", callback_data=task_link(*target))
    if not entries:
        lines.append("За этот период новых заданий, правок и объявлений нет.")
    rows = [[link] for link in links.values()]
    if pages > 1:
        lines.append(f"Страница {page + 1} из {pages}")
        rows.append(page_buttons(CatchupButton(start=start.toordinal(), end=end.toordinal()), page, pages))
    rows.append([button("Вчера", CatchupButton(action="yesterday")), button("Сегодня", CatchupButton(action="today"))])
    rows.append([button("Выбрать дату или период", CatchupButton(action="pick"))])
    return "\n\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)
