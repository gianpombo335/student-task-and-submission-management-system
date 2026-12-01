"""Local, privacy-conscious project change tracking.

The tracker records file names and broad feature areas, never file contents.
It observes project files while running and compares a persisted snapshot on
the next start to catch changes made while it was stopped.
"""

import ast
import hashlib
import json
import os
import sys
import threading
from datetime import datetime
from pathlib import Path


STATE_FILE = ".progress-state.json"
LOCK_FILE = ".progress-tracker.lock"
PROGRESS_FILE = "progress.md"
IGNORED_DIRS = {".git", ".venv", "venv", "__pycache__", "node_modules", "data", "uploads", ".pytest_cache"}
IGNORED_FILES = {STATE_FILE, LOCK_FILE, PROGRESS_FILE}

SYMBOL_AREAS = {
    "login": "Teacher and student login",
    "register": "Student registration",
    "load_session": "Sessions and security",
    "new_session": "Sessions and security",
    "require": "Role-based access",
    "dashboard": "Teacher and student dashboards",
    "teacher_class": "Classes and permissions",
    "create_class": "Class management",
    "join_class": "Class enrollment",
    "approve": "Class enrollment",
    "class_page": "Class management",
    "student_class_page": "Student class pages",
    "student_classes": "Student class navigation",
    "class_content": "Class announcements and resources",
    "announcement_form": "Class announcements",
    "resource_form": "Shared class resources",
    "resource_download": "Shared class resources",
    "manage_class_content": "Class content management",
    "visible_class": "Class access permissions",
    "activity": "Activities and permissions",
    "activity_form": "Activity creation and editing",
    "delete_activity": "Activity deletion and restoration",
    "student_activities": "Task search and filters",
    "tasks": "Assigned tasks",
    "task_status": "Submission status and deadlines",
    "activity_page": "Activity details and submission history",
    "eligible_students": "Assignment and submission tracking",
    "submit": "Submissions and resubmissions",
    "submission_for": "Submission access",
    "download": "File downloads",
    "review": "Grades and feedback",
    "notifications": "Teacher notifications",
    "read_notification": "Teacher notifications",
    "deadline_from_form": "Activity deadlines",
    "deadline_for_form": "Activity deadlines",
    "hash_password": "Password security",
    "verify_password": "Password security",
    "create_user": "Account management",
    "save_upload": "File uploads",
}


def file_area(path):
    if path.startswith("tests/"):
        return "Tests"
    if path == "stms/web.py":
        return "Classroom workflows"
    if path == "stms/storage.py":
        return "Database and accounts"
    if path == "stms/static/style.css":
        return "Interface and accessibility"
    if path == "stms/progress.py":
        return "Automatic progress tracking"
    if path == "app.py":
        return "Local server and commands"
    if path.lower().endswith(".md"):
        return "Documentation"
    return "Project files"


def symbol_hashes(content):
    try:
        tree = ast.parse(content.decode("utf-8"))
    except (SyntaxError, UnicodeError, ValueError):
        return {}
    result = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in SYMBOL_AREAS:
            normalized = ast.dump(node, include_attributes=False).encode("utf-8")
            result[node.name] = hashlib.sha256(normalized).hexdigest()
    return result


def changed_areas(path, before, after):
    areas = set()
    if path in ("stms/web.py", "stms/storage.py") and before and after:
        old, new = before.get("symbols", {}), after.get("symbols", {})
        if old and new:
            areas = {SYMBOL_AREAS[name] for name in old.keys() | new.keys()
                     if old.get(name) != new.get(name) and name in SYMBOL_AREAS}
    return sorted(areas) if areas else [file_area(path)]


