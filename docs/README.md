# Classwork — Student Task and Submission Management System

Classwork is a local-network classroom application for teachers to manage activities and students to submit their work. The Python server connects to a Supabase PostgreSQL database; uploaded files remain on the server computer.

## Objectives

- Give teachers a clear view of classroom activities and submission progress.
- Help students find tasks, meet deadlines, submit work, and view feedback.
- Keep uploaded files on a computer controlled by the school or team.

## Features

- Teacher and student accounts with role-based access.
- Student registration, class codes, and teacher-approved enrollment.
- Dedicated class pages with members, announcements, shared files, and class-specific activities.
- Assignments, quizzes, projects, and other activities assigned to a class or selected students.
- Deadlines, task search and status filters, upcoming and overdue reminders.
- Written answers and local file uploads; optional teacher-controlled resubmission.
- Submission tracking and history, grades, feedback, and teacher notifications.
- Activity deletion with retained records and a restore option.
- Responsive, keyboard-accessible, server-rendered pages.
- Automatic project progress tracking in `progress.md`.

See [FEATURES.md](FEATURES.md) for the full feature list and [SYSTEM-DESIGN.md](SYSTEM-DESIGN.md) for design details.

## Technologies

- Python 3.10 or newer and the `psycopg` PostgreSQL driver.
- Supabase PostgreSQL database and local upload directory.
- Server-rendered HTML and local CSS; no CDN or JavaScript dependency.
- A small threaded WSGI web server for a trusted local network.

## Setup and run

