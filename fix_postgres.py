"""Convert stms/web.py from SQLite-era code to the project's PostgreSQL code.

Run from the project folder:  python fix_postgres.py
Makes a backup (stms/web.py.bak) first. Safe to run twice.
"""
import re
import shutil
import sys
from pathlib import Path

path = Path("stms/web.py")
if not path.exists():
    sys.exit("Run this from the project folder (the one that contains the stms folder).")

raw = path.read_bytes()
crlf = b"\r\n" in raw
text = raw.decode("utf-8").replace("\r\n", "\n")
shutil.copyfile(path, "stms/web.py.bak")

def sub(label, old, new, minimum=1):
    global text
    count = text.count(old)
    if count < minimum:
        print(f"  skipped (not found): {label}")
        return
    text = text.replace(old, new)
    print(f"  fixed x{count}: {label}")

sub("import sqlite3", "import sqlite3\n", "import psycopg\n")
sub("duplicate username error", "except sqlite3.IntegrityError:", "except psycopg.errors.UniqueViolation:")
sub("register insert", "VALUES (?, ?, 'student', ?)\"", "VALUES (?, ?, 'student', ?) RETURNING id\"")
sub("class insert", "VALUES (?, ?, ?, ?)\",\n                                 (req.user[\"id\"], name, code, now()))",
    "VALUES (?, ?, ?, ?) RETURNING id\",\n                                 (req.user[\"id\"], name, code, now()))")
sub("activity insert", "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)\"\"\"", "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id\"\"\"")
sub("submission insert", "VALUES (?, ?, ?, ?, ?, ?, ?)\"\"\"", "VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id\"\"\"")
sub("lastrowid", "cur.lastrowid", "cur.fetchone()[0]")
sub("sort by username", "ORDER BY u.username COLLATE NOCASE", "ORDER BY lower(u.username)")
sub("sort by class name", "ORDER BY c.name COLLATE NOCASE, c.id", "ORDER BY lower(c.name), c.id")
sub("late flag", "SET is_late = (submitted_at > ?) WHERE activity_id = ?",
    "SET is_late = CASE WHEN submitted_at > ? THEN 1 ELSE 0 END WHERE activity_id = ?")
sub("submit locking", "        if not req.db.in_transaction:\n            req.db.execute(\"BEGIN IMMEDIATE\")\n",
    "        req.db.execute(\"SELECT id FROM activities WHERE id = ? FOR UPDATE\", (activity_id,))\n")
sub("tasks() null parameter", "(? IS NULL OR c.id = ?)", "(CAST(? AS BIGINT) IS NULL OR c.id = ?)")

sub("database-unavailable handling",
    "        db = self.storage.connect()\n        req = None\n        try:\n            req = Request(environ, db)",
    "        try:\n            db = self.storage.connect()\n        except psycopg.Error:\n"
    "            body = b\"Database unavailable. Please contact the system operator.\"\n"
    "            start_response(\"503 Service Unavailable\", [\n"
    "                (\"Content-Type\", \"text/plain; charset=utf-8\"),\n"
    "                (\"Content-Length\", str(len(body))),\n"
    "                (\"Cache-Control\", \"no-store\"),\n"
    "            ])\n            return [body]\n        req = None\n        try:\n            req = Request(environ, db)")
sub("case-insensitive login", "SELECT * FROM users WHERE username = ?", "SELECT * FROM users WHERE lower(username) = lower(?)")

left = re.findall(r"sqlite3|lastrowid|NOCASE|BEGIN IMMEDIATE|in_transaction", text)
if left:
    print("STILL PRESENT:", sorted(set(left)))
else:
    print("No SQLite leftovers found.")


for needed in ("import psycopg", "psycopg.Error", "lower(username) = lower(?)", "FOR UPDATE", "CAST(? AS BIGINT)", "UniqueViolation"):
    print(("  ok: " if needed in text else "  MISSING: ") + needed)

out = text.replace("\n", "\r\n") if crlf else text
path.write_bytes(out.encode("utf-8"))
print("Done. Backup saved as stms/web.py.bak")