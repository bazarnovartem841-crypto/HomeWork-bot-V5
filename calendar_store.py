from datetime import date, timedelta


CALENDAR_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_changes (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL,
    subject_id INTEGER NOT NULL,
    at INTEGER NOT NULL DEFAULT (unixepoch()),
    before_text TEXT NOT NULL,
    after_text TEXT NOT NULL,
    before_due TEXT,
    after_due TEXT
);
CREATE INDEX IF NOT EXISTS task_changes_at ON task_changes(at);
CREATE TRIGGER IF NOT EXISTS log_task_change AFTER UPDATE OF text, due_on ON tasks
WHEN old.text IS NOT new.text OR old.due_on IS NOT new.due_on
BEGIN
    INSERT INTO task_changes(task_id, subject_id, before_text, after_text, before_due, after_due)
    VALUES (new.id, new.subject_id, old.text, new.text, old.due_on, new.due_on);
END;
CREATE TABLE IF NOT EXISTS lesson_moves (
    subject_id INTEGER REFERENCES subjects(id),
    old_day TEXT NOT NULL,
    new_day TEXT NOT NULL,
    PRIMARY KEY (subject_id, old_day)
);
CREATE TABLE IF NOT EXISTS calendar_items (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    due TEXT NOT NULL,
    created_on TEXT NOT NULL,
    parent_id INTEGER REFERENCES calendar_items(id) ON DELETE CASCADE,
    author_id INTEGER REFERENCES users(id)
);
"""

ASSESSMENT_KINDS = ("Проверочная", "Контрольная")


class CalendarStore:
    def __init__(self, base):
        self.base = base

    def assessments(self, start: date, end: date | None = None, *, announced: bool = False):
        field = "created_on" if announced else "due"
        with self.base.connect() as db:
            return db.execute(
                f"""SELECT id, kind, title, due, created_on FROM calendar_items
                    WHERE kind IN (?, ?) AND {field} BETWEEN ? AND ?
                    ORDER BY {field}, due, id""",
                (*ASSESSMENT_KINDS, start.isoformat(), (end or date.max).isoformat()),
            ).fetchall()

    def add_assessment(self, kind: str, title: str, due: date, today: date, user_id: int) -> None:
        if kind not in ASSESSMENT_KINDS:
            raise ValueError("Неизвестный тип работы.")
        with self.base.connect() as db:
            db.execute(
                "INSERT INTO calendar_items(kind, title, due, created_on, author_id) VALUES (?,?,?,?,?)",
                (kind, title, due.isoformat(), today.isoformat(), user_id),
            )

    def changes_between(self, start: int, end: int):
        with self.base.connect() as db:
            return db.execute(
                """SELECT c.*, s.name AS subject FROM task_changes c
                   JOIN tasks t ON t.id=c.task_id JOIN subjects s ON s.id=c.subject_id
                   WHERE at >= ? AND at < ? ORDER BY c.at, c.id""", (start, end),
            ).fetchall()

    def lessons(self, schedule, day: date):
        planned = {name.casefold(): name for name in schedule.days[day.weekday()]}
        key = day.isoformat()
        with self.base.connect() as db:
            moves = db.execute(
                """SELECT m.old_day, m.new_day, s.name FROM lesson_moves m
                   JOIN subjects s ON s.id=m.subject_id WHERE old_day=? OR new_day=?""", (key, key),
            ).fetchall()
        moved_out = {move["name"].casefold() for move in moves if move["old_day"] == key}
        for name in moved_out:
            planned.pop(name, None)
        for move in moves:
            name = move["name"].casefold()
            if move["new_day"] == key and name not in moved_out:
                planned.setdefault(name, move["name"])
        return tuple(planned.values())

    def next_lesson(self, schedule, subject: str, today: date) -> date | None:
        normalized = subject.casefold()
        for offset in range(1, 15):
            day = today + timedelta(days=offset)
            if any(name.casefold() == normalized for name in self.lessons(schedule, day)):
                return day
        return None