1. Create a project at [supabase.com](https://supabase.com/) and save its database password securely. Wait for the project to finish provisioning.

2. Open the project's **Connect** dialog. Under connection strings, choose **Session pooler** and copy the **PostgreSQL URI**. This is a `postgresql://...` database connection string, not the project URL or an API key. The session pooler supports IPv4 networks; do not use the transaction pooler for this application.

3. Install Python 3.10 or newer on the host computer. In a PowerShell terminal in the project directory, install the driver:

   ```powershell
   python --version
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   python -m pip install -r requirements.txt
   ```

   If PowerShell blocks activation, run `.\.venv\Scripts\python.exe` instead of `python` in the following commands (and use it for the pip command too).

4. Create a private configuration file:

   ```powershell
   if (-not (Test-Path .env)) { Copy-Item .env.example .env }
   notepad .env
   ```

   Replace the example after `STMS_DATABASE_URL=` with the complete connection string from step 2, including your database password. Replace Supabase's `[YOUR-PASSWORD]` placeholder; do not leave the brackets. If the password contains URI-reserved characters (such as `@`, `:`, `/`, `#`, or `%`), URL-encode the password before inserting it. For example, this command prompts without echoing it and prints its encoded form:

   ```powershell
   python -c "import getpass; from urllib.parse import quote; print(quote(getpass.getpass('Database password: '), safe=''))"
   ```

   The printed value is sensitive too. Do not share the URI, commit `.env`, or paste it into chat. An existing `STMS_DATABASE_URL` environment variable takes precedence over `.env`. The app requires an encrypted PostgreSQL connection.

5. Initialize the database and create a teacher account:

   ```powershell
   python app.py init-db
   python app.py create-teacher
   ```

   Enter the teacher's username and password when prompted. Passwords must contain 10–200 characters. Repeat the teacher creation command for additional teachers. There is no default account.

   Initialization creates tables in a private `stms` schema, not the Supabase public API schema. It is safe to run again; it does not erase its existing records. Do not expose that schema through the Supabase Data API or grant browser roles access. This is a **fresh database**: previous SQLite records are not imported or deleted. Existing local uploads are not automatically linked to the new database.

6. Start the server:

   ```powershell
   python app.py serve
   ```

   Open `http://127.0.0.1:8000` on the host. Press **Ctrl+C** in the terminal to stop the server.

7. To allow other devices on a **trusted private LAN**, instead start:

   ```powershell
   python app.py serve --host 0.0.0.0 --port 8000
   ```

   Find the host's private IPv4 address (on Windows, use `ipconfig`). On another device connected to the same network, visit `http://HOST_IP:8000`, replacing `HOST_IP` with that address. If necessary, allow inbound TCP port 8000 through the host firewall **for the private network only**. Keep the host awake and the server running.

### First classroom

1. The teacher signs in, creates a class, and shares its class code.
2. Each student registers, signs in, and requests to join with the code.
3. The teacher approves each request on the class page.
4. The teacher creates an activity, selects its audience, deadline, score, and resubmission setting.
5. Students submit answers or files. The teacher reviews and returns grades or feedback.
6. Students can open **My classes** to view their approved classrooms, members, announcements, and shared resources. Teachers can post announcements and upload resources from their class page.

The server computer's local time zone is used when entering deadlines. Deadlines and submission times are stored in UTC and displayed in the server's local time zone. Late submissions are accepted and marked late. Changing a deadline recalculates existing submissions' late indicators.

## Data and backups

Database records are stored in Supabase. The default `data/uploads/` directory contains uploaded files on the server and is excluded from Git. To use another local uploads location, set `STMS_DATA_DIR` or place `--data-dir PATH` **before** the command:

```powershell
python app.py --data-dir "C:\ClassworkData" serve
```

For a consistent backup, stop the server, take a PostgreSQL backup of the Supabase `stms` schema, and copy the local uploads directory at the same time. Use Supabase's backup/restore features if available on your plan, or a PostgreSQL backup tool such as `pg_dump`. Restore the matching database and uploads together. Check your Supabase plan's backup retention and availability; do not assume local files are backed up by Supabase. Protect all backups and the database URL: they contain or grant access to student data.

### Connection troubleshooting

- Ensure the project is active, the host has internet access, and `STMS_DATABASE_URL` contains the database URI and correct URL-encoded password. Reset the password in Supabase if necessary and update `.env`.
- Use the **session pooler** URI if the host cannot use the direct connection's IPv6 address. Check any Supabase network restrictions and firewall settings.
- If the app reports that the database is not initialized, run `python app.py init-db`. The connection's database role must be able to create the `stms` schema and tables.
- If the database becomes unavailable while the server is running, requests may return an error until the connection is restored. Uploaded files remain local.

## Project progress timeline

`progress.md` lists the initial features and records detected project-file changes with timestamps and inferred feature areas. Tracking starts automatically when `python app.py serve` runs. To track project changes without running the application server:

```powershell
python app.py track-progress
```

Leave that command running while working; press **Ctrl+C** to stop it. Only one tracker runs per project directory. If using a custom data directory, pass the same `--data-dir` option to both commands so it is excluded from tracking.

The tracker checks for changes approximately every two seconds. Its first run establishes a baseline; subsequent starts compare against the last saved snapshot and report differences observed while it was stopped. The log records detection time, not necessarily the original edit time. Multiple edits between checks may be combined, and an edit reverted before the next check cannot be recovered. The feature labels are best-effort classifications, not generated explanations of what changed; update the feature summary manually when needed. For privacy, the data directory must not be the project root.

The progress log, tracker state, Git internals, local data and uploads, caches, common environment/secret files, and database files are excluded. The tracker records file names and feature labels, not file contents. Its local snapshot and lock are ignored by Git; `progress.md` itself can be committed.

## Security and limitations

- Use only on a trusted private LAN. The built-in server uses HTTP, **not HTTPS**: passwords and submissions can be observed by someone monitoring the network. Do not expose it to the internet or use it on an untrusted network.
- The bundled server is intended for small local deployments, not a hardened production installation.
- Internet access and an active Supabase project are required. The database connection requires TLS encryption (`sslmode=require`), but does not verify the server certificate's identity. The local HTTP server does not use TLS.
- The PostgreSQL connection string grants server-side database access. Keep it private, restrict access to `.env`, and do not use it in browser code. The existing application—not Supabase Auth—handles user accounts and authorization.
- Passwords are salted and hashed; sessions, form checks, and role-based authorization protect normal access. Teacher accounts are created through the local command line, not student registration.
- Uploads are limited to 10 MiB and the extensions PDF, DOCX, TXT, PNG, JPG, and JPEG. Extensions are checked, but files are not malware-scanned. Open attachments with care.
- Notifications and reminders are in the application only; no email or push service is used.
- A quiz is an activity with instructions and submitted answers/files; there is no timed quiz engine or automatic marking.
- Deleted activities are hidden, not permanently erased, and can be restored from the class page.
- Deleted announcements and resources are also hidden and can be restored. Shared resources use the same file limits and extension checks as submissions.
- There is no self-service password reset or account-recovery email. Arrange account recovery with the local operator.

## Tests

```powershell
python -m unittest -v
```

Without additional configuration, PostgreSQL integration tests are skipped. To run them, see [TESTING.md](TESTING.md) and use a separate test database, never your live classroom database.
