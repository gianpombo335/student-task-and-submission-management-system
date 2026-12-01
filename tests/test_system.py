import io
import os
import re
import secrets
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from urllib.parse import urlencode, urlsplit
from urllib.request import urlopen
from wsgiref.simple_server import make_server

from psycopg import sql

from app import QuietHandler, ThreadedServer
from stms.storage import Storage, verify_password
from stms.web import Application


class Client:
    def __init__(self, app):
        self.app = app
        self.cookie = ""
        self.csrf = ""

    def request(self, method, url, fields=None, upload=None, use_csrf=True):
        parts = urlsplit(url)
        headers = {}
        body = b""
        if method == "POST":
            values = dict(fields or {})
            if use_csrf:
                values["csrf"] = self.csrf
            if upload:
                boundary = "test-form-boundary"
                chunks = []
                for key, value in values.items():
                    for item in value if isinstance(value, list) else [value]:
                        chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{item}\r\n'.encode())
                filename, content = upload
                chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode() + content + b"\r\n")
                chunks.append(f"--{boundary}--\r\n".encode())
                body = b"".join(chunks)
                headers["CONTENT_TYPE"] = f"multipart/form-data; boundary={boundary}"
            else:
                body = urlencode(values, doseq=True).encode()
                headers["CONTENT_TYPE"] = "application/x-www-form-urlencoded"
        environ = {
            "REQUEST_METHOD": method, "PATH_INFO": parts.path, "QUERY_STRING": parts.query,
            "REMOTE_ADDR": "127.0.0.1", "CONTENT_LENGTH": str(len(body)), "wsgi.input": io.BytesIO(body),
            "HTTP_COOKIE": self.cookie, **headers,
        }
        result = {}

        def start_response(status, response_headers):
            result["status"] = int(status.split()[0])
            result["headers"] = dict(response_headers)

        result["body"] = b"".join(self.app(environ, start_response))
        if "Set-Cookie" in result["headers"]:
            self.cookie = result["headers"]["Set-Cookie"].split(";", 1)[0]
        match = re.search(rb'name="csrf" value="([^"]+)"', result["body"])
        if match:
            self.csrf = match.group(1).decode()
        return result

    def get(self, url):
        return self.request("GET", url)

    def post(self, url, fields=None, upload=None, use_csrf=True):
        return self.request("POST", url, fields, upload, use_csrf)

    def login(self, username, password="password123"):
        self.get("/login")
        response = self.post("/login", {"username": username, "password": password})
        if response["status"] == 303:
            self.get("/dashboard")
        return response

    def register(self, username):
        self.get("/register")
        response = self.post("/register", {"username": username, "password": "password123", "confirm_password": "password123"})
        if response["status"] == 303:
            self.get("/dashboard")
        return response


