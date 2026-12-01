import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import app
from stms.progress import ProgressTracker


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.log = self.root / "progress.md"
        self.log.write_text("# Project Progress\n", encoding="utf-8")
        (self.root / "stms").mkdir()
        self.web = self.root / "stms" / "web.py"
        self.web.write_text("def login():\n    return 1\n\ndef submit():\n    return 1\n", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_changes_and_private_data_exclusions(self):
        custom_data = self.root / "classroom"
        custom_data.mkdir()
        (custom_data / "student.txt").write_text("private student answer", encoding="utf-8")
        (self.root / ".env").write_text("SECRET=value", encoding="utf-8")
        (self.root / "old.txt").write_text("old", encoding="utf-8")
        tracker = ProgressTracker(self.root, data_dir=custom_data)
        self.assertEqual(tracker.scan(), [])
        self.web.write_text("def login():\n    return 1\n\ndef submit():\n    return 'private source content'\n", encoding="utf-8")
        (self.root / "old.txt").unlink()
        (self.root / "README.md").write_text("hello", encoding="utf-8")
        (custom_data / "student.txt").write_text("another private answer", encoding="utf-8")
        (self.root / ".env").write_text("SECRET=changed", encoding="utf-8")
        changes = tracker.scan()
        log = self.log.read_text(encoding="utf-8")
        self.assertEqual(len(changes), 3)
        self.assertIn("Submissions and resubmissions", log)
        self.assertIn("Deleted", log)
        self.assertIn("README.md", log)
        self.assertNotIn("private source content", log)
        self.assertNotIn("student.txt", log)
        self.assertNotIn(".env", log)
        self.assertEqual(tracker.scan(), [])

    def test_changes_while_stopped_are_detected_on_next_start(self):
        tracker = ProgressTracker(self.root)
        tracker.scan()
        (self.root / "notes.md").write_text("offline change", encoding="utf-8")
        restarted = ProgressTracker(self.root)
        self.assertIn("notes.md", "\n".join(restarted.scan()))
        self.assertEqual(restarted.scan(), [])

    def test_automatic_tracking_and_single_instance_lock(self):
        tracker = ProgressTracker(self.root, interval=0.05)
        tracker.scan()
        detected = threading.Event()
        original_scan = tracker.scan

        def record_scan():
            changes = original_scan()
            if any("watch.txt" in change for change in changes):
                detected.set()
            return changes

        tracker.scan = record_scan
        self.assertTrue(tracker.start())
        other = ProgressTracker(self.root, interval=0.05)
        try:
            self.assertFalse(other.start())
            (self.root / "watch.txt").write_text("new content", encoding="utf-8")
            self.assertTrue(detected.wait(5), "Tracker did not detect the file change")
        finally:
            tracker.stop()
        self.assertIn("watch.txt", self.log.read_text(encoding="utf-8"))
        self.assertTrue(other.start())
        other.stop()

    def test_server_starts_and_stops_tracker(self):
        with patch("sys.argv", ["app.py", "--data-dir", str(self.root / "classdata"), "serve"]), \
             patch("app.ProgressTracker") as tracker_class, patch("app.Storage"), \
             patch("app.Application"), patch("app.make_server") as make_server:
            tracker = tracker_class.return_value
            tracker.start.return_value = True
            server = make_server.return_value.__enter__.return_value
            server.serve_forever.side_effect = KeyboardInterrupt
            self.assertEqual(app.main(), 0)
            tracker.start.assert_called_once()
            tracker.stop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