class ProgressTracker:
    def __init__(self, root, data_dir=None, interval=2.0):
        self.root = Path(root).resolve()
        self.data_dir = Path(data_dir).resolve() if data_dir else self.root / "data"
        self.interval = interval
        self.stop_event = threading.Event()
        self.thread = None
        self.lock = None

    def acquire(self):
        if self.data_dir == self.root:
            print("Progress tracker: data directory must not be the project root.", file=sys.stderr)
            return False
        try:
            self.lock = (self.root / LOCK_FILE).open("a+b")
            if os.name == "nt":
                import msvcrt

                self.lock.seek(0, os.SEEK_END)
                if self.lock.tell() == 0:
                    self.lock.write(b"0")
                    self.lock.flush()
                self.lock.seek(0)
                msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            if self.lock:
                self.lock.close()
            self.lock = None
            return False

    def release(self):
        if not self.lock:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self.lock.seek(0)
                msvcrt.locking(self.lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.lock.fileno(), fcntl.LOCK_UN)
        finally:
            self.lock.close()
            self.lock = None

    def snapshot(self, previous=None):
        previous = previous or {}
        result = {}
        for directory, dirs, files in os.walk(self.root, followlinks=False):
            base = Path(directory)
            dirs[:] = [
                name for name in dirs
                if name not in IGNORED_DIRS
                and not (base / name).is_symlink()
                and (base / name).resolve() != self.data_dir
                and not (base / name / "stms.sqlite3").exists()
            ]
            for name in files:
                if (name in IGNORED_FILES or name.startswith((".progress-state.", ".env"))
                        or name.endswith((".pyc", ".pyo", ".db", ".sqlite3", ".sqlite3-journal", ".sqlite3-wal", ".sqlite3-shm", ".pem", ".key"))):
                    continue
                path = base / name
                if path.is_symlink():
                    continue
                relative = path.relative_to(self.root).as_posix()
                try:
                    stat = path.stat()
                    old = previous.get(relative, {})
                    if old.get("size") == stat.st_size and old.get("mtime_ns") == stat.st_mtime_ns:
                        result[relative] = old
                        continue
                    digest = hashlib.sha256()
                    analyze = relative in ("stms/web.py", "stms/storage.py") and stat.st_size <= 4 * 1024 * 1024
                    pieces = []
                    with path.open("rb") as source:
                        for block in iter(lambda: source.read(64 * 1024), b""):
                            digest.update(block)
                            if analyze:
                                pieces.append(block)
                except OSError:
                    if relative in previous:
                        result[relative] = previous[relative]
                    continue
                result[relative] = {
                    "hash": digest.hexdigest(),
                    "symbols": symbol_hashes(b"".join(pieces)) if analyze else {},
                    "size": stat.st_size,
                    "mtime_ns": stat.st_mtime_ns,
                }
        return result

    def scan(self):
        state_path = self.root / STATE_FILE
        progress_path = self.root / PROGRESS_FILE
        if not progress_path.exists():
            progress_path.write_text("# Project Progress\n\n## Timeline and changes\n", encoding="utf-8")
        previous = None
        if state_path.exists():
            try:
                loaded = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and loaded.get("version") == 1 and isinstance(loaded.get("files"), dict):
                    previous = loaded["files"]
            except (OSError, ValueError):
                print("Progress tracker: saved snapshot is unreadable; creating a new baseline.", file=sys.stderr)
        current = self.snapshot(previous)
        changes = []
        if previous is not None:
            for path in sorted(previous.keys() | current.keys()):
                before, after = previous.get(path), current.get(path)
                if before is not None and after is not None and before.get("hash") == after.get("hash"):
                    continue
                action = "Added" if before is None else "Deleted" if after is None else "Updated"
                safe_path = path.replace("`", "'").replace("\n", " ").replace("\r", " ")
                areas = ", ".join(changed_areas(path, before, after))
                changes.append(f"- **{action}** `{safe_path}` — {areas}.")
        if changes:
            timestamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
            with progress_path.open("a", encoding="utf-8", newline="\n") as output:
                output.write(f"\n### {timestamp} — detected changes\n\n" + "\n".join(changes) + "\n")
        temporary = self.root / ".progress-state.tmp"
        temporary.write_text(json.dumps({"version": 1, "files": current}, sort_keys=True), encoding="utf-8")
        os.replace(temporary, state_path)
        return changes

    def run(self):
        try:
            while not self.stop_event.is_set():
                try:
                    self.scan()
                except OSError as error:
                    print(f"Progress tracker: {error}", file=sys.stderr)
                if self.stop_event.wait(self.interval):
                    break
        finally:
            self.release()

    def start(self):
        if not self.acquire():
            return False
        self.stop_event.clear()
        self.thread = threading.Thread(target=self.run, name="progress-tracker", daemon=True)
        try:
            self.thread.start()
        except Exception:
            self.release()
            raise
        return True

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join()
            self.thread = None
