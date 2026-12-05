import json
import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from textwrap import shorten

from delivery import display_text
from moderation import FormatRules
from storage import Task


logger = logging.getLogger(__name__)
WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
DAY_NAMES = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")
SPOKEN_WEEKDAYS = (
    "понедельник|понедельнику|понедельника", "вторник|вторнику|вторника", "среда|среду|среде|среды",
    "четверг|четвергу|четверга", "пятница|пятницу|пятнице|пятницы", "суббота|субботу|субботе|субботы",
    "воскресенье|воскресенью|воскресенья",
)


def spoken_deadline(text: str, today: date) -> date | None:
    if match := re.search(r"\b(?:к|до|на)\s+(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?(?![\d.])", text, re.I):
        day, month, year = match.groups()
        try:
            found = date(int(year or today.year), int(month), int(day))
            if not year and found < today:
                found = found.replace(year=today.year + 1)
            return found if found >= today else None
        except ValueError:
            return None
    if match := re.search(r"\b(сегодня|завтра|послезавтра)\b", text, re.I):
        return today + timedelta(days={"сегодня": 0, "завтра": 1, "послезавтра": 2}[match[0].casefold()])
    for index, variants in enumerate(SPOKEN_WEEKDAYS):
        if re.search(rf"\b(?:на|к|до|в)\s+(?:{variants})\b", text, re.I):
            return today + timedelta(days=(index - today.weekday()) % 7 or 7)
    return None


@dataclass(frozen=True)
class Schedule:
    days: tuple[tuple[str, ...], ...] = ((),) * 7

    @classmethod
    def load(cls, path: Path):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict) or set(data) - set(WEEKDAYS):
                raise ValueError("Разрешены ключи пн, вт, ср, чт, пт, сб и вс.")
            days = []
            for label in WEEKDAYS:
                subjects = data.get(label, [])
                if not isinstance(subjects, list) or not all(isinstance(s, str) and s.strip() for s in subjects):
                    raise ValueError(f"{label}: ожидается список названий предметов.")
                days.append(tuple(dict.fromkeys(subject.strip() for subject in subjects)))
            return cls(tuple(days))
        except FileNotFoundError:
            return cls()
        except (ValueError, OSError) as error:
            logger.warning("Не удалось загрузить %s: %s", path.name, error)
            return cls()

    def next_lesson(self, subject: str, today: date) -> date | None:
        normalized = subject.strip().casefold()
        for offset in range(1, 8):
            candidate = today + timedelta(days=offset)
            if any(name.casefold() == normalized for name in self.days[candidate.weekday()]):
                return candidate
        return None

    def summary(self) -> str:
        rows = [f"{label} · {', '.join(subjects)}" for label, subjects in zip(DAY_NAMES, self.days) if subjects]
        return "Расписание уроков\n\n" + "\n".join(rows) if rows else "Расписание ещё не заполнено."


def class_digest(tasks: list[Task], total: int, due: date, rules: FormatRules) -> str:
    lines = [f"📚 Домашние задания на {due.strftime('%d.%m.%Y')}"]
    used = len(lines[0].encode("utf-16-le")) // 2
    for task in tasks:
        subject = shorten(task.subject, width=48, placeholder="…")
        preview = shorten(display_text(task, rules) or "Фото в боте", width=125, placeholder="…")
        line = f"• {subject} · №{task.id} · {preview}"
        units = len(line.encode("utf-16-le")) // 2 + 2
        if used + units > 3700:
            break
        lines.append(line)
        used += units
    hidden = total - (len(lines) - 1)
    if hidden > 0:
        lines.append(f"Ещё заданий: {hidden}. Полный список по предметам в разделе «Посмотреть ДЗ».")
    return "\n\n".join(lines)
