import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import psycopg

from stms.storage import Connection, Row, Storage, database_url, hash_password, verify_password
from stms.web import Application


class StorageUnitTests(unittest.TestCase):
    def test_database_url_reads_file_and_environment_takes_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text(
                "# connection\nSTMS_DATABASE_URL=postgresql://file/example\n", encoding="utf-8"
            )
            with patch("stms.storage.__file__", str(root / "stms" / "storage.py")):
                with patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(database_url(), "postgresql://file/example")
                with patch.dict(os.environ, {"STMS_DATABASE_URL": "postgresql://env/example"}):
                    self.assertEqual(database_url(), "postgresql://env/example")

    def test_missing_configuration_is_clear(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch("stms.storage.database_url", return_value=""):
            with self.assertRaisesRegex(ValueError, "STMS_DATABASE_URL"):
                Storage(directory)

    def test_schema_is_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "schema"):
                Storage(directory, url="postgresql://example", schema="stms; DROP SCHEMA public")

    def test_parameters_are_passed_separately(self):
        driver = Mock()
        connection = Connection(driver)
        connection.execute("SELECT * FROM users WHERE username = ?", ("' OR 1=1 --",))
        driver.execute.assert_called_once_with(
            "SELECT * FROM users WHERE username = %s", ("' OR 1=1 --",)
        )

    def test_rows_support_names_and_positions(self):
        row = Row([("id", 12), ("username", "student")])
        self.assertEqual(row["username"], "student")
        self.assertEqual(row[0], 12)

    def test_password_hashing(self):
        hashed = hash_password("password123")
        self.assertTrue(verify_password("password123", hashed))
        self.assertFalse(verify_password("not-password", hashed))

    def test_database_outage_returns_a_safe_response(self):
        storage = Mock()
        storage.connect.side_effect = psycopg.OperationalError("private connection details")
        app = Application(storage)
        response = {}

        def start_response(status, headers):
            response["status"] = status
            response["headers"] = dict(headers)

        body = b"".join(app({}, start_response))
        self.assertEqual(response["status"], "503 Service Unavailable")
        self.assertNotIn(b"private connection details", body)
        self.assertEqual(int(response["headers"]["Content-Length"]), len(body))
