# Classwork — Student Task and Submission Management System

Classwork is a local-network classroom application for teachers to manage activities and students to submit their work. It runs without internet access, external services, third-party packages, or a separate web API.

## Objectives

- Give teachers a clear view of classroom activities and submission progress.
- Help students find tasks, meet deadlines, submit work, and view feedback.
- Keep classroom data on a computer controlled by the school or team.

## Features

- Teacher and student accounts with role-based access.
- Student registration, class codes, and teacher-approved enrollment.
- Assignments, quizzes, projects, and other activities assigned to a class or selected students.
- Deadlines, task search and status filters, upcoming and overdue reminders.
- Written answers and local file uploads; optional teacher-controlled resubmission.
- Submission tracking and history, grades, feedback, and teacher notifications.
- Activity deletion with retained records and a restore option.
- Responsive, keyboard-accessible, server-rendered pages.

See [FEATURES.md](FEATURES.md) for the full feature list and [SYSTEM-DESIGN.md](SYSTEM-DESIGN.md) for design details.

## Technologies

- Python 3.10 or newer, using only the Python standard library.
- SQLite database and local upload directory.
- Server-rendered HTML and local CSS; no CDN or JavaScript dependency.
- A small threaded WSGI web server for a trusted local network.

## Setup and run

1. Install Python on the computer that will host the application. Python must already be available when running offline. Verify it with:

   ```powershell
   python --version
   ```

2. In this project directory, initialize storage and create a teacher account:

   ```powershell
   python app.py init-db
   python app.py create-teacher
   ```

   Enter the teacher's username and password when prompted. Passwords must contain 10–200 characters. Repeat the teacher creation command for additional teachers. There is no default account.

3. Start the server:

   ```powershell
   python app.py serve
   ```

   Open `http://127.0.0.1:8000` on the host. Press **Ctrl+C** in the terminal to stop the server.

4. To allow other devices on a **trusted private LAN**, instead start:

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

The server computer's local time zone is used when entering deadlines. Deadlines and submission times are stored in UTC and displayed in the server's local time zone. Late submissions are accepted and marked late. Changing a deadline recalculates existing submissions' late indicators.

## Data and backups

The default `data/` directory contains `stms.sqlite3` and `uploads/`; it is excluded from Git. To use another location, set `STMS_DATA_DIR` or place `--data-dir PATH` **before** the command:

```powershell
python app.py --data-dir "C:\ClassworkData" serve
```

For a consistent backup, stop the server and copy the entire data directory, including both the database and uploads, to a protected location. To restore, stop the server and restore the whole directory together. Protect backups as they contain student work and account data.

## Security and limitations

- Use only on a trusted private LAN. The built-in server uses HTTP, **not HTTPS**: passwords and submissions can be observed by someone monitoring the network. Do not expose it to the internet or use it on an untrusted network.
- The bundled server is intended for small local deployments, not a hardened production installation.
- Passwords are salted and hashed; sessions, form checks, and role-based authorization protect normal access. Teacher accounts are created through the local command line, not student registration.
- Uploads are limited to 10 MiB and the extensions PDF, DOCX, TXT, PNG, JPG, and JPEG. Extensions are checked, but files are not malware-scanned. Open attachments with care.
- Notifications and reminders are in the application only; no email or push service is used.
- A quiz is an activity with instructions and submitted answers/files; there is no timed quiz engine or automatic marking.
- Deleted activities are hidden, not permanently erased, and can be restored from the class page.
- There is no self-service password reset or account-recovery email. Arrange account recovery with the local operator.

## Tests

```powershell
python -m unittest -v
```

See [TESTING.md](TESTING.md) for recorded results and outstanding manual checks.