@unittest.skipUnless(os.environ.get("STMS_TEST_DATABASE_URL"), "Set STMS_TEST_DATABASE_URL for PostgreSQL integration tests")
class SystemTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.storage = Storage(
            self.temp.name,
            url=os.environ["STMS_TEST_DATABASE_URL"],
            schema="stms_test_" + secrets.token_hex(8),
            sslmode=os.environ.get("STMS_TEST_SSLMODE", "require"),
        )
        self.addCleanup(self.drop_test_schema)
        self.storage.initialize()
        self.storage.create_user("teacher", "password123", "teacher")
        self.app = Application(self.storage)
        self.teacher = Client(self.app)
        self.student = Client(self.app)
        self.assertEqual(self.teacher.login("teacher")["status"], 303)
        self.assertEqual(self.student.register("student")["status"], 303)

    def drop_test_schema(self):
        # Only the randomly named schema created by this test is removed.
        with closing(self.storage.connect()) as db:
            db.connection.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.storage.schema))
            )
            db.commit()

    def row(self, query, params=()):
        with closing(self.storage.connect()) as db:
            return db.execute(query, params).fetchone()

    def setup_class(self):
        self.assertEqual(self.teacher.post("/classes/create", {"name": "Science"})["status"], 303)
        classroom = self.row("SELECT * FROM classes WHERE name='Science'")
        self.assertEqual(self.student.post("/classes/join", {"code": classroom["join_code"]})["status"], 303)
        student = self.row("SELECT * FROM users WHERE username='student'")
        self.assertEqual(self.teacher.post(f'/classes/{classroom["id"]}/approve/{student["id"]}')["status"], 303)
        return classroom, student

    def create_activity(self, classroom, student=None, **changes):
        values = {
            "title": "Lab report", "kind": "Assignment", "instructions": "Explain your results.",
            "deadline": (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M"),
            "max_score": "100", "target_mode": "all",
        }
        if student:
            values.update({"target_mode": "selected", "students": [str(student["id"])]})
        values.update(changes)
        response = self.teacher.post(f'/classes/{classroom["id"]}/activities/new', values)
        self.assertEqual(response["status"], 303, response["body"])
        return self.row("SELECT * FROM activities ORDER BY id DESC"), values

    def test_authentication_and_csrf(self):
        account = self.row("SELECT * FROM users WHERE username='student'")
        self.assertNotEqual(account["password_hash"], "password123")
        self.assertTrue(verify_password("password123", account["password_hash"]))
        self.assertEqual(self.student.post("/classes/join", {"code": "none"}, use_csrf=False)["status"], 403)
        self.assertEqual(self.student.get("/classes/create")["status"], 403)
        self.assertEqual(Client(self.app).get("/dashboard")["status"], 401)
        duplicate = Client(self.app)
        self.assertEqual(duplicate.register("Student")["status"], 400)
        self.assertEqual(Client(self.app).login("TEACHER")["status"], 303)
        self.assertEqual(Client(self.app).login("teacher", "wrong-password")["status"], 400)
        stolen_cookie = self.student.cookie
        self.assertEqual(self.student.post("/logout")["status"], 303)
        stolen_session = Client(self.app)
        stolen_session.cookie = stolen_cookie
        self.assertEqual(stolen_session.get("/dashboard")["status"], 401)

    def test_membership_and_selected_assignments(self):
        classroom, student = self.setup_class()
        self.storage.create_user("otherstudent", "password123", "student")
        other = Client(self.app)
        other.login("otherstudent")
        other.post("/classes/join", {"code": classroom["join_code"]})
        other_id = self.row("SELECT id FROM users WHERE username='otherstudent'")["id"]
        self.teacher.post(f'/classes/{classroom["id"]}/approve/{other_id}')
        activity, _ = self.create_activity(classroom, student)
        self.assertEqual(self.student.get(f'/activities/{activity["id"]}')["status"], 200)
        self.assertEqual(other.get(f'/activities/{activity["id"]}')["status"], 404)
        self.assertIn(b"Lab report", self.student.get("/activities?q=lab&status=pending")["body"])
        self.assertNotIn(b"Lab report", other.get("/activities")["body"])
        self.storage.create_user("otherteacher", "password123", "teacher")
        outsider = Client(self.app)
        outsider.login("otherteacher")
        self.assertEqual(outsider.get(f'/classes/{classroom["id"]}')["status"], 404)
        self.assertEqual(outsider.get(f'/activities/{activity["id"]}')["status"], 404)

    def test_whole_class_activity_reaches_new_approved_students(self):
        classroom, _ = self.setup_class()
        activity, _ = self.create_activity(classroom)
        new_student = Client(self.app)
        self.assertEqual(new_student.register("newstudent")["status"], 303)
        self.assertEqual(new_student.post("/classes/join", {"code": classroom["join_code"]})["status"], 303)
        self.assertEqual(new_student.get(f'/activities/{activity["id"]}')["status"], 404)
        student_id = self.row("SELECT id FROM users WHERE username='newstudent'")["id"]
        self.assertEqual(self.teacher.post(f'/classes/{classroom["id"]}/approve/{student_id}')["status"], 303)
        self.assertEqual(new_student.get(f'/activities/{activity["id"]}')["status"], 200)
        self.assertIn(b"Lab report", new_student.get("/activities?status=pending")["body"])

    def test_student_class_page_members_and_filtered_activities(self):
        classroom, student = self.setup_class()
        self.storage.create_user("classmate", "password123", "student")
        classmate = Client(self.app)
        classmate.login("classmate")
        classmate.post("/classes/join", {"code": classroom["join_code"]})
        classmate_id = self.row("SELECT id FROM users WHERE username='classmate'")["id"]
        self.teacher.post(f'/classes/{classroom["id"]}/approve/{classmate_id}')
        self.storage.create_user("pendinguser", "password123", "student")
        pending = Client(self.app)
        pending.login("pendinguser")
        pending.post("/classes/join", {"code": classroom["join_code"]})
        self.assertEqual(pending.get(f'/classes/{classroom["id"]}')["status"], 404)
        self.assertIn(b"Pending approval", pending.get("/classes")["body"])
        self.assertNotIn(f'href="/classes/{classroom["id"]}"'.encode(), pending.get("/classes")["body"])
        self.create_activity(classroom, title="Shared work")
        self.create_activity(classroom, student, title="Only my work")
        self.create_activity(classroom, self.row("SELECT * FROM users WHERE id=?", (classmate_id,)), title="Private to classmate")
        page = self.student.get(f'/classes/{classroom["id"]}')
        self.assertEqual(page["status"], 200)
        self.assertIn(b"teacher", page["body"])
        self.assertIn(b"classmate", page["body"])
        self.assertNotIn(b"pendinguser", page["body"])
        self.assertNotIn(classroom["join_code"].encode(), page["body"])
        self.assertIn(b"Shared work", page["body"])
        self.assertIn(b"Only my work", page["body"])
        self.assertNotIn(b"Private to classmate", page["body"])
        filtered = self.student.get(f'/classes/{classroom["id"]}?q=shared&status=pending')["body"]
        self.assertIn(b"Shared work", filtered)
        self.assertNotIn(b"Only my work", filtered)
        self.assertIn(f'href="/classes/{classroom["id"]}"'.encode(), self.student.get("/dashboard")["body"])
        self.assertIn(f'href="/classes/{classroom["id"]}"'.encode(), self.student.get("/classes")["body"])
        self.assertEqual(Client(self.app).get(f'/classes/{classroom["id"]}')["status"], 401)

    def test_class_announcements_and_permissions(self):
        classroom, _ = self.setup_class()
        url = f'/classes/{classroom["id"]}/announcements/new'
        self.assertEqual(self.student.post(url, {"title": "Student post", "body": "no"})["status"], 403)
        self.assertEqual(self.teacher.post(url, {"title": "Reminder", "body": "Read <script>notes</script>"}, use_csrf=False)["status"], 403)
        self.assertEqual(self.teacher.post(url, {"title": "Reminder", "body": "Read <script>notes</script>"})["status"], 303)
        announcement = self.row("SELECT * FROM announcements")
        page = self.student.get(f'/classes/{classroom["id"]}')["body"]
        self.assertIn(b"Reminder", page)
        self.assertIn(b"&lt;script&gt;", page)
        self.assertNotIn(b"<script>notes", page)
        self.assertEqual(self.teacher.post(f'/announcements/{announcement["id"]}/edit', {"title": "Updated", "body": "New details"})["status"], 303)
        self.assertIn(b"New details", self.student.get(f'/classes/{classroom["id"]}')["body"])
        self.storage.create_user("otherteacher", "password123", "teacher")
        outsider = Client(self.app)
        outsider.login("otherteacher")
        self.assertEqual(outsider.post(f'/announcements/{announcement["id"]}/delete')["status"], 404)
        self.assertEqual(self.teacher.get(f'/announcements/{announcement["id"]}/delete')["status"], 200)
        self.assertEqual(self.teacher.post(f'/announcements/{announcement["id"]}/delete')["status"], 303)
        self.assertNotIn(b"New details", self.student.get(f'/classes/{classroom["id"]}')["body"])
        self.assertEqual(self.row("SELECT COUNT(*) FROM announcements")[0], 1)
        self.assertEqual(self.teacher.post(f'/announcements/{announcement["id"]}/restore')["status"], 303)
        self.assertIn(b"New details", self.student.get(f'/classes/{classroom["id"]}')["body"])

    def test_shared_resources_visibility_and_restore(self):
        classroom, _ = self.setup_class()
        url = f'/classes/{classroom["id"]}/resources/new'
        self.assertEqual(self.student.post(url, {"title": "No"}, ("bad.txt", b"x"))["status"], 403)
        self.assertEqual(self.teacher.post(url, {"title": "Bad"}, ("bad.exe", b"x"))["status"], 400)
        self.assertEqual(self.teacher.post(url, {"title": "Large"}, ("big.txt", b"x" * (10 * 1024 * 1024 + 1)))["status"], 400)
        self.assertEqual(self.teacher.post(url, {"title": "Lesson notes", "description": "Read these"}, ("lesson.txt", b"private class resource"))["status"], 303)
        resource = self.row("SELECT * FROM class_resources")
        download_url = f'/resources/{resource["id"]}/download'
        self.assertEqual(self.student.get(download_url)["body"], b"private class resource")
        self.assertEqual(self.teacher.get(download_url)["body"], b"private class resource")
        self.assertIn(b"Lesson notes", self.student.get(f'/classes/{classroom["id"]}')["body"])
        self.storage.create_user("outsider", "password123", "student")
        outsider = Client(self.app)
        outsider.login("outsider")
        self.assertEqual(outsider.get(download_url)["status"], 404)
        outsider.post("/classes/join", {"code": classroom["join_code"]})
        self.assertEqual(outsider.get(download_url)["status"], 404)
        self.storage.create_user("otherteacher", "password123", "teacher")
        other_teacher = Client(self.app)
        other_teacher.login("otherteacher")
        self.assertEqual(other_teacher.get(download_url)["status"], 404)
        self.assertEqual(other_teacher.post(f'/resources/{resource["id"]}/delete')["status"], 404)
        self.assertEqual(self.student.post(f'/resources/{resource["id"]}/delete')["status"], 403)
        self.assertEqual(self.teacher.post(f'/resources/{resource["id"]}/delete', use_csrf=False)["status"], 403)
        self.assertEqual(self.teacher.post(f'/resources/{resource["id"]}/delete')["status"], 303)
        self.assertEqual(self.student.get(download_url)["status"], 404)
        self.assertNotIn(b"Lesson notes", self.student.get(f'/classes/{classroom["id"]}')["body"])
        self.assertTrue((self.storage.upload_dir / resource["file_path"]).exists())
        self.assertEqual(self.teacher.post(f'/resources/{resource["id"]}/restore')["status"], 303)
        self.assertEqual(self.student.get(download_url)["body"], b"private class resource")

    def test_database_initialization_is_idempotent(self):
        self.storage.initialize()
        self.storage.initialize()
        self.assertEqual(self.row("SELECT username FROM users WHERE username = ?", ("teacher",))[0], "teacher")
        self.assertEqual(self.row("SELECT COUNT(*) FROM announcements")[0], 0)
        self.assertEqual(self.row("SELECT COUNT(*) FROM class_resources")[0], 0)
        self.assertFalse(self.row(
            """SELECT EXISTS (SELECT 1 FROM pg_namespace n CROSS JOIN LATERAL aclexplode(n.nspacl) a
                              WHERE n.nspname = ? AND a.grantee = 0 AND a.privilege_type = 'USAGE')""",
            (self.storage.schema,),
        )[0])

    def test_connection_uses_tls_when_required(self):
        if self.storage.sslmode == "disable":
            self.skipTest("TLS is disabled for this local test server")
        with closing(self.storage.connect()) as db:
            self.assertTrue(db.connection.pgconn.ssl_in_use)

    def test_initialization_revokes_browser_role_access(self):
        with closing(self.storage.connect()) as db:
            roles = db.execute(
                "SELECT rolname FROM pg_catalog.pg_roles WHERE rolname IN ('anon', 'authenticated')"
            ).fetchall()
            if not roles:
                self.skipTest("Supabase browser roles are not present in this test database")
            for role in roles:
                db.connection.execute(
                    sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                        sql.Identifier(self.storage.schema), sql.Identifier(role["rolname"])
                    )
                )
            db.commit()
        self.storage.initialize()
        for role in roles:
            self.assertFalse(self.row(
                "SELECT has_schema_privilege(?, ?, 'USAGE')",
                (role["rolname"], self.storage.schema),
            )[0])

    def test_submission_grade_and_notification(self):
        classroom, _ = self.setup_class()
        activity, _ = self.create_activity(classroom)
        self.assertEqual(self.student.post(f'/activities/{activity["id"]}/submit',
                                           {"answer": "My answer"}, ("work.txt", b"example file"))["status"], 303)
        submission = self.row("SELECT * FROM submissions")
        self.assertEqual(submission["is_late"], 0)
        self.assertEqual(self.row("SELECT COUNT(*) FROM notifications")[0], 1)
        download = self.teacher.get(f'/submissions/{submission["id"]}/file')
        self.assertEqual(download["body"], b"example file")
        self.assertIn("attachment", download["headers"]["Content-Disposition"])
        self.assertEqual(self.student.post(f'/activities/{activity["id"]}/submit', {"answer": "second"})["status"], 403)
        self.assertEqual(self.teacher.post(f'/submissions/{submission["id"]}/review', {"grade": "101"})["status"], 400)
        self.assertEqual(self.teacher.post(f'/submissions/{submission["id"]}/review', {"grade": "87.5", "comments": "Well done"})["status"], 303)
        page = self.student.get(f'/activities/{activity["id"]}')["body"]
        self.assertIn(b"87.5", page)
        self.assertIn(b"Well done", page)
        self.assertIn(b"Returned", page)
        notification = self.row("SELECT * FROM notifications")
        self.assertEqual(self.teacher.post(f'/notifications/{notification["id"]}/read')["status"], 303)
        self.assertEqual(self.row("SELECT is_read FROM notifications")[0], 1)

    def test_resubmission_history_and_upload_validation(self):
        classroom, _ = self.setup_class()
        activity, _ = self.create_activity(classroom, allow_resubmit="yes")
        url = f'/activities/{activity["id"]}/submit'
        self.assertEqual(self.student.post(url, {"answer": ""}, ("bad.exe", b"file"))["status"], 400)
        self.assertEqual(self.student.post(url, {"answer": "Version one"})["status"], 303)
        first = self.row("SELECT * FROM submissions")
        self.teacher.post(f'/submissions/{first["id"]}/review', {"grade": "50", "comments": "Revise"})
        self.assertEqual(self.student.post(url, {"answer": "Version two"})["status"], 303)
        body = self.student.get(f'/activities/{activity["id"]}')["body"]
        self.assertIn(b"Version one", body)
        self.assertIn(b"Version two", body)
        self.assertIn(b"Revise", body)
        self.assertIn(b"Awaiting review", body)
        self.assertEqual(self.row("SELECT COUNT(*) FROM submissions")[0], 2)
        self.assertEqual(self.row("SELECT COUNT(*) FROM notifications")[0], 2)

    def test_upload_size_limit(self):
        classroom, _ = self.setup_class()
        activity, _ = self.create_activity(classroom)
        response = self.student.post(f'/activities/{activity["id"]}/submit', {},
                                     ("large.txt", b"x" * (10 * 1024 * 1024 + 1)))
        self.assertEqual(response["status"], 400)
        self.assertEqual(self.row("SELECT COUNT(*) FROM submissions")[0], 0)
        self.assertEqual(list(self.storage.upload_dir.iterdir()), [])

    def test_deadline_edit_and_soft_delete_restore(self):
        classroom, _ = self.setup_class()
        past = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
        activity, values = self.create_activity(classroom, deadline=past)
        self.assertIn(b"Overdue", self.student.get("/dashboard")["body"])
        self.student.post(f'/activities/{activity["id"]}/submit', {"answer": "Late answer"})
        self.assertEqual(self.row("SELECT is_late FROM submissions")[0], 1)
        values["deadline"] = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
        self.assertEqual(self.teacher.post(f'/activities/{activity["id"]}/edit', values)["status"], 303)
        self.assertEqual(self.row("SELECT is_late FROM submissions")[0], 0)
        self.assertEqual(self.teacher.post(f'/activities/{activity["id"]}/delete')["status"], 303)
        self.assertEqual(self.student.get(f'/activities/{activity["id"]}')["status"], 404)
        self.assertEqual(self.row("SELECT COUNT(*) FROM submissions")[0], 1)
        self.assertEqual(self.teacher.post(f'/activities/{activity["id"]}/restore')["status"], 303)
        self.assertEqual(self.student.get(f'/activities/{activity["id"]}')["status"], 200)

    def test_html_escaping_and_file_access(self):
        classroom, _ = self.setup_class()
        activity, _ = self.create_activity(classroom, title="<script>alert(1)</script>")
        page = self.student.get(f'/activities/{activity["id"]}')["body"]
        self.assertIn(b"&lt;script&gt;", page)
        self.assertNotIn(b"<script>alert", page)
        self.student.post(f'/activities/{activity["id"]}/submit', {}, ("work.txt", b"private"))
        submission = self.row("SELECT * FROM submissions")
        self.storage.create_user("stranger", "password123", "student")
        stranger = Client(self.app)
        stranger.login("stranger")
        self.assertEqual(stranger.get(f'/submissions/{submission["id"]}/file')["status"], 404)

    def test_simultaneous_submission_is_not_a_resubmission_bypass(self):
        classroom, _ = self.setup_class()
        activity, _ = self.create_activity(classroom)
        copies = []
        for _ in range(2):
            client = Client(self.app)
            client.cookie, client.csrf = self.student.cookie, self.student.csrf
            copies.append(client)
        url = f'/activities/{activity["id"]}/submit'
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda c: c.post(url, {"answer": "My work"})["status"], copies))
        self.assertEqual(sorted(results), [303, 403])
        self.assertEqual(self.row("SELECT COUNT(*) FROM submissions")[0], 1)

    def test_real_local_http_server(self):
        with make_server("127.0.0.1", 0, self.app, server_class=ThreadedServer, handler_class=QuietHandler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urlopen(f"http://127.0.0.1:{server.server_port}/login", timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn(b"Sign in to Classwork", response.read())
                with urlopen(f"http://127.0.0.1:{server.server_port}/static/style.css", timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn(b"color-scheme", response.read())
            finally:
                server.shutdown()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
