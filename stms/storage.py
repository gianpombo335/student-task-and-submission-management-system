"""SQLite storage and account helpers."""

import hashlib
import hmac
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('teacher', 'student')),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    csrf TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS classes (
    id INTEGER PRIMARY KEY,
    teacher_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    join_code TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS enrollments (
    class_id INTEGER NOT NULL REFERENCES classes(id),
    student_id INTEGER NOT NULL REFERENCES users(id),
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved')),
    created_at TEXT NOT NULL,
    PRIMARY KEY (class_id, student_id)
);
CREATE TABLE IF NOT EXISTS activities (
    id INTEGER PRIMARY KEY,
    class_id INTEGER NOT NULL REFERENCES classes(id),
    title TEXT NOT NULL,
    kind TEXT NOT NULL,
    instructions TEXT NOT NULL,
    deadline TEXT NOT NULL,
    max_score REAL NOT NULL CHECK (max_score > 0),
    target_mode TEXT NOT NULL CHECK (target_mode IN ('all', 'selected')),
    allow_resubmit INTEGER NOT NULL DEFAULT 0,
    deleted_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS activity_targets (
    activity_id INTEGER NOT NULL REFERENCES activities(id),
    student_id INTEGER NOT NULL REFERENCES users(id),
    PRIMARY KEY (activity_id, student_id)
);
CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY,
    activity_id INTEGER NOT NULL REFERENCES activities(id),
    student_id INTEGER NOT NULL REFERENCES users(id),
    answer TEXT NOT NULL DEFAULT '',
    file_path TEXT,
    original_filename TEXT,
    submitted_at TEXT NOT NULL,
    is_late INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS submissions_activity_student
    ON submissions(activity_id, student_id, id);
CREATE TABLE IF NOT EXISTS feedback (
    submission_id INTEGER PRIMARY KEY REFERENCES submissions(id),
    grade REAL,
    comments TEXT NOT NULL DEFAULT '',
    returned_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY,
    teacher_id INTEGER NOT NULL REFERENCES users(id),
    submission_id INTEGER NOT NULL REFERENCES submissions(id),
    is_read INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS notifications_teacher ON notifications(teacher_id, is_read);
CREATE TABLE IF NOT EXISTS announcements (
    id INTEGER PRIMARY KEY,
    class_id INTEGER NOT NULL REFERENCES classes(id),
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS announcements_class ON announcements(class_id, id);
CREATE TABLE IF NOT EXISTS class_resources (
    id INTEGER PRIMARY KEY,
    class_id INTEGER NOT NULL REFERENCES classes(id),
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    file_path TEXT NOT NULL,
    original_filename TEXT NOT NULL,
    created_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS class_resources_class ON class_resources(class_id, id);
"""


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def hash_password(password):
    salt = secrets.token_bytes(16)
    rounds = 390_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds)
    return f"pbkdf2_sha256${rounds}${salt.hex()}${digest.hex()}"


def verify_password(password, stored):
    try:
        algorithm, rounds, salt, digest = stored.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt), int(rounds)
        )
        return hmac.compare_digest(actual, bytes.fromhex(digest))
    except (ValueError, TypeError):
        return False


def validate_username(username):
    return 3 <= len(username) <= 40 and all(
        c.isascii() and (c.isalnum() or c in "._-") for c in username
    )


def validate_password(password):
    return 10 <= len(password) <= 200


class Storage:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.upload_dir = self.data_dir / "uploads"
        self.upload_dir.mkdir(exist_ok=True)
        self.db_path = self.data_dir / "stms.sqlite3"
        with closing(self.connect()) as db:
            with db:
                db.executescript(SCHEMA)

    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def create_user(self, username, password, role):
        username = username.strip()
        if not validate_username(username):
            raise ValueError("Username must be 3–40 letters, numbers, dots, hyphens, or underscores.")
        if not validate_password(password):
            raise ValueError("Password must be 10–200 characters.")
        if role not in ("teacher", "student"):
            raise ValueError("Invalid role.")
        with closing(self.connect()) as db:
            with db:
                db.execute(
                    "INSERT INTO users(username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
                    (username, hash_password(password), role, now()),
                )

    def save_upload(self, content, extension):
        name = secrets.token_hex(24) + extension
        path = self.upload_dir / name
        created = False
        try:
            with path.open("xb") as output:
                created = True
                output.write(content)
        except OSError:
            if created:
                path.unlink(missing_ok=True)
            raise
        return name
