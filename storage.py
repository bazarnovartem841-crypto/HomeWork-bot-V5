import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from unicodedata import normalize

from calendar_store import CALENDAR_SCHEMA


SUBJECTS = (
    "Алгебра", "Геометрия", "Физика", "Химия", "Русский язык", "Литература",
    "История", "Обществознание", "Биология", "География", "Информатика", "Английский язык",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subjects (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id INTEGER NOT NULL REFERENCES subjects(id),
    author_id INTEGER REFERENCES users(id),
    author_name TEXT NOT NULL,
    text TEXT NOT NULL,
    photo_id TEXT,
    extra_photos TEXT NOT NULL DEFAULT '[]',
    formatted_text TEXT,
    created_on TEXT,
    due_on TEXT,
    archived INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS tasks_by_subject ON tasks(subject_id, id);
CREATE INDEX IF NOT EXISTS tasks_by_author ON tasks(author_id, id);
CREATE TABLE IF NOT EXISTS migrations (name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS completed_tasks (
    user_id INTEGER NOT NULL REFERENCES users(id),
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, task_id)
);
CREATE TABLE IF NOT EXISTS reminder_subscriptions (
    user_id INTEGER PRIMARY KEY REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS reminder_deliveries (
    user_id INTEGER NOT NULL REFERENCES users(id),
    due_on TEXT NOT NULL,
    PRIMARY KEY (user_id, due_on)
);
CREATE TABLE IF NOT EXISTS latest_searches (
    user_id INTEGER PRIMARY KEY REFERENCES users(id),
    query TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_reports (
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    reporter_id INTEGER NOT NULL REFERENCES users(id),
    note TEXT NOT NULL,
    PRIMARY KEY (task_id, reporter_id)
);
CREATE TABLE IF NOT EXISTS class_publications (
    chat_id INTEGER NOT NULL,
    due_on TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    PRIMARY KEY (chat_id, due_on)
);
"""

TASK_TABLES = """
FROM tasks JOIN subjects ON subjects.id = tasks.subject_id
LEFT JOIN users ON users.id = tasks.author_id
"""
TASK_QUERY = """
SELECT tasks.*, subjects.name AS subject, COALESCE(users.name, tasks.author_name) AS author
""" + TASK_TABLES


@dataclass(frozen=True)
class Task:
    id: int
    subject_id: int
    subject: str
    author_id: int | None
    author: str
    text: str
    photo_id: str | None
    created_on: str | None
    due_on: str | None
    archived: int
    formatted_text: str | None
    extra_photos: tuple[str, ...]

    @property
    def photos(self) -> tuple[str, ...]:
        return (self.photo_id, *self.extra_photos) if self.photo_id else ()

    def is_overdue(self, today: date) -> bool:
        return self.due_on is not None and self.due_on < today.isoformat()

    def is_archived(self, today: date) -> bool:
        return bool(self.archived) or self.is_overdue(today)

    def can_manage(self, user_id: int, is_admin: bool) -> bool:
        return is_admin or self.author_id == user_id


class HomeworkStore:
    def __init__(self, path: Path, legacy_path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript(SCHEMA + CALENDAR_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
            if "formatted_text" not in columns:
                db.execute("ALTER TABLE tasks ADD COLUMN formatted_text TEXT")
            if "extra_photos" not in columns:
                db.execute("ALTER TABLE tasks ADD COLUMN extra_photos TEXT NOT NULL DEFAULT '[]'")
            db.executemany("INSERT OR IGNORE INTO subjects(name) VALUES (?)", ((name,) for name in SUBJECTS))
        if legacy_path.is_file():
            self.import_legacy(legacy_path)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        db.create_function("fold", 1, self.fold, deterministic=True)
        try:
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                yield db
        finally:
            db.close()

    def import_legacy(self, path: Path) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM migrations WHERE name = 'legacy_json'").fetchone():
                return

            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
                for user_id, name in data.get("users", {}).items():
                    db.execute("INSERT OR IGNORE INTO users VALUES (?, ?)", (int(user_id), name))
                for subject, items in data.get("homework", {}).items():
                    db.execute("INSERT OR IGNORE INTO subjects(name) VALUES (?)", (subject,))
                    subject_id = db.execute("SELECT id FROM subjects WHERE name = ?", (subject,)).fetchone()[0]
                    db.executemany(
                        "INSERT INTO tasks(subject_id, author_name, text, photo_id) VALUES (?, ?, ?, ?)",
                        ((subject_id, item["author"], item["text"], item.get("file_id")) for item in items),
                    )
            except (OSError, ValueError, TypeError, AttributeError, KeyError, sqlite3.IntegrityError) as error:
                raise RuntimeError(f"Не удалось импортировать старую базу {path}.") from error
            db.execute("INSERT INTO migrations VALUES ('legacy_json')")

    def name(self, user_id: int) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT name FROM users WHERE id = ?", (user_id,)).fetchone()
            return row["name"] if row else None

    def save_name(self, user_id: int, name: str) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO users VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET name = excluded.name",
                (user_id, name),
            )

    def subjects(self) -> list[tuple[int, str]]:
        with self.connect() as db:
            return [tuple(row) for row in db.execute("SELECT id, name FROM subjects ORDER BY id")]

    def subject(self, subject_id: int) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT name FROM subjects WHERE id = ?", (subject_id,)).fetchone()
            return row["name"] if row else None

    def task(self, task_id: int) -> Task | None:
        with self.connect() as db:
            row = db.execute(TASK_QUERY + " WHERE tasks.id = ?", (task_id,)).fetchone()
            return self.to_task(row) if row else None

    def tasks(
        self, *, subject_id: int | None, author_id: int | None, archived: bool,
        today: date, page: int, page_size: int,
        due_range: tuple[date, date] | None = None, undated: bool = False, pending_for: int | None = None,
    ) -> tuple[list[Task], int, int]:
        conditions = """
        WHERE (? IS NULL OR subject_id = ?)
          AND (? IS NULL OR author_id = ?)
          AND (tasks.archived = 1 OR COALESCE(due_on < ?, 0)) = ?
          AND (? IS NULL OR due_on BETWEEN ? AND ?)
          AND (NOT ? OR due_on IS NULL)
          AND (? IS NULL OR NOT EXISTS (
              SELECT 1 FROM completed_tasks WHERE completed_tasks.task_id = tasks.id AND user_id = ?
          ))
        """
        first, last = (day.isoformat() for day in due_range) if due_range else (None, None)
        params = (subject_id, subject_id, author_id, author_id, today.isoformat(), archived,
                  first, first, last, undated, pending_for, pending_for)
        order = "tasks.id DESC" if archived else "due_on IS NULL, due_on, tasks.id DESC"
        with self.connect() as db:
            db.execute("BEGIN")
            count = db.execute("SELECT COUNT(*) FROM tasks " + conditions, params).fetchone()[0]
            pages = max(1, (count + page_size - 1) // page_size)
            page = min(max(page, 0), pages - 1)
            rows = db.execute(
                TASK_QUERY + conditions + f" ORDER BY {order} LIMIT ? OFFSET ?",
                (*params, page_size, page * page_size),
            )
            return [self.to_task(row) for row in rows], page, pages

    def add_task(
        self, subject_id: int, user_id: int, text: str, photo_id: str | None, today: date,
        *, extra_photos: tuple[str, ...] = (), formatted_text: str | None = None, due_on: date | None = None,
    ) -> int:
        with self.connect() as db:
            row = db.execute(
                """
                INSERT INTO tasks(subject_id, author_id, author_name, text, photo_id, created_on, extra_photos, formatted_text, due_on)
                SELECT ?, id, name, ?, ?, ?, ?, ?, ? FROM users WHERE id = ?
                """,
                (subject_id, text, photo_id, today.isoformat(), json.dumps(extra_photos), formatted_text,
                 due_on.isoformat() if due_on else None, user_id),
            )
            if not row.rowcount:
                raise LookupError("Невозможно создать задание без регистрации.")
            return row.lastrowid

    def assigned_between(self, start: date, end: date) -> list[Task]:
        with self.connect() as db:
            rows = db.execute(
                TASK_QUERY + " WHERE created_on BETWEEN ? AND ? ORDER BY created_on, tasks.id",
                (start.isoformat(), end.isoformat()),
            )
            return [self.to_task(row) for row in rows]

    def edit_content(
        self, task_id: int, user_id: int, is_admin: bool, text: str, photo_id: str | None,
        *, extra_photos: tuple[str, ...] = (), formatted_text: str | None = None,
        due_on: date | None = None, update_due: bool = False,
    ) -> bool:
        return self.change(
            """UPDATE tasks SET text = ?, formatted_text = ?,
               extra_photos = CASE WHEN ? IS NULL THEN extra_photos ELSE ? END,
               photo_id = COALESCE(?, photo_id), due_on = CASE WHEN ? THEN ? ELSE due_on END""",
            (text, formatted_text, photo_id, json.dumps(extra_photos), photo_id,
             update_due, due_on.isoformat() if due_on else None), task_id, user_id, is_admin,
        )

    def set_due(self, task_id: int, user_id: int, is_admin: bool, due_on: date | None) -> bool:
        return self.change(
            "UPDATE tasks SET due_on = ?", (due_on.isoformat() if due_on else None,), task_id, user_id, is_admin,
        )

    def set_archived(self, task_id: int, user_id: int, is_admin: bool, archived: bool) -> bool:
        return self.change("UPDATE tasks SET archived = ?", (archived,), task_id, user_id, is_admin)

    def delete_task(self, task_id: int, user_id: int, is_admin: bool) -> bool:
        return self.change("DELETE FROM tasks", (), task_id, user_id, is_admin)

    def duplicate(self, subject_id: int, text: str, today: date) -> int | None:
        key = self.duplicate_key(text)
        if not key:
            return None
        with self.connect() as db:
            rows = db.execute(
                """SELECT id, text FROM tasks WHERE subject_id = ? AND archived = 0
                   AND (due_on IS NULL OR due_on >= ?) ORDER BY id DESC""",
                (subject_id, today.isoformat()),
            )
            return next((row["id"] for row in rows if self.duplicate_key(row["text"]) == key), None)

    @staticmethod
    def duplicate_key(text: str) -> str:
        return " ".join(normalize("NFKC", text).casefold().split())

    def completed(self, user_id: int, task_id: int | None = None) -> set[int]:
        with self.connect() as db:
            return {row[0] for row in db.execute(
                "SELECT task_id FROM completed_tasks WHERE user_id = ? AND (? IS NULL OR task_id = ?)",
                (user_id, task_id, task_id),
            )}

    def set_completed(self, user_id: int, task_id: int, done: bool) -> None:
        with self.connect() as db:
            if done:
                db.execute(
                    """INSERT OR IGNORE INTO completed_tasks(user_id, task_id)
                       SELECT ?, id FROM tasks WHERE id = ?""", (user_id, task_id),
                )
            else:
                db.execute("DELETE FROM completed_tasks WHERE user_id = ? AND task_id = ?", (user_id, task_id))

    def subscribed(self, user_id: int) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM reminder_subscriptions WHERE user_id = ?", (user_id,)).fetchone() is not None

    def set_subscription(self, user_id: int, enable: bool) -> None:
        with self.connect() as db:
            if enable:
                db.execute("INSERT OR IGNORE INTO reminder_subscriptions(user_id) VALUES (?)", (user_id,))
            else:
                db.execute("DELETE FROM reminder_subscriptions WHERE user_id = ?", (user_id,))

    def reminder_users(self, due_on: date) -> list[int]:
        with self.connect() as db:
            return [row[0] for row in db.execute(
                """SELECT user_id FROM reminder_subscriptions
                   WHERE NOT EXISTS (SELECT 1 FROM reminder_deliveries AS deliveries
                   WHERE deliveries.user_id = reminder_subscriptions.user_id AND due_on = ?)""",
                (due_on.isoformat(),),
            )]

    def claim_reminder(self, user_id: int, due_on: date) -> bool:
        with self.connect() as db:
            return bool(db.execute(
                """INSERT OR IGNORE INTO reminder_deliveries(user_id, due_on)
                   SELECT user_id, ? FROM reminder_subscriptions WHERE user_id = ?""",
                (due_on.isoformat(), user_id),
            ).rowcount)

    def release_reminder(self, user_id: int, due_on: date) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM reminder_deliveries WHERE user_id = ? AND due_on = ?", (user_id, due_on.isoformat()))

    @staticmethod
    def fold(text: str) -> str:
        return text.casefold().replace("ё", "е")

    def set_search_query(self, user_id: int, query: str) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO latest_searches VALUES (?, ?) ON CONFLICT(user_id) DO UPDATE SET query = excluded.query",
                (user_id, query),
            )

    def search_query(self, user_id: int) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT query FROM latest_searches WHERE user_id = ?", (user_id,)).fetchone()
            return row[0] if row else None

    def search(self, query: str, *, page: int, page_size: int) -> tuple[list[Task], int, int]:
        if match := re.fullmatch(r"[№#]\s*(\d{1,12})", query.strip()):
            task = self.task(int(match[1]))
            return [task] if task else [], 0, 1
        terms = list(dict.fromkeys(re.findall(r"[^\W_]+", self.fold(query))))[:12]
        if not terms:
            return [], 0, 1
        joined = ("fold(subjects.name || ' ' || tasks.id || ' ' || tasks.text || ' ' || "
                  "COALESCE(tasks.formatted_text, '') || ' ' || COALESCE(users.name, tasks.author_name))")
        conditions = " WHERE " + " AND ".join(f"instr({joined}, ?) > 0" for _ in terms)
        with self.connect() as db:
            db.execute("BEGIN")
            count = db.execute("SELECT COUNT(*) " + TASK_TABLES + conditions, terms).fetchone()[0]
            pages = max(1, (count + page_size - 1) // page_size)
            page = min(max(page, 0), pages - 1)
            rows = db.execute(
                TASK_QUERY + conditions + " ORDER BY tasks.id DESC LIMIT ? OFFSET ?", (*terms, page_size, page * page_size),
            )
            return [self.to_task(row) for row in rows], page, pages

    def add_report(self, task_id: int, reporter_id: int, note: str) -> bool:
        with self.connect() as db:
            return bool(db.execute(
                """INSERT OR IGNORE INTO task_reports(task_id, reporter_id, note)
                   SELECT id, ?, ? FROM tasks WHERE id = ? AND (author_id IS NULL OR author_id != ?)""",
                (reporter_id, note, task_id, reporter_id),
            ).rowcount)

    def reports(self, task_id: int) -> list[str]:
        with self.connect() as db:
            return [row[0] for row in db.execute(
                "SELECT note FROM task_reports WHERE task_id = ? ORDER BY rowid DESC LIMIT 4", (task_id,),
            )]

    def publication(self, chat_id: int, due: date) -> int | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT message_id FROM class_publications WHERE chat_id = ? AND due_on = ?", (chat_id, due.isoformat()),
            ).fetchone()
            return row[0] if row else None

    def tasks_due_on(self, day: date) -> list[Task]:
        with self.connect() as db:
            rows = db.execute(
                TASK_QUERY + " WHERE tasks.archived = 0 AND due_on = ? ORDER BY tasks.subject_id, tasks.id",
                (day.isoformat(),),
            )
            return [self.to_task(row) for row in rows]

    def save_publication(self, chat_id: int, due: date, message_id: int) -> None:
        with self.connect() as db:
            db.execute(
                """INSERT INTO class_publications VALUES (?, ?, ?)
                   ON CONFLICT(chat_id, due_on) DO UPDATE SET message_id = excluded.message_id""",
                (chat_id, due.isoformat(), message_id),
            )

    def change(self, statement: str, params: tuple, task_id: int, user_id: int, is_admin: bool) -> bool:
        with self.connect() as db:
            row = db.execute(
                statement + " WHERE id = ? AND (author_id = ? OR ?)",
                (*params, task_id, user_id, is_admin),
            )
            return bool(row.rowcount)

    @staticmethod
    def to_task(row: sqlite3.Row) -> Task:
        return Task(
            id=row["id"], subject_id=row["subject_id"], subject=row["subject"], author_id=row["author_id"],
            author=row["author"], text=row["text"], photo_id=row["photo_id"], created_on=row["created_on"],
            due_on=row["due_on"], archived=row["archived"], formatted_text=row["formatted_text"],
            extra_photos=tuple(json.loads(row["extra_photos"])),
        )
