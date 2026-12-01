"""Server-rendered LAN application. No external services or JavaScript required."""

import hashlib
import hmac
import math
import re
import secrets
import psycopg
import threading
import time
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from email.policy import default as email_policy
from html import escape
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode

from .storage import hash_password, now, validate_password, validate_username, verify_password


MAX_BODY = 11 * 1024 * 1024
MAX_FILE = 10 * 1024 * 1024
ALLOWED_EXTENSIONS = {".pdf", ".docx", ".txt", ".png", ".jpg", ".jpeg"}
KINDS = ("Assignment", "Quiz", "Project", "Other")


def like_pattern(q):
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def greeting():
    hour = datetime.now().hour
    return "Good morning" if hour < 12 else "Good afternoon" if hour < 18 else "Good evening"


def e(value):
    return escape(str(value if value is not None else ""), quote=True)


def display_time(value):
    if not value:
        return "—"
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().strftime("%b %d, %Y %I:%M %p %Z")


def deadline_from_form(value):
    try:
        local = datetime.strptime(value, "%Y-%m-%dT%H:%M")
        return local.astimezone().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OverflowError):
        raise Problem("Enter a valid deadline.")


def deadline_for_form(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%dT%H:%M")


class Problem(Exception):
    def __init__(self, message, status="400 Bad Request"):
        super().__init__(message)
        self.message = message
        self.status = status


def redirect(path):
    return ("303 See Other", [("Location", path)], b"")


def notice(path, message):
    return redirect(path + ("&" if "?" in path else "?") + urlencode({"notice": message}))


class Request:
    def __init__(self, environ, db):
        self.environ = environ
        self.db = db
        self.method = environ.get("REQUEST_METHOD", "GET").upper()
        self.path = environ.get("PATH_INFO", "/")
        try:
            self.query = parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True, max_num_fields=100)
        except ValueError:
            raise Problem("Too many query parameters.")
        self.form = {}
        self.files = {}
        self.created_files = []
        self.user = None
        self.session = None
        self.set_cookie = None
        if self.method == "POST":
            self.read_form()

    def read_form(self):
        try:
            length = int(self.environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            raise Problem("Invalid request size.")
        if length < 0 or length > MAX_BODY:
            raise Problem("Request is too large. The file limit is 10 MB.", "413 Payload Too Large")
        body = self.environ["wsgi.input"].read(length)
        if len(body) != length:
            raise Problem("Incomplete request.")
        content_type = self.environ.get("CONTENT_TYPE", "")
        if "\r" in content_type or "\n" in content_type:
            raise Problem("Invalid content type.")
        if content_type.startswith("multipart/form-data;"):
            message = BytesParser(policy=email_policy).parsebytes(
                b"Content-Type: " + content_type.encode("ascii", "strict") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
            )
            if not message.is_multipart():
                raise Problem("Invalid upload.")
            parts = list(message.iter_parts())
            if len(parts) > 100:
                raise Problem("Too many form fields.")
            for part in parts:
                name = part.get_param("name", header="content-disposition")
                if not name:
                    continue
                payload = part.get_payload(decode=True) or b""
                filename = part.get_filename()
                if filename is not None:
                    self.files[name] = (filename, payload)
                else:
                    self.form.setdefault(name, []).append(payload.decode("utf-8", "replace"))
        elif content_type.startswith("application/x-www-form-urlencoded"):
            try:
                self.form = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=1000)
            except (UnicodeDecodeError, ValueError):
                raise Problem("Invalid form.")
        else:
            raise Problem("Unsupported form type.")

    def get(self, name, default=""):
        return self.form.get(name, [default])[0]

    def query_value(self, name, default=""):
        return self.query.get(name, [default])[0]

    def csrf_field(self):
        return f'<input type="hidden" name="csrf" value="{e(self.session["csrf"])}">'


class Application:
    def __init__(self, storage):
        self.storage = storage
        self.failures = {}
        self.failure_lock = threading.Lock()
        self.dummy_password = hash_password(secrets.token_urlsafe(24))
        self.css = (Path(__file__).parent / "static" / "style.css").read_bytes()

    def __call__(self, environ, start_response):
        try:
            db = self.storage.connect()
        except psycopg.Error:
            body = b"Database unavailable. Please contact the system operator."
            start_response("503 Service Unavailable", [
                ("Content-Type", "text/plain; charset=utf-8"),
                ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"),
            ])
            return [body]
        req = None
        try:
            req = Request(environ, db)
            if req.path == "/static/style.css" and req.method == "GET":
                response = ("200 OK", [("Content-Type", "text/css; charset=utf-8")], self.css)
            else:
                self.load_session(req)
                if req.method == "POST":
                    csrf = req.get("csrf")
                    if not csrf.isascii() or not hmac.compare_digest(csrf, req.session["csrf"]):
                        raise Problem("Your form expired or was invalid. Please try again.", "403 Forbidden")
                response = self.dispatch(req)
            db.commit()
        except Problem as exc:
            db.rollback()
            self.discard_new_files(req)
            body = self.page(req, "Something went wrong", f'<div class="alert error">{e(exc.message)}</div><p><a href="/">Back to dashboard</a></p>') if req and req.session else e(exc.message)
            response = (exc.status, [("Content-Type", "text/html; charset=utf-8")], body.encode("utf-8"))
        except (UnicodeError, ValueError):
            db.rollback()
            self.discard_new_files(req)
            response = ("400 Bad Request", [("Content-Type", "text/plain; charset=utf-8")], b"Invalid request.")
        except Exception:
            db.rollback()
            self.discard_new_files(req)
            # Do not expose database details, files, or credentials to the browser.
            response = ("500 Internal Server Error", [("Content-Type", "text/plain; charset=utf-8")], b"An unexpected error occurred.")
        finally:
            db.close()
        status, headers, body = response
        if req and req.set_cookie:
            headers.append(("Set-Cookie", req.set_cookie))
        headers.extend([
            ("Content-Length", str(len(body))),
            ("X-Content-Type-Options", "nosniff"),
            ("X-Frame-Options", "DENY"),
            ("Referrer-Policy", "same-origin"),
            ("Content-Security-Policy", "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"),
            ("Cache-Control", "no-store"),
        ])
        start_response(status, headers)
        return [body]

    def discard_new_files(self, req):
        if req:
            for name in req.created_files:
                try:
                    (self.storage.upload_dir / name).unlink(missing_ok=True)
                except OSError:
                    pass

    def load_session(self, req):
        cookie = SimpleCookie()
        try:
            cookie.load(req.environ.get("HTTP_COOKIE", ""))
            token = cookie["stms_session"].value if "stms_session" in cookie else ""
        except Exception:
            token = ""
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        row = req.db.execute(
            "SELECT * FROM sessions WHERE token_hash = ? AND expires_at > ?", (token_hash, now())
        ).fetchone()
        if row is None:
            self.new_session(req, None)
        else:
            req.session = row
            if row["user_id"] is not None:
                req.user = req.db.execute("SELECT id, username, role FROM users WHERE id = ?", (row["user_id"],)).fetchone()

    def new_session(self, req, user_id):
        if req.session:
            req.db.execute("DELETE FROM sessions WHERE token_hash = ?", (req.session["token_hash"],))
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        csrf = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        req.db.execute("DELETE FROM sessions WHERE expires_at <= ?", (now(),))
        req.db.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", (token_hash, user_id, csrf, expires))
        req.session = req.db.execute("SELECT * FROM sessions WHERE token_hash = ?", (token_hash,)).fetchone()
        req.user = req.db.execute("SELECT id, username, role FROM users WHERE id = ?", (user_id,)).fetchone() if user_id else None
        req.set_cookie = f"stms_session={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=604800"

    def page(self, req, title, content):
        user = req.user if req else None
        message = req.query_value("notice") if req else ""
        alert = f'<div class="alert success" role="status">{e(message)}</div>' if message else ""
        head = f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
            <meta name="viewport" content="width=device-width, initial-scale=1">
            <title>{e(title)} · Classwork</title><link rel="stylesheet" href="/static/style.css"></head>'''
        brand = '<a class="brand" href="/"><span class="brand-mark">C</span>Classwork</a>'
        if not user:
            return head + f'''<body><header class="topbar"><div class="topbar-inner">{brand}<nav><a href="/login">Log in</a><a href="/register">Student registration</a></nav></div></header>
            <main class="container">{alert}{content}</main><footer class="footer">Classwork · Your classroom, organized locally</footer></body></html>'''
        links = [("/dashboard", "Dashboard")]
        if user["role"] == "student":
            links += [("/classes", "My classes"), ("/activities", "My tasks"), ("/submitted", "Submitted work"), ("/grades", "Grades & feedback"),
                      ("/notifications", "Notifications"), ("/classes/join", "Join a class"), ("/settings", "Settings")]
        else:
            links += [("/teacher/activities", "My activities"), ("/teacher/create", "Create activity"), ("/teacher/submissions", "Submissions"),
                      ("/teacher/students", "Students"), ("/teacher/feedback", "Feedback"), ("/notifications", "Notifications"), ("/settings", "Settings")]
 frontend-clean
        nav_items = "".join(
            '<a href="{}"{}>{}</a>'.format(h, ' class="active"' if req.path == h else "", t) for h, t in links)

        nav_items = "".join(f'<a href="{h}"{" class=\'active\'" if req.path == h else ""}>{t}</a>' for h, t in links)
 master
        return head + f'''<body><div class="app"><aside class="sidebar">{brand}<nav aria-label="Main navigation">{nav_items}</nav><form class="sidebar-logout" method="post" action="/logout">{req.csrf_field()}<button type="submit">Logout</button></form></aside>
            <div class="main"><header class="topbar"><div class="topbar-inner"><div class="account"><a class="bell" href="/notifications" title="Notifications">🔔</a><span class="avatar">{e(user["username"][:1].upper())}</span>
            <span>{e(user["username"])} <small>{e(user["role"])}</small></span>
            </div></div></header>
            <main class="container">{alert}{content}</main></div></div></body></html>'''

    def html(self, req, title, content):
        return ("200 OK", [("Content-Type", "text/html; charset=utf-8")], self.page(req, title, content).encode("utf-8"))

    def require(self, req, role=None):
        if not req.user:
            raise Problem("Please log in to continue.", "401 Unauthorized")
        if role and req.user["role"] != role:
            raise Problem("You do not have permission to view this page.", "403 Forbidden")

    def dispatch(self, req):
        if req.method not in ("GET", "POST"):
            raise Problem("Method not allowed.", "405 Method Not Allowed")
        path = req.path
        if path == "/":
            return redirect("/dashboard" if req.user else "/login")
        if path == "/login":
            return self.login(req)
        if path == "/register":
            return self.register(req)
        if path == "/logout" and req.method == "POST":
            self.new_session(req, None)
            return notice("/login", "You have been logged out.")
        self.require(req)
        if path == "/dashboard" and req.method == "GET":
            return self.dashboard(req)
        if path == "/classes/create":
            return self.create_class(req)
        if path == "/classes/join":
            return self.join_class(req)
        if path == "/classes" and req.method == "GET":
            return self.student_classes(req)
        if path == "/activities" and req.method == "GET":
            return self.student_activities(req)
        pages = {"/teacher/activities": self.teacher_activities, "/teacher/submissions": self.teacher_submissions, "/teacher/students": self.teacher_students,
                 "/teacher/create": self.teacher_create, "/teacher/feedback": self.teacher_feedback, "/grades": self.grades, "/submitted": self.submitted_work}
        if path in pages and req.method == "GET":
            return pages[path](req)
        if path == "/settings":
            return self.settings(req)
        if path == "/notifications" and req.method == "GET":
            return self.notifications(req)
        match = re.fullmatch(r"/classes/(\d+)/approve/(\d+)", path)
        if match and req.method == "POST":
            return self.approve(req, *map(int, match.groups()))
        match = re.fullmatch(r"/classes/(\d+)/activities/new", path)
        if match:
            return self.activity_form(req, int(match[1]), None)
        match = re.fullmatch(r"/classes/(\d+)/(announcements|resources)/new", path)
        if match:
            if match[2] == "announcements":
                return self.announcement_form(req, int(match[1]), None)
            return self.resource_form(req, int(match[1]))
        match = re.fullmatch(r"/announcements/(\d+)/(edit|delete|restore)", path)
        if match:
            if match[2] == "edit":
                return self.announcement_form(req, None, int(match[1]))
            return self.manage_class_content(req, "announcements", int(match[1]), match[2])
        match = re.fullmatch(r"/resources/(\d+)/(download|delete|restore)", path)
        if match:
            if match[2] == "download" and req.method == "GET":
                return self.resource_download(req, int(match[1]))
            if match[2] in ("delete", "restore"):
                return self.manage_class_content(req, "class_resources", int(match[1]), match[2])
        match = re.fullmatch(r"/classes/(\d+)", path)
        if match and req.method == "GET":
            return self.class_page(req, int(match[1]))
        match = re.fullmatch(r"/activities/(\d+)/(edit|delete|restore|submit)", path)
        if match:
            activity_id, action = int(match[1]), match[2]
            if action == "edit":
                return self.activity_form(req, None, activity_id)
            if action == "delete" and req.method == "GET":
                activity = self.activity(req, activity_id)
                self.require(req, "teacher")
                return self.html(req, "Delete activity", f'''<div class="narrow"><a class="back" href="/activities/{activity_id}">← Activity</a>
                    <h1>Delete activity?</h1><div class="panel"><p><strong>{e(activity["title"])}</strong> will be hidden from students and active lists.
                    Submissions and feedback are retained, and you can restore it from the class page.</p>
                    <form method="post">{req.csrf_field()}<button class="danger">Delete activity</button>
                    <a class="button secondary" href="/activities/{activity_id}">Cancel</a></form></div></div>''')
            if action in ("delete", "restore") and req.method == "POST":
                return self.delete_activity(req, activity_id, action == "restore")
            if action == "submit" and req.method == "POST":
                return self.submit(req, activity_id)
        match = re.fullmatch(r"/activities/(\d+)", path)
        if match and req.method == "GET":
            return self.activity_page(req, int(match[1]))
        match = re.fullmatch(r"/submissions/(\d+)/(file|review)", path)
        if match:
            if match[2] == "file" and req.method == "GET":
                return self.download(req, int(match[1]))
            if match[2] == "review":
                return self.review(req, int(match[1]))
        match = re.fullmatch(r"/notifications/(\d+)/read", path)
        if match and req.method == "POST":
            return self.read_notification(req, int(match[1]))
        raise Problem("This page could not be found.", "404 Not Found")

    def login(self, req):
        if req.method == "POST":
            username, password = req.get("username").strip(), req.get("password")
            key = req.environ.get("REMOTE_ADDR", "")
            current = time.monotonic()
            with self.failure_lock:
                self.failures = {ip: [t for t in times if current - t < 600] for ip, times in self.failures.items()
                                 if any(current - t < 600 for t in times)}
                failures = [t for t in self.failures.get(key, []) if current - t < 600]
                self.failures[key] = failures
            if len(failures) >= 8:
                raise Problem("Too many attempts. Please wait 10 minutes and try again.", "429 Too Many Requests")
            user = req.db.execute("SELECT * FROM users WHERE lower(username) = lower(?)", (username,)).fetchone()
            valid = len(password) <= 200 and verify_password(password, user["password_hash"] if user else self.dummy_password)
            if not user or not valid:
                with self.failure_lock:
                    self.failures.setdefault(key, []).append(current)
                raise Problem("Incorrect username or password.")
            with self.failure_lock:
                self.failures.pop(key, None)
            self.new_session(req, user["id"])
            return notice("/dashboard", "Welcome back.")
        body = f'''<section class="auth-card"><div class="eyebrow">WELCOME BACK</div><h1>Sign in to Classwork</h1>
            <p class="muted">Keep classroom work moving, all in one place.</p>
            <form method="post" class="form-stack">{req.csrf_field()}
            <label>Username<input name="username" autocomplete="username" required maxlength="40"></label>
            <label>Password<input type="password" name="password" autocomplete="current-password" required></label>
            <button type="submit">Sign in</button></form>
            <p class="muted">New student? <a href="/register">Create an account</a></p></section>'''
        return self.html(req, "Sign in", body)

    def register(self, req):
        if req.method == "POST":
            username, password = req.get("username").strip(), req.get("password")
            if not validate_username(username):
                raise Problem("Username must be 3–40 letters, numbers, dots, hyphens, or underscores.")
            if not validate_password(password):
                raise Problem("Password must be 10–200 characters.")
            if password != req.get("confirm_password"):
                raise Problem("Passwords do not match.")
            try:
                cur = req.db.execute("INSERT INTO users(username, password_hash, role, created_at) VALUES (?, ?, 'student', ?) RETURNING id",
                                     (username, hash_password(password), now()))
            except psycopg.errors.UniqueViolation:
                raise Problem("That username is already taken.")
            self.new_session(req, cur.fetchone()[0])
            return notice("/dashboard", "Account created. Ask your teacher for a class code.")
        body = f'''<section class="auth-card"><div class="eyebrow">STUDENT ACCOUNT</div><h1>Create your account</h1>
            <p class="muted">Your teacher will approve your class request.</p>
            <form method="post" class="form-stack">{req.csrf_field()}
            <label>Username<input name="username" autocomplete="username" required minlength="3" maxlength="40">
            <small>Letters, numbers, dots, hyphens, and underscores.</small></label>
            <label>Password<input type="password" name="password" autocomplete="new-password" required minlength="10" maxlength="200"></label>
            <label>Confirm password<input type="password" name="confirm_password" autocomplete="new-password" required minlength="10" maxlength="200"></label>
            <button type="submit">Create account</button></form><p><a href="/login">Already have an account?</a></p></section>'''
        return self.html(req, "Register", body)

    def teacher_class(self, req, class_id):
        self.require(req, "teacher")
        row = req.db.execute("SELECT * FROM classes WHERE id = ? AND teacher_id = ?", (class_id, req.user["id"])).fetchone()
        if not row:
            raise Problem("Class not found.", "404 Not Found")
        return row

    def visible_class(self, req, class_id):
        """Return a class only to its teacher or an approved student."""
        self.require(req)
        if req.user["role"] == "teacher":
            condition = "c.teacher_id = ?"
        else:
            condition = """EXISTS (SELECT 1 FROM enrollments en WHERE en.class_id = c.id
                           AND en.student_id = ? AND en.status = 'approved')"""
        row = req.db.execute(
            f"""SELECT c.*, u.username AS teacher_name FROM classes c
                JOIN users u ON u.id = c.teacher_id WHERE c.id = ? AND {condition}""",
            (class_id, req.user["id"])
        ).fetchone()
        if not row:
            raise Problem("Class not found.", "404 Not Found")
        return row

    def activity(self, req, activity_id, include_deleted=False):
        row = req.db.execute(
            """SELECT a.*, c.name AS class_name, c.teacher_id FROM activities a
               JOIN classes c ON c.id = a.class_id WHERE a.id = ?""", (activity_id,)
        ).fetchone()
        if not row or (row["deleted_at"] and not (include_deleted and req.user["role"] == "teacher")):
            raise Problem("Activity not found.", "404 Not Found")
        if req.user["role"] == "teacher":
            permitted = row["teacher_id"] == req.user["id"]
        else:
            permitted = req.db.execute(
                """SELECT 1 FROM enrollments en WHERE en.class_id = ? AND en.student_id = ? AND en.status = 'approved'
                   AND (? = 'all' OR EXISTS (SELECT 1 FROM activity_targets t WHERE t.activity_id = ? AND t.student_id = ?))""",
                (row["class_id"], req.user["id"], row["target_mode"], row["id"], req.user["id"])
            ).fetchone()
        if not permitted:
            raise Problem("Activity not found.", "404 Not Found")
        return row

    def tasks(self, req, class_id=None):
        return req.db.execute(
            """SELECT a.*, c.name AS class_name, s.id AS submission_id, s.submitted_at,
                      s.is_late, f.returned_at, f.grade
               FROM activities a JOIN classes c ON c.id = a.class_id
               JOIN enrollments en ON en.class_id = c.id AND en.student_id = ? AND en.status = 'approved'
               LEFT JOIN submissions s ON s.id = (SELECT MAX(s2.id) FROM submissions s2
                   WHERE s2.activity_id = a.id AND s2.student_id = en.student_id)
               LEFT JOIN feedback f ON f.submission_id = s.id
               WHERE a.deleted_at IS NULL AND (CAST(? AS BIGINT) IS NULL OR c.id = ?) AND (a.target_mode = 'all' OR EXISTS
                   (SELECT 1 FROM activity_targets t WHERE t.activity_id = a.id AND t.student_id = en.student_id))
               ORDER BY a.deadline, a.id DESC""", (req.user["id"], class_id, class_id)
        ).fetchall()

    @staticmethod
    def task_status(task):
        if task["submission_id"] is None:
            return ("Pending", task["deadline"] < now())
        return ("Returned" if task["returned_at"] else "Submitted", bool(task["is_late"]))

    def task_cards(self, tasks):
        if not tasks:
            return '<div class="empty">Nothing here yet. When tasks are assigned, they will appear here.</div>'
        cards = []
        for task in tasks:
            status, late = self.task_status(task)
            late_label = "Overdue" if not task["submission_id"] else "Late"
            badge = f'<span class="badge {"danger-badge" if late else {"Pending": "warning", "Submitted": "success", "Returned": "info"}.get(status, "neutral")}">{e(late_label if late else status)}</span>'
            if late and task["submission_id"]:
                badge += f'<span class="badge {"info" if status == "Returned" else "success"}">{e(status)}</span>'
            cards.append(f'''<a class="task-row" href="/activities/{task["id"]}"><div>
                <strong>{e(task["title"])}</strong><div class="meta">{e(task["class_name"])} · {e(task["kind"])} · Due {e(display_time(task["deadline"]))}</div></div>
                <div class="badges">{badge}<span class="arrow" aria-hidden="true">→</span></div></a>''')
        return '<div class="list">' + "".join(cards) + "</div>"

    def filter_tasks(self, req, tasks):
        query = req.query_value("q").strip()[:100]
        status_filter = req.query_value("status", "all")
        if status_filter not in ("all", "pending", "submitted", "late", "returned"):
            status_filter = "all"
        filtered = []
        for task in tasks:
            status, late = self.task_status(task)
            if query and query.casefold() not in (task["title"] + " " + task["class_name"] + " " + task["instructions"]).casefold():
                continue
            if status_filter != "all" and not (status_filter == "late" and late) and status.lower() != status_filter:
                continue
            filtered.append(task)
        options = "".join(f'<option value="{v}"{" selected" if status_filter == v else ""}>{label}</option>'
                          for v, label in (("all", "All statuses"), ("pending", "Pending"), ("submitted", "Submitted"), ("late", "Late / overdue"), ("returned", "Returned")))
        form = f'''<form method="get" class="filter-bar"><label>Search<input name="q" value="{e(query)}" placeholder="Search tasks"></label>
            <label>Status<select name="status">{options}</select></label><button>Apply filters</button></form>'''
        return filtered, form

    def eligible_students(self, req, activity):
        return req.db.execute(
            """SELECT u.id, u.username, s.id AS submission_id, s.submitted_at, s.is_late,
                      f.grade, f.returned_at
               FROM enrollments en JOIN users u ON u.id = en.student_id
               LEFT JOIN submissions s ON s.id = (SELECT MAX(s2.id) FROM submissions s2
                   WHERE s2.activity_id = ? AND s2.student_id = u.id)
               LEFT JOIN feedback f ON f.submission_id = s.id
               WHERE en.class_id = ? AND en.status = 'approved'
                 AND (? = 'all' OR EXISTS (SELECT 1 FROM activity_targets t WHERE t.activity_id = ? AND t.student_id = u.id))
               ORDER BY lower(u.username)""",
            (activity["id"], activity["class_id"], activity["target_mode"], activity["id"])
        ).fetchall()

    def dashboard(self, req):
        if req.user["role"] == "student":
            tasks = self.tasks(req)
            pending = sum(t["submission_id"] is None for t in tasks)
            submitted = len(tasks) - pending
            overdue = sum(t["submission_id"] is None and t["deadline"] < now() for t in tasks)
            cutoff = (datetime.now(timezone.utc) + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
            upcoming = [t for t in tasks if t["submission_id"] is None and t["deadline"] <= cutoff]
            requests = req.db.execute(
                """SELECT c.id, c.name, en.status FROM enrollments en JOIN classes c ON c.id = en.class_id
                   WHERE en.student_id = ? ORDER BY c.name""", (req.user["id"],)
            ).fetchall()
            classes = "".join(
                f'<a class="chip" href="/classes/{c["id"]}">{e(c["name"])} →</a>' if c["status"] == "approved"
                else f'<span class="chip">{e(c["name"])} · Pending approval</span>' for c in requests
            )
            body = f'''<div class="page-heading"><div><div class="eyebrow">STUDENT DASHBOARD</div>
                <h1>Welcome back, {e(req.user["username"])}!</h1><p class="muted">Keep track of your tasks, deadlines and feedback.</p></div>
                <a class="button secondary" href="/classes/join">Join a class</a></div>
                <div class="stats"><div class="stat warn"><span>Pending tasks</span><strong>{pending}</strong></div>
                <div class="stat ok"><span>Completed / submitted</span><strong>{submitted}</strong></div>
                <div class="stat bad"><span>Overdue</span><strong>{overdue}</strong></div></div>
                <section class="section"><div class="section-heading"><div><h2>Coming up</h2>
                <p class="muted">Overdue and due within the next 7 days</p></div><a href="/activities">View all tasks →</a></div>
                {self.task_cards(upcoming)}</section><section class="section"><div class="section-heading"><h2>Your classes</h2><a href="/classes">View all classes →</a></div>
                <div class="chips">{classes or '<span class="muted">No classes yet. Join with a code from your teacher.</span>'}</div></section>
                <section class="section"><div class="section-heading"><h2>Recent activity</h2><a href="/notifications">View all →</a></div>{self.student_feed(req, 5)}</section>'''
            return self.html(req, "Dashboard", body)
        classes = req.db.execute("SELECT * FROM classes WHERE teacher_id = ? ORDER BY name", (req.user["id"],)).fetchall()
        activities = req.db.execute(
            """SELECT a.* FROM activities a JOIN classes c ON c.id = a.class_id
               WHERE c.teacher_id = ? AND a.deleted_at IS NULL""", (req.user["id"],)
        ).fetchall()
        submitted = pending = 0
        for activity in activities:
            rows = self.eligible_students(req, activity)
            submitted += sum(row["submission_id"] is not None for row in rows)
            pending += sum(row["submission_id"] is None for row in rows)
        unread = req.db.execute("SELECT COUNT(*) FROM notifications WHERE teacher_id = ? AND is_read = 0", (req.user["id"],)).fetchone()[0]
        cards = "".join(f'''<a class="class-card" href="/classes/{c["id"]}"><span class="class-icon">▦</span>
            <div><strong>{e(c["name"])}</strong><p class="muted">Class code: {e(c["join_code"])}</p></div><span class="arrow">→</span></a>''' for c in classes)
        body = f'''<div class="page-heading"><div><div class="eyebrow">TEACHER DASHBOARD</div><h1>{greeting()}, {e(req.user["username"])}!</h1>
            <p class="muted">A clear view of your classroom activity.</p></div><a class="button" href="/classes/create">+ New class</a></div>
            <div class="stats"><div class="stat"><span>Active activities</span><strong>{len(activities)}</strong></div>
            <div class="stat ok"><span>Submitted</span><strong>{submitted}</strong></div>
            <div class="stat warn"><span>Pending submissions</span><strong>{pending}</strong></div>
            <div class="stat"><span>Unread notifications</span><strong>{unread}</strong></div></div>
            <div class="two-column section"><section><div class="section-heading"><div><h2>Your classes</h2><p class="muted">Manage students and activities.</p></div></div>
            <div class="class-grid">{cards or '<div class="empty">Create your first class to get started.</div>'}</div></section>
            <aside><div class="panel"><h2>Quick actions</h2><div class="form-stack"><a class="button" href="/teacher/create">+ Create New Activity</a>
            <a class="button secondary" href="/classes/create">+ Create new class</a>
            <a class="button secondary" href="/teacher/submissions">View all submissions</a>
            <a class="button secondary" href="/teacher/activities">View activities</a></div></div></aside></div>
            <section class="section"><div class="section-heading"><h2>Recent submissions</h2><a href="/teacher/submissions">View all →</a></div>
            {self.submission_table(self.latest_submissions(req, 5))}</section>'''
        return self.html(req, "Dashboard", body)

    def student_classes(self, req):
        self.require(req, "student")
        classes = req.db.execute(
            """SELECT c.id, c.name, en.status, u.username AS teacher_name
               FROM enrollments en JOIN classes c ON c.id = en.class_id
               JOIN users u ON u.id = c.teacher_id WHERE en.student_id = ?
               ORDER BY lower(c.name), c.id""", (req.user["id"],)
        ).fetchall()
        cards = []
        for classroom in classes:
            detail = f'<div><strong>{e(classroom["name"])}</strong><p class="muted">Teacher: {e(classroom["teacher_name"])}</p></div>'
            if classroom["status"] == "approved":
                cards.append(f'<a class="class-card" href="/classes/{classroom["id"]}"><span class="class-icon">▦</span>{detail}<span class="arrow">→</span></a>')
            else:
                cards.append(f'<div class="class-card"><span class="class-icon">▦</span>{detail}<span class="badge neutral">Pending approval</span></div>')
        return self.html(req, "My classes", f'''<div class="page-heading"><div><div class="eyebrow">YOUR CLASSROOMS</div>
            <h1>My classes</h1><p class="muted">Open an approved class to see its work, members, and updates.</p></div>
            <a class="button secondary" href="/classes/join">Join a class</a></div>
            <div class="class-grid">{"".join(cards) or '<div class="empty">No classes yet. Ask your teacher for a class code.</div>'}</div>''')

    @staticmethod
    def table(heads, rows, empty="Nothing here yet."):
        if not rows:
            return f'<div class="empty">{e(empty)}</div>'
        head = "".join(f"<th>{h}</th>" for h in heads)
        body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
        return f'<div class="table-wrap"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'

    @staticmethod
    def sub_status(row):
        if row["returned_at"]:
            return '<span class="badge info">Returned</span>'
        return '<span class="badge danger-badge">Late</span>' if row["is_late"] else '<span class="badge success">Submitted</span>'

    def latest_submissions(self, req, limit=None, q=""):
        rows = req.db.execute(
            """SELECT s.id, s.submitted_at, s.is_late, u.username, a.title, a.max_score, f.grade, f.returned_at
               FROM submissions s JOIN activities a ON a.id = s.activity_id JOIN classes c ON c.id = a.class_id
               JOIN users u ON u.id = s.student_id LEFT JOIN feedback f ON f.submission_id = s.id
               WHERE c.teacher_id = ? AND a.deleted_at IS NULL AND u.username ILIKE ?
               AND s.id = (SELECT MAX(id) FROM submissions WHERE activity_id = s.activity_id AND student_id = s.student_id)
               ORDER BY s.id DESC""", (req.user["id"], like_pattern(q))).fetchall()
        return rows[:limit] if limit else rows

    def submission_table(self, rows):
        data = [[e(r["username"]), e(r["title"]), e(display_time(r["submitted_at"])), self.sub_status(r),
                 "—" if r["grade"] is None else f'{r["grade"]:g} / {r["max_score"]:g}',
                 f'<a class="button small-button" href="/submissions/{r["id"]}/review">Review</a>'] for r in rows]
        return self.table(["Student", "Activity", "Submitted", "Status", "Grade", ""], data, "No submissions yet.")

    def teacher_submissions(self, req):
        self.require(req, "teacher")
        q = req.query_value("q").strip()
        rows = self.latest_submissions(req, q=q)
        count = lambda f: sum(1 for r in rows if f(r))
        stats = "".join(f'<div class="stat {c}"><span>{t}</span><strong>{n}</strong></div>' for t, n, c in (
            ("All submissions", len(rows), ""), ("Submitted", count(lambda r: not r["returned_at"] and not r["is_late"]), "ok"),
            ("Late", count(lambda r: r["is_late"]), "bad"), ("Reviewed / returned", count(lambda r: r["returned_at"]), "")))
        return self.html(req, "Submissions", f'''<div class="page-heading"><div><h1>Submissions</h1><p class="muted">Monitor and review student work.</p></div></div>
            <div class="stats">{stats}</div><form class="filter-bar section" method="get"><label>Search student<input name="q" value="{e(q)}" placeholder="Student name"></label>
            <button>Search</button></form><section class="section">{self.submission_table(rows)}</section>''')

    def teacher_activities(self, req):
        self.require(req, "teacher")
        q = req.query_value("q").strip()
        rows = req.db.execute(
            """SELECT a.id, a.title, a.kind, a.deadline, a.created_at, c.name AS cname,
               (SELECT COUNT(DISTINCT student_id) FROM submissions WHERE activity_id = a.id) AS subs
               FROM activities a JOIN classes c ON c.id = a.class_id
               WHERE c.teacher_id = ? AND a.deleted_at IS NULL AND a.title ILIKE ? ORDER BY a.deadline DESC""",
            (req.user["id"], like_pattern(q))).fetchall()
        data = [[f'<a href="/activities/{r["id"]}"><strong>{e(r["title"])}</strong></a>', e(r["cname"]), e(r["kind"]),
                 e(display_time(r["deadline"])), r["subs"],
                 '<span class="badge danger-badge">Closed</span>' if r["deadline"] < now() else '<span class="badge success">Published</span>',
                 f'<a href="/activities/{r["id"]}">View</a> · <a href="/activities/{r["id"]}/edit">Edit</a> · <a href="/activities/{r["id"]}/delete">Delete</a>']
                for r in rows]
        return self.html(req, "My activities", f'''<div class="page-heading"><div><h1>My activities</h1><p class="muted">Everything you have assigned.</p></div>
            <a class="button" href="/teacher/create">+ Create activity</a></div>
            <form class="filter-bar" method="get"><label>Search activities<input name="q" value="{e(q)}" placeholder="Activity title"></label><button>Search</button></form>
            <section class="section">{self.table(["Title", "Class", "Type", "Deadline", "Submitted", "Status", "Actions"], data, "No activities yet.")}</section>''')

    def teacher_students(self, req):
        self.require(req, "teacher")
        q = req.query_value("q").strip()
        rows = req.db.execute(
            """SELECT u.username, c.name AS cname,
               (SELECT COUNT(*) FROM activities a WHERE a.class_id = c.id AND a.deleted_at IS NULL AND (a.target_mode = 'all'
                  OR EXISTS (SELECT 1 FROM activity_targets t WHERE t.activity_id = a.id AND t.student_id = u.id))) AS total,
               (SELECT COUNT(DISTINCT s.activity_id) FROM submissions s JOIN activities a ON a.id = s.activity_id
                  WHERE a.class_id = c.id AND a.deleted_at IS NULL AND s.student_id = u.id) AS done
               FROM enrollments en JOIN classes c ON c.id = en.class_id JOIN users u ON u.id = en.student_id
               WHERE c.teacher_id = ? AND en.status = 'approved' AND u.username ILIKE ? ORDER BY lower(u.username)""",
            (req.user["id"], like_pattern(q))).fetchall()
        data = [[f'<strong>{e(r["username"])}</strong>', e(r["cname"]), r["done"], max(r["total"] - r["done"], 0),
                 f'<div class="bar"><i style="width:{min(100, int(100 * r["done"] / r["total"])) if r["total"] else 0}%"></i></div>'] for r in rows]
        return self.html(req, "Students", f'''<div class="page-heading"><div><h1>Students</h1><p class="muted">Progress of students in your classes.</p></div></div>
            <form class="filter-bar" method="get"><label>Search students<input name="q" value="{e(q)}" placeholder="Student name"></label><button>Search</button></form>
            <section class="section">{self.table(["Student", "Class", "Completed", "Pending", "Progress"], data, "No approved students yet.")}</section>''')

    def grades(self, req):
        self.require(req, "student")
        rows = req.db.execute(
            """SELECT a.id, a.title, a.max_score, s.submitted_at, f.grade, f.comments, f.returned_at
               FROM submissions s JOIN activities a ON a.id = s.activity_id JOIN feedback f ON f.submission_id = s.id
               WHERE s.student_id = ? ORDER BY f.returned_at DESC""", (req.user["id"],)).fetchall()
        pending = req.db.execute(
            """SELECT COUNT(*) FROM submissions s WHERE s.student_id = ? AND s.id = (SELECT MAX(id) FROM submissions
               WHERE activity_id = s.activity_id AND student_id = s.student_id)
               AND NOT EXISTS (SELECT 1 FROM feedback WHERE submission_id = s.id)""", (req.user["id"],)).fetchone()[0]
        scored = [r["grade"] / r["max_score"] for r in rows if r["grade"] is not None]
        avg = f"{100 * sum(scored) / len(scored):.0f}%" if scored else "—"
        stats = "".join(f'<div class="stat {c}"><span>{t}</span><strong>{n}</strong></div>' for t, n, c in (
            ("Activities graded", len(scored), "ok"), ("Average score", avg, ""), ("Returned", len(rows), ""), ("Pending evaluation", pending, "warn")))
        data = [[f'<a href="/activities/{r["id"]}">{e(r["title"])}</a>', e(display_time(r["submitted_at"])),
                 "—" if r["grade"] is None else f'{r["grade"]:g}', f'{r["max_score"]:g}', f'<span class="prewrap">{e(r["comments"]) or "—"}</span>'] for r in rows]
        return self.html(req, "Grades & feedback", f'''<div class="page-heading"><div><h1>Grades &amp; feedback</h1><p class="muted">Scores and comments from your teachers.</p></div></div>
            <div class="stats">{stats}</div><section class="section">{self.table(["Activity", "Submitted", "Score", "Maximum", "Feedback"], data, "No graded work yet.")}</section>''')

    def student_feed(self, req, limit=None):
        cutoff = (datetime.now(timezone.utc) + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        events = []
        for t in self.tasks(req):
            link = f'/activities/{t["id"]}'
            events.append((t["created_at"], "🆕", f'New activity published: {t["title"]}', link))
            if t["submission_id"]:
                events.append((t["submitted_at"], "✅", f'You submitted {t["title"]}', link))
            elif now() <= t["deadline"] <= cutoff:
                events.append((t["deadline"], "⏰", f'Upcoming deadline: {t["title"]}', link))
            if t["returned_at"]:
                events.append((t["returned_at"], "💬", f'Feedback received on {t["title"]}', link))
        events = sorted(events, reverse=True)[:limit] if limit else sorted(events, reverse=True)
        rows = "".join(f'<a class="simple-row" href="{l}"><span>{i} {e(text)}</span><span class="meta">{e(display_time(ts))}</span></a>'
                       for ts, i, text, l in events)
        return f'<div class="list">{rows}</div>' if rows else '<div class="empty">No activity yet.</div>'

    def student_notifications(self, req):
        return self.html(req, "Notifications", f'''<div class="page-heading"><div><h1>Notifications</h1>
            <p class="muted">New activities, deadlines, submissions and feedback.</p></div></div>{self.student_feed(req, 30)}''')

    def submitted_work(self, req):
        self.require(req, "student")
        rows = []
        for t in self.tasks(req):
            if not t["submission_id"]:
                continue
            status, late = self.task_status(t)
            badge = f'<span class="badge {"info" if status == "Returned" else "success"}">{status}</span>' + ('<span class="badge danger-badge">Late</span>' if late else "")
            grade = "—" if t["grade"] is None else f'{t["grade"]:g} / {t["max_score"]:g}'
            action = f'<a href="/activities/{t["id"]}">View</a>' + (f' · <a href="/activities/{t["id"]}">Resubmit</a>' if t["allow_resubmit"] else "")
            rows.append([f'<strong>{e(t["title"])}</strong>', e(display_time(t["submitted_at"])), badge, grade, action])
        return self.html(req, "Submitted work", f'''<div class="page-heading"><div><h1>Submitted work</h1>
            <p class="muted">Track everything you have handed in.</p></div></div>{self.table(["Activity", "Submitted", "Status", "Grade", "Action"], rows, "You have not submitted anything yet.")}''')

    def teacher_create(self, req):
        self.require(req, "teacher")
        classes = req.db.execute("SELECT * FROM classes WHERE teacher_id = ? ORDER BY name", (req.user["id"],)).fetchall()
        if len(classes) == 1:
            return redirect(f'/classes/{classes[0]["id"]}/activities/new')
        cards = "".join(f'''<a class="class-card" href="/classes/{c["id"]}/activities/new"><span class="class-icon">▦</span>
            <div><strong>{e(c["name"])}</strong><p class="muted">Create an activity in this class</p></div><span class="arrow">→</span></a>''' for c in classes)
        empty = '<div class="empty">Create a class first, then add activities to it.</div>'
        return self.html(req, "Create activity", f'''<div class="page-heading"><div><h1>Create activity</h1>
            <p class="muted">Choose the class this activity is for.</p></div></div><div class="class-grid">{cards or empty}</div>''')

    def teacher_feedback(self, req):
        self.require(req, "teacher")
        rows = req.db.execute(
            """SELECT s.id, u.username, a.title, a.max_score, f.grade, f.comments, f.returned_at
               FROM feedback f JOIN submissions s ON s.id = f.submission_id JOIN activities a ON a.id = s.activity_id
               JOIN classes c ON c.id = a.class_id JOIN users u ON u.id = s.student_id
               WHERE c.teacher_id = ? AND a.deleted_at IS NULL ORDER BY f.returned_at DESC""", (req.user["id"],)).fetchall()
        data = [[e(r["username"]), e(r["title"]), "—" if r["grade"] is None else f'{r["grade"]:g} / {r["max_score"]:g}',
                 f'<span class="prewrap">{e(r["comments"]) or "—"}</span>', e(display_time(r["returned_at"])),
                 f'<a href="/submissions/{r["id"]}/review">Edit</a>'] for r in rows]
        return self.html(req, "Feedback", f'''<div class="page-heading"><div><h1>Feedback</h1>
            <p class="muted">Grades and comments you have returned.</p></div></div>{self.table(["Student", "Activity", "Grade", "Feedback", "Returned", ""], data, "No feedback returned yet.")}''')

    def settings(self, req):
        if req.method == "POST":
            current, new, confirm = req.get("current"), req.get("new"), req.get("confirm")
            row = req.db.execute("SELECT password_hash FROM users WHERE id = ?", (req.user["id"],)).fetchone()
            if len(current) > 200 or not verify_password(current, row["password_hash"]):
                raise Problem("Your current password is incorrect.")
            if not validate_password(new):
                raise Problem("Password must be 10–200 characters.")
            if new != confirm:
                raise Problem("Passwords do not match.")
            req.db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(new), req.user["id"]))
            return notice("/settings", "Password changed.")
        return self.html(req, "Settings", f'''<div class="narrow"><h1>Settings</h1><p class="muted">Your profile and password.</p>
            <section class="panel form-stack"><h2>Profile</h2><label>Username<input value="{e(req.user["username"])}" disabled></label>
            <label>Role<input value="{e(req.user["role"].capitalize())}" disabled></label></section>
            <form method="post" class="panel form-stack">{req.csrf_field()}<h2>Change password</h2>
            <label>Current password<input type="password" name="current" required autocomplete="current-password"></label>
            <label>New password<input type="password" name="new" required minlength="10" maxlength="200" autocomplete="new-password"></label>
            <label>Confirm new password<input type="password" name="confirm" required minlength="10" maxlength="200" autocomplete="new-password"></label>
            <button>Save changes</button></form></div>''')

    def create_class(self, req):
        self.require(req, "teacher")
        if req.method == "POST":
            name = req.get("name").strip()
            if not 1 <= len(name) <= 100:
                raise Problem("Class name must be 1–100 characters.")
            code = secrets.token_hex(4).upper()
            cur = req.db.execute("INSERT INTO classes(teacher_id, name, join_code, created_at) VALUES (?, ?, ?, ?) RETURNING id",
                                 (req.user["id"], name, code, now()))
            return notice(f"/classes/{cur.fetchone()[0]}", "Class created. Share the code with your students.")
        return self.html(req, "Create class", f'''<div class="narrow"><a class="back" href="/dashboard">← Dashboard</a><h1>Create a class</h1>
            <p class="muted">A private class code will be generated for your students.</p>
            <form method="post" class="panel form-stack">{req.csrf_field()}
            <label>Class name<input name="name" required maxlength="100" placeholder="e.g. Science 101"></label>
            <button>Create class</button></form></div>''')

    def join_class(self, req):
        self.require(req, "student")
        if req.method == "POST":
            code = req.get("code").strip().upper()
            row = req.db.execute("SELECT * FROM classes WHERE join_code = ?", (code,)).fetchone()
            if not row:
                raise Problem("Class code not found. Check it with your teacher.")
            existing = req.db.execute("SELECT status FROM enrollments WHERE class_id = ? AND student_id = ?", (row["id"], req.user["id"])).fetchone()
            if existing:
                raise Problem("You have already joined or requested this class.")
            req.db.execute("INSERT INTO enrollments VALUES (?, ?, 'pending', ?)", (row["id"], req.user["id"], now()))
            return notice("/dashboard", "Join request sent. Your teacher must approve it.")
        return self.html(req, "Join class", f'''<div class="narrow"><a class="back" href="/dashboard">← Dashboard</a><h1>Join a class</h1>
            <p class="muted">Enter the code provided by your teacher.</p>
            <form method="post" class="panel form-stack">{req.csrf_field()}<label>Class code<input name="code" required maxlength="20"></label>
            <button>Request to join</button></form></div>''')

    def approve(self, req, class_id, student_id):
        self.teacher_class(req, class_id)
        result = req.db.execute("UPDATE enrollments SET status = 'approved' WHERE class_id = ? AND student_id = ? AND status = 'pending'", (class_id, student_id))
        if not result.rowcount:
            raise Problem("Join request not found.", "404 Not Found")
        return notice(f"/classes/{class_id}", "Student approved.")

    def class_page(self, req, class_id):
        if req.user["role"] == "student":
            return self.student_class_page(req, class_id)
        row = self.teacher_class(req, class_id)
        enrollments = req.db.execute(
            """SELECT en.*, u.username FROM enrollments en JOIN users u ON u.id = en.student_id
               WHERE en.class_id = ? ORDER BY lower(u.username)""", (class_id,)
        ).fetchall()
        requests = "".join(f'''<div class="simple-row"><span>{e(en["username"])}</span><form method="post" action="/classes/{class_id}/approve/{en["student_id"]}">
            {req.csrf_field()}<button class="small-button">Approve</button></form></div>''' for en in enrollments if en["status"] == "pending")
        members = ", ".join(e(en["username"]) for en in enrollments if en["status"] == "approved") or '<span class="muted">No approved students yet.</span>'
        activities = req.db.execute("SELECT * FROM activities WHERE class_id = ? ORDER BY deleted_at IS NOT NULL, deadline", (class_id,)).fetchall()
        cards = []
        for activity in activities:
            if activity["deleted_at"]:
                cards.append(f'''<div class="simple-row"><span><strong>{e(activity["title"])}</strong> <span class="badge neutral">Deleted</span></span>
                    <form method="post" action="/activities/{activity["id"]}/restore">{req.csrf_field()}<button class="small-button secondary">Restore</button></form></div>''')
            else:
                students = self.eligible_students(req, activity)
                count = sum(s["submission_id"] is not None for s in students)
                cards.append(f'''<a class="task-row" href="/activities/{activity["id"]}"><div><strong>{e(activity["title"])}</strong>
                    <div class="meta">{e(activity["kind"])} · Due {e(display_time(activity["deadline"]))}</div></div>
                    <div class="badges"><span class="badge neutral">{count}/{len(students)} submitted</span><span class="arrow">→</span></div></a>''')
        body = f'''<a class="back" href="/dashboard">← Dashboard</a><div class="page-heading"><div><div class="eyebrow">YOUR CLASS</div>
            <h1>{e(row["name"])}</h1><p class="muted">Class code: <strong>{e(row["join_code"])}</strong> · Share with students</p></div>
            <a class="button" href="/classes/{class_id}/activities/new">+ New activity</a></div>
            <div class="two-column"><div><section class="section"><h2>Activities</h2><div class="list">{"".join(cards) or '<div class="empty">No activities yet.</div>'}</div></section>
            {self.class_content(req, class_id, teacher=True)}</div>
            <aside><section class="panel"><h2>Join requests</h2>{requests or '<p class="muted">No pending requests.</p>'}</section>
            <section class="panel"><h2>Students</h2><p>{members}</p></section></aside></div>'''
        return self.html(req, row["name"], body)

    def student_class_page(self, req, class_id):
        self.require(req, "student")
        classroom = self.visible_class(req, class_id)
        students = req.db.execute(
            """SELECT u.username FROM enrollments en JOIN users u ON u.id = en.student_id
               WHERE en.class_id = ? AND en.status = 'approved' ORDER BY lower(u.username)""",
            (class_id,)
        ).fetchall()
        tasks = self.tasks(req, class_id)
        filtered, form = self.filter_tasks(req, tasks)
        pending = sum(t["submission_id"] is None for t in tasks)
        overdue = sum(t["submission_id"] is None and t["deadline"] < now() for t in tasks)
        member_list = "".join(f'<li>{e(s["username"])}</li>' for s in students)
        body = f'''<a class="back" href="/classes">← My classes</a>
            <div class="page-heading"><div><div class="eyebrow">YOUR CLASSROOM</div><h1>{e(classroom["name"])}</h1>
            <p class="muted">Teacher: {e(classroom["teacher_name"])} · {len(students)} approved student(s)</p></div></div>
            <div class="stats"><div class="stat"><span>Assigned tasks</span><strong>{len(tasks)}</strong></div>
            <div class="stat"><span>Pending tasks</span><strong>{pending}</strong></div>
            <div class="stat"><span>Overdue</span><strong>{overdue}</strong></div></div>
            <div class="two-column class-layout"><div><section class="section"><div class="section-heading"><h2>Your activities</h2></div>
            {form}<p class="muted">{len(filtered)} task(s) found</p>{self.task_cards(filtered)}</section>
            {self.class_content(req, class_id, teacher=False)}</div>
            <aside><section class="panel"><h2>Members</h2><p><strong>Teacher:</strong> {e(classroom["teacher_name"])}</p>
            <p class="muted">Approved students</p><ul class="member-list">{member_list or '<li>No students yet.</li>'}</ul></section></aside></div>'''
        return self.html(req, classroom["name"], body)

    def class_content(self, req, class_id, teacher):
        visibility = "" if teacher else " AND deleted_at IS NULL"
        announcements = req.db.execute(
            "SELECT * FROM announcements WHERE class_id = ?" + visibility + " ORDER BY deleted_at IS NOT NULL, id DESC",
            (class_id,)
        ).fetchall()
        resources = req.db.execute(
            "SELECT * FROM class_resources WHERE class_id = ?" + visibility + " ORDER BY deleted_at IS NOT NULL, id DESC",
            (class_id,)
        ).fetchall()
        posts = []
        for post in announcements:
            actions = ""
            if teacher:
                if post["deleted_at"]:
                    actions = f'''<form method="post" action="/announcements/{post["id"]}/restore">{req.csrf_field()}
                        <button class="small-button secondary">Restore</button></form>'''
                else:
                    actions = f'''<div class="actions"><a href="/announcements/{post["id"]}/edit">Edit</a>
                        <a href="/announcements/{post["id"]}/delete">Delete</a></div>'''
            deleted = '<span class="badge neutral">Deleted</span>' if post["deleted_at"] else ""
            posts.append(f'''<article class="content-item"><div class="section-heading"><strong>{e(post["title"])}</strong>
                <div class="actions">{deleted}{actions}</div></div><div class="meta">Posted {e(display_time(post["created_at"]))}</div>
                <div class="prewrap content-text">{e(post["body"])}</div></article>''')
        files = []
        for resource in resources:
            actions = ""
            if teacher:
                if resource["deleted_at"]:
                    actions = f'''<form method="post" action="/resources/{resource["id"]}/restore">{req.csrf_field()}
                        <button class="small-button secondary">Restore</button></form>'''
                else:
                    actions = f'<a href="/resources/{resource["id"]}/delete">Delete</a>'
            link = (f'<a href="/resources/{resource["id"]}/download">Download {e(resource["original_filename"])}</a>'
                    if not resource["deleted_at"] else '<span class="badge neutral">Deleted</span>')
            description = f'<div class="prewrap content-text">{e(resource["description"])}</div>' if resource["description"] else ""
            files.append(f'''<article class="content-item"><div class="section-heading"><strong>{e(resource["title"])}</strong>
                {actions}</div><div class="meta">Added {e(display_time(resource["created_at"]))}</div>
                {description}<p class="resource-link">{link}</p></article>''')
        add_post = f'<a href="/classes/{class_id}/announcements/new">+ New announcement</a>' if teacher else ""
        add_file = f'<a href="/classes/{class_id}/resources/new">+ Upload resource</a>' if teacher else ""
        return f'''<section class="section"><div class="section-heading"><h2>Announcements</h2>{add_post}</div>
            <div class="list">{"".join(posts) or '<div class="empty">No announcements yet.</div>'}</div></section>
            <section class="section"><div class="section-heading"><h2>Class resources</h2>{add_file}</div>
            <div class="list">{"".join(files) or '<div class="empty">No shared resources yet.</div>'}</div></section>'''

    def owned_class_content(self, req, table, content_id, include_deleted=False):
        self.require(req, "teacher")
        if table not in ("announcements", "class_resources"):
            raise Problem("Content not found.", "404 Not Found")
        row = req.db.execute(
            f"""SELECT item.* FROM {table} item JOIN classes c ON c.id = item.class_id
                WHERE item.id = ? AND c.teacher_id = ?""", (content_id, req.user["id"])
        ).fetchone()
        if not row or (row["deleted_at"] and not include_deleted):
            raise Problem("Content not found.", "404 Not Found")
        return row

    def announcement_form(self, req, class_id, announcement_id):
        self.require(req, "teacher")
        post = self.owned_class_content(req, "announcements", announcement_id) if announcement_id else None
        if post:
            class_id = post["class_id"]
        classroom = self.teacher_class(req, class_id)
        if req.method == "POST":
            title, body = req.get("title").strip(), req.get("body").strip()
            if not 1 <= len(title) <= 150 or not 1 <= len(body) <= 20000:
                raise Problem("Enter a title of up to 150 characters and a message of up to 20,000 characters.")
            timestamp = now()
            if post:
                req.db.execute("UPDATE announcements SET title=?, body=?, updated_at=? WHERE id=?",
                               (title, body, timestamp, announcement_id))
            else:
                req.db.execute(
                    "INSERT INTO announcements(class_id, title, body, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (class_id, title, body, timestamp, timestamp)
                )
            return notice(f"/classes/{class_id}", "Announcement saved.")
        heading = "Edit announcement" if post else "New announcement"
        return self.html(req, heading, f'''<div class="narrow"><a class="back" href="/classes/{class_id}">← {e(classroom["name"])}</a>
            <h1>{heading}</h1><p class="muted">Approved class members can see this announcement.</p>
            <form method="post" class="panel form-stack">{req.csrf_field()}
            <label>Title<input name="title" maxlength="150" required value="{e(post["title"] if post else "")}"></label>
            <label>Message<textarea name="body" rows="7" maxlength="20000" required>{e(post["body"] if post else "")}</textarea></label>
            <button>Save announcement</button></form></div>''')

    def resource_form(self, req, class_id):
        classroom = self.teacher_class(req, class_id)
        if req.method == "POST":
            title, description = req.get("title").strip(), req.get("description").strip()
            if not 1 <= len(title) <= 150 or len(description) > 2000:
                raise Problem("Enter a title of up to 150 characters and a description of up to 2,000 characters.")
            filename, stored = self.save_form_file(req)
            if not stored:
                raise Problem("Choose a file to share.")
            req.db.execute(
                """INSERT INTO class_resources(class_id, title, description, file_path, original_filename, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (class_id, title, description, stored, filename, now())
            )
            return notice(f"/classes/{class_id}", "Resource uploaded.")
        return self.html(req, "Upload resource", f'''<div class="narrow"><a class="back" href="/classes/{class_id}">← {e(classroom["name"])}</a>
            <h1>Upload a class resource</h1><p class="muted">Approved students can download this file. PDF, DOCX, TXT, PNG, JPG; maximum 10 MB.</p>
            <form method="post" enctype="multipart/form-data" class="panel form-stack">{req.csrf_field()}
            <label>Title<input name="title" maxlength="150" required></label>
            <label>Description <small>Optional</small><textarea name="description" maxlength="2000" rows="4"></textarea></label>
            <label>File<input type="file" name="file" accept=".pdf,.docx,.txt,.png,.jpg,.jpeg" required></label>
            <button>Share resource</button></form></div>''')

    def manage_class_content(self, req, table, content_id, action):
        item = self.owned_class_content(req, table, content_id, include_deleted=True)
        kind = "announcement" if table == "announcements" else "resource"
        if action == "delete" and req.method == "GET":
            return self.html(req, f"Delete {kind}", f'''<div class="narrow"><a class="back" href="/classes/{item["class_id"]}">← Class</a>
                <h1>Delete {kind}?</h1><div class="panel"><p><strong>{e(item["title"])}</strong> will be hidden from students.
                Its record is retained and can be restored from the class page.</p>
                <form method="post">{req.csrf_field()}<button class="danger">Delete {kind}</button>
                <a class="button secondary" href="/classes/{item["class_id"]}">Cancel</a></form></div></div>''')
        if req.method != "POST" or action not in ("delete", "restore"):
            raise Problem("Method not allowed.", "405 Method Not Allowed")
        req.db.execute(f"UPDATE {table} SET deleted_at = ? WHERE id = ?",
                       (None if action == "restore" else now(), content_id))
        return notice(f'/classes/{item["class_id"]}', f'{kind.capitalize()} {"restored" if action == "restore" else "deleted"}.')

    def resource_download(self, req, resource_id):
        item = req.db.execute("SELECT * FROM class_resources WHERE id = ? AND deleted_at IS NULL", (resource_id,)).fetchone()
        if not item:
            raise Problem("Resource not found.", "404 Not Found")
        self.visible_class(req, item["class_id"])
        return self.stored_file(item["file_path"], item["original_filename"])

    def activity_form(self, req, class_id, activity_id):
        self.require(req, "teacher")
        activity = self.activity(req, activity_id) if activity_id else None
        if activity:
            class_id = activity["class_id"]
        classroom = self.teacher_class(req, class_id)
        students = req.db.execute(
            """SELECT u.id, u.username FROM enrollments en JOIN users u ON u.id = en.student_id
               WHERE en.class_id = ? AND en.status = 'approved' ORDER BY lower(u.username)""", (class_id,)
        ).fetchall()
        allowed_ids = {s["id"] for s in students}
        current_targets = set()
        if activity:
            current_targets = {r[0] for r in req.db.execute("SELECT student_id FROM activity_targets WHERE activity_id = ?", (activity_id,))}
        if req.method == "POST":
            title = req.get("title").strip()
            instructions = req.get("instructions").strip()
            kind = req.get("kind")
            mode = req.get("target_mode")
            if not 1 <= len(title) <= 150 or not 1 <= len(instructions) <= 20000:
                raise Problem("A title (up to 150 characters) and instructions (up to 20,000 characters) are required.")
            if kind not in KINDS or mode not in ("all", "selected"):
                raise Problem("Select a valid activity type and audience.")
            try:
                max_score = float(req.get("max_score"))
            except ValueError:
                raise Problem("Enter a valid maximum score.")
            if not math.isfinite(max_score) or not 0 < max_score <= 1_000_000:
                raise Problem("Maximum score must be greater than zero and no more than 1,000,000.")
            deadline = deadline_from_form(req.get("deadline"))
            try:
                targets = {int(v) for v in req.form.get("students", [])}
            except ValueError:
                raise Problem("Invalid student selection.")
            if not targets <= allowed_ids:
                raise Problem("Students must be approved members of this class.")
            if mode == "selected" and not targets:
                raise Problem("Select at least one student, or assign the activity to the whole class.")
            if activity:
                highest = req.db.execute(
                    """SELECT MAX(f.grade) FROM feedback f JOIN submissions s ON s.id = f.submission_id
                       WHERE s.activity_id = ?""", (activity_id,)
                ).fetchone()[0]
                if highest is not None and max_score < highest:
                    raise Problem("The maximum score cannot be lower than an existing grade.")
                req.db.execute(
                    """UPDATE activities SET title=?, kind=?, instructions=?, deadline=?, max_score=?, target_mode=?, allow_resubmit=?
                       WHERE id=?""",
                    (title, kind, instructions, deadline, max_score, mode, int(req.get("allow_resubmit") == "yes"), activity_id)
                )
                req.db.execute("UPDATE submissions SET is_late = CASE WHEN submitted_at > ? THEN 1 ELSE 0 END WHERE activity_id = ?", (deadline, activity_id))
                req.db.execute("DELETE FROM activity_targets WHERE activity_id = ?", (activity_id,))
            else:
                cur = req.db.execute(
                    """INSERT INTO activities(class_id, title, kind, instructions, deadline, max_score, target_mode, allow_resubmit, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id""",
                    (class_id, title, kind, instructions, deadline, max_score, mode, int(req.get("allow_resubmit") == "yes"), now())
                )
                activity_id = cur.fetchone()[0]
            if mode == "selected":
                req.db.executemany("INSERT INTO activity_targets(activity_id, student_id) VALUES (?, ?)", [(activity_id, sid) for sid in targets])
            return notice(f"/activities/{activity_id}", "Activity saved.")
        title = activity["title"] if activity else ""
        instructions = activity["instructions"] if activity else ""
        selected_kind = activity["kind"] if activity else "Assignment"
        mode = activity["target_mode"] if activity else "all"
        kind_options = "".join(f'<option value="{e(k)}"{" selected" if k == selected_kind else ""}>{e(k)}</option>' for k in KINDS)
        student_options = "".join(
            f'<label class="check"><input type="checkbox" name="students" value="{s["id"]}"{" checked" if s["id"] in current_targets else ""}> {e(s["username"])}</label>'
            for s in students
        ) or '<p class="muted">No approved students yet.</p>'
        checked = " checked" if activity and activity["allow_resubmit"] else ""
        deadline = deadline_for_form(activity["deadline"]) if activity else ""
        score = activity["max_score"] if activity else 100
        heading = "Edit activity" if activity else "Create an activity"
        body = f'''<div class="narrow"><a class="back" href="/classes/{class_id}">← {e(classroom["name"])}</a><h1>{heading}</h1>
            <p class="muted">Times use the server computer’s local time zone.</p><form method="post" class="panel form-stack">{req.csrf_field()}
            <label>Activity title<input name="title" required maxlength="150" value="{e(title)}"></label>
            <div class="form-grid"><label>Type<select name="kind">{kind_options}</select></label>
            <label>Deadline<input type="datetime-local" name="deadline" required value="{e(deadline)}"></label></div>
            <label>Instructions<textarea name="instructions" rows="7" required maxlength="20000">{e(instructions)}</textarea></label>
            <label>Maximum score<input type="number" name="max_score" min="0.01" max="1000000" step="0.01" required value="{e(score)}"></label>
            <fieldset><legend>Assign to</legend><label class="check"><input type="radio" name="target_mode" value="all"{" checked" if mode == "all" else ""}> Whole class</label>
            <label class="check"><input type="radio" name="target_mode" value="selected"{" checked" if mode == "selected" else ""}> Selected students</label>
            <div class="checkbox-list">{student_options}</div></fieldset>
            <label class="check"><input type="checkbox" name="allow_resubmit" value="yes"{checked}> Allow resubmissions</label>
            <p class="muted">Late submissions are accepted and marked late. Submitted versions are preserved.</p>
            <button>Save activity</button></form></div>'''
        return self.html(req, heading, body)

    def delete_activity(self, req, activity_id, restore):
        self.require(req, "teacher")
        activity = self.activity(req, activity_id, include_deleted=True)
        req.db.execute("UPDATE activities SET deleted_at = ? WHERE id = ?", (None if restore else now(), activity_id))
        return notice(f'/classes/{activity["class_id"]}', "Activity restored." if restore else "Activity deleted. Its records were retained.")

    def student_activities(self, req):
        self.require(req, "student")
        filtered, form = self.filter_tasks(req, self.tasks(req))
        return self.html(req, "My tasks", f'''<div class="page-heading"><div><div class="eyebrow">YOUR WORK</div>
            <h1>My tasks</h1><p class="muted">Find your next assignment or revisit your work.</p></div></div>
            {form}
            <p class="muted">{len(filtered)} task(s) found</p>{self.task_cards(filtered)}''')

    def activity_page(self, req, activity_id):
        activity = self.activity(req, activity_id)
        info = f'''<div class="eyebrow">{e(activity["class_name"])} · {e(activity["kind"])}</div>
            <h1>{e(activity["title"])}</h1><div class="meta">Due {e(display_time(activity["deadline"]))} · {e(activity["max_score"])} points ·
            Resubmissions {"allowed" if activity["allow_resubmit"] else "not allowed"}</div>
            <section class="panel section"><h2>Instructions</h2><div class="prewrap">{e(activity["instructions"])}</div></section>'''
        if req.user["role"] == "teacher":
            students = self.eligible_students(req, activity)
            rows = []
            for student in students:
                if student["submission_id"]:
                    status = "Returned" if student["returned_at"] else "Submitted"
                    if student["is_late"]:
                        status += " · Late"
                    action = f'<a href="/submissions/{student["submission_id"]}/review">Review →</a>'
                else:
                    status = "Overdue" if activity["deadline"] < now() else "Pending"
                    action = "—"
                rows.append(f'<tr><td>{e(student["username"])}</td><td>{e(status)}</td><td>{e(display_time(student["submitted_at"]))}</td><td>{action}</td></tr>')
            total = len(students)
            done = sum(x["submission_id"] is not None for x in students)
            stats = "".join(f'<div class="stat {c}"><span>{t}</span><strong>{n}</strong></div>' for t, n, c in (
                ("Total students", total, ""), ("Submitted", done, "ok"), ("Pending", total - done, "warn"),
                ("Late", sum(bool(x["is_late"]) for x in students), "bad")))
            all_submissions = req.db.execute(
                """SELECT s.id, s.submitted_at, u.username FROM submissions s JOIN users u ON u.id=s.student_id
                   WHERE s.activity_id=? ORDER BY s.id DESC""", (activity_id,)
            ).fetchall()
            history = "".join(f'<li><a href="/submissions/{s["id"]}/review">{e(s["username"])} · {e(display_time(s["submitted_at"]))}</a></li>' for s in all_submissions)
            content = f'''<a class="back" href="/classes/{activity["class_id"]}">← {e(activity["class_name"])}</a>
                <div class="page-heading"><div>{info}</div><div class="actions"><a class="button secondary" href="/activities/{activity_id}/edit">Edit</a>
                <a class="button danger-outline" href="/activities/{activity_id}/delete">Delete</a></div></div>
                <div class="stats section">{stats}</div><section class="section"><h2>Submission tracking</h2><div class="table-wrap"><table><thead><tr><th>Student</th><th>Status</th><th>Submitted</th><th></th></tr></thead>
                <tbody>{"".join(rows) or '<tr><td colspan="4">No assigned students yet.</td></tr>'}</tbody></table></div></section>
                <section class="section"><h2>All submission versions</h2><ul>{history or '<li class="muted">No submissions yet.</li>'}</ul></section>'''
            return self.html(req, activity["title"], content)
        submissions = req.db.execute(
            """SELECT s.*, f.grade, f.comments, f.returned_at FROM submissions s LEFT JOIN feedback f ON f.submission_id=s.id
               WHERE s.activity_id=? AND s.student_id=? ORDER BY s.id DESC""", (activity_id, req.user["id"])
        ).fetchall()
        history = []
        for index, s in enumerate(submissions):
            grade = f'{e(s["grade"])} / {e(activity["max_score"])}' if s["grade"] is not None else "Not graded"
            comments = f'<div class="prewrap">{e(s["comments"])}</div>' if s["returned_at"] and s["comments"] else ""
            answer = f'<div class="prewrap answer">{e(s["answer"])}</div>' if s["answer"] else ""
            file_link = f'<p><a href="/submissions/{s["id"]}/file">Download {e(s["original_filename"])}</a></p>' if s["file_path"] else ""
            history.append(f'''<article class="panel"><div class="section-heading"><strong>{"Latest submission" if index == 0 else "Previous submission"}</strong>
                <span class="badge {"warning" if s["is_late"] else "neutral"}">{"Late" if s["is_late"] else "On time"}</span></div>
                <p class="muted">{e(display_time(s["submitted_at"]))} · {"Returned" if s["returned_at"] else "Awaiting review"}</p>
                {answer}{file_link}<p><strong>Grade:</strong> {grade}</p>{comments}</article>''')
        if not submissions or activity["allow_resubmit"]:
            submission_form = f'''<section class="panel section"><h2>{"Resubmit your work" if submissions else "Submit your work"}</h2>
                <p class="muted">Enter an answer, attach a file, or both. Accepted: PDF, DOCX, TXT, PNG, JPG; maximum 10 MB.</p>
                <form method="post" action="/activities/{activity_id}/submit" enctype="multipart/form-data" class="form-stack">{req.csrf_field()}
                <label>Written answer<textarea name="answer" rows="6" maxlength="50000"></textarea></label>
                <label>File<input type="file" name="file" accept=".pdf,.docx,.txt,.png,.jpg,.jpeg"></label>
                <button>{"Resubmit work" if submissions else "Submit work"}</button></form></section>'''
        else:
            submission_form = '<div class="alert">The teacher has not enabled resubmission for this activity.</div>'
        return self.html(req, activity["title"], f'''<a class="back" href="/classes/{activity["class_id"]}">← {e(activity["class_name"])}</a>
            <a class="back back-secondary" href="/activities">My tasks</a>{info}{submission_form}
            <section class="section"><h2>Submission history</h2>{"".join(history) or '<div class="empty">You have not submitted this task yet.</div>'}</section>''')

    def save_form_file(self, req):
        raw_name, content = req.files.get("file", ("", b""))
        filename = raw_name.replace("\\", "/").split("/")[-1].strip()
        if len(filename) > 150 or any(ord(c) < 32 or ord(c) == 127 for c in filename):
            raise Problem("The file name is invalid or too long.")
        if not filename:
            return None, None
        extension = Path(filename).suffix.lower()
        if extension not in ALLOWED_EXTENSIONS:
            raise Problem("Only PDF, DOCX, TXT, PNG, and JPG files are allowed.")
        if not content or len(content) > MAX_FILE:
            raise Problem("Files must be nonempty and no larger than 10 MB.")
        stored = self.storage.save_upload(content, extension)
        req.created_files.append(stored)
        return filename, stored

    def submit(self, req, activity_id):
        self.require(req, "student")
        # Serialize the eligibility check and insert so simultaneous requests cannot
        # bypass a disabled resubmission setting.
        req.db.execute("SELECT id FROM activities WHERE id = ? FOR UPDATE", (activity_id,))
        activity = self.activity(req, activity_id)
        previous = req.db.execute("SELECT 1 FROM submissions WHERE activity_id = ? AND student_id = ? LIMIT 1",
                                  (activity_id, req.user["id"])).fetchone()
        if previous and not activity["allow_resubmit"]:
            raise Problem("Your teacher has not allowed resubmission for this activity.", "403 Forbidden")
        answer = req.get("answer").strip()
        if len(answer) > 50000:
            raise Problem("Written answers must be 50,000 characters or fewer.")
        filename, stored = self.save_form_file(req)
        if not answer and not stored:
            raise Problem("Enter an answer or choose a file.")
        timestamp = now()
        cur = req.db.execute(
            """INSERT INTO submissions(activity_id, student_id, answer, file_path, original_filename, submitted_at, is_late)
               VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id""",
            (activity_id, req.user["id"], answer, stored, filename if stored else None, timestamp, int(timestamp > activity["deadline"]))
        )
        req.db.execute("INSERT INTO notifications(teacher_id, submission_id, created_at) VALUES (?, ?, ?)",
                       (activity["teacher_id"], cur.fetchone()[0], timestamp))
        return notice(f"/activities/{activity_id}", "Your work was submitted.")

    def submission_for(self, req, submission_id):
        submission = req.db.execute(
            """SELECT s.*, u.username, a.class_id, a.title, a.max_score, a.deleted_at, c.teacher_id
               FROM submissions s JOIN users u ON u.id=s.student_id
               JOIN activities a ON a.id=s.activity_id JOIN classes c ON c.id=a.class_id WHERE s.id=?""",
            (submission_id,)
        ).fetchone()
        if not submission:
            raise Problem("Submission not found.", "404 Not Found")
        if req.user["role"] == "teacher":
            permitted = submission["teacher_id"] == req.user["id"]
        else:
            permitted = submission["student_id"] == req.user["id"] and not submission["deleted_at"]
            if permitted:
                self.activity(req, submission["activity_id"])
        if not permitted:
            raise Problem("Submission not found.", "404 Not Found")
        return submission

    def download(self, req, submission_id):
        submission = self.submission_for(req, submission_id)
        return self.stored_file(submission["file_path"], submission["original_filename"])

    def stored_file(self, name, original):
        if not name or Path(name).name != name:
            raise Problem("File not found.", "404 Not Found")
        try:
            content = (self.storage.upload_dir / name).read_bytes()
        except OSError:
            raise Problem("The stored file is unavailable. Contact the system operator.", "404 Not Found")
        return ("200 OK", [("Content-Type", "application/octet-stream"),
                           ("Content-Disposition", f"attachment; filename=\"submission{Path(name).suffix}\"; filename*=UTF-8''{quote(original, safe='')}")], content)

    def review(self, req, submission_id):
        self.require(req, "teacher")
        submission = self.submission_for(req, submission_id)
        if submission["deleted_at"]:
            raise Problem("Restore the activity before reviewing its submissions.", "404 Not Found")
        feedback = req.db.execute("SELECT * FROM feedback WHERE submission_id = ?", (submission_id,)).fetchone()
        if req.method == "POST":
            raw_grade, comments = req.get("grade").strip(), req.get("comments").strip()
            if len(comments) > 20000:
                raise Problem("Feedback must be 20,000 characters or fewer.")
            grade = None
            if raw_grade:
                try:
                    grade = float(raw_grade)
                except ValueError:
                    raise Problem("Enter a valid grade.")
                if not math.isfinite(grade) or not 0 <= grade <= submission["max_score"]:
                    raise Problem("Grade must be between zero and the activity's maximum score.")
            if grade is None and not comments:
                raise Problem("Enter a grade or feedback before returning the submission.")
            req.db.execute(
                """INSERT INTO feedback(submission_id, grade, comments, returned_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(submission_id) DO UPDATE SET grade=excluded.grade, comments=excluded.comments, returned_at=excluded.returned_at""",
                (submission_id, grade, comments, now())
            )
            return notice(f'/activities/{submission["activity_id"]}', "Feedback returned to the student.")
        grade = feedback["grade"] if feedback and feedback["grade"] is not None else ""
        comments = feedback["comments"] if feedback else ""
        answer = f'<div class="prewrap answer">{e(submission["answer"])}</div>' if submission["answer"] else '<p class="muted">No written answer.</p>'
        file_link = f'<p><a href="/submissions/{submission_id}/file">Download {e(submission["original_filename"])}</a></p>' if submission["file_path"] else ""
        return self.html(req, "Review submission", f'''<div class="narrow"><a class="back" href="/activities/{submission["activity_id"]}">← Activity</a>
            <div class="eyebrow">SUBMISSION REVIEW</div><h1>{e(submission["username"])}</h1>
            <p class="muted">{e(submission["title"])} · {e(display_time(submission["submitted_at"]))} · {"Late" if submission["is_late"] else "On time"}</p>
            <section class="panel"><h2>Student work</h2>{answer}{file_link}</section>
            <form method="post" class="panel form-stack"><h2>Grade and feedback</h2>{req.csrf_field()}
            <label>Grade (out of {e(submission["max_score"])})<input type="number" name="grade" min="0" max="{e(submission["max_score"])}" step="0.01" value="{e(grade)}"></label>
            <label>Comments<textarea name="comments" rows="6" maxlength="20000">{e(comments)}</textarea></label>
            <p class="muted">Returning makes this grade and feedback visible to the student.</p><button>Return to student</button></form></div>''')

    def notifications(self, req):
        if req.user["role"] == "student":
            return self.student_notifications(req)
        self.require(req, "teacher")
        notifications = req.db.execute(
            """SELECT n.*, s.activity_id, u.username, a.title, a.deleted_at
               FROM notifications n JOIN submissions s ON s.id=n.submission_id JOIN users u ON u.id=s.student_id
               JOIN activities a ON a.id=s.activity_id WHERE n.teacher_id=? ORDER BY n.id DESC""", (req.user["id"],)
        ).fetchall()
        rows = "".join(f'''<div class="simple-row notification"><div><strong>{e(n["username"])}</strong> submitted
            <strong>{e(n["title"])}</strong> {"<span class='badge neutral'>Deleted activity</span>" if n["deleted_at"] else ""}
            <div class="meta">{e(display_time(n["created_at"]))} · {"Read" if n["is_read"] else "Unread"}</div></div>
            <form method="post" action="/notifications/{n["id"]}/read">{req.csrf_field()}<button class="small-button secondary">Open</button></form></div>''' for n in notifications)
        return self.html(req, "Notifications", f'''<div class="page-heading"><div><div class="eyebrow">UPDATES</div>
            <h1>Notifications</h1><p class="muted">Submissions from your students, in one place.</p></div></div>
            <div class="list">{rows or '<div class="empty">No notifications yet.</div>'}</div>''')

    def read_notification(self, req, notification_id):
        self.require(req, "teacher")
        row = req.db.execute(
            """SELECT n.submission_id, a.class_id, a.deleted_at FROM notifications n
               JOIN submissions s ON s.id=n.submission_id JOIN activities a ON a.id=s.activity_id
               WHERE n.id=? AND n.teacher_id=?""", (notification_id, req.user["id"])
        ).fetchone()
        if not row:
            raise Problem("Notification not found.", "404 Not Found")
        req.db.execute("UPDATE notifications SET is_read=1 WHERE id=?", (notification_id,))
        if row["deleted_at"]:
            return notice(f'/classes/{row["class_id"]}', "Restore the activity to review its submission.")
        return redirect(f'/submissions/{row["submission_id"]}/review')
