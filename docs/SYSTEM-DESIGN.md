# System Design

## Architecture

A browser sends ordinary HTML form requests to a Python WSGI server on the LAN. The server renders HTML, checks permissions, and connects over TLS to Supabase PostgreSQL. Uploaded files and CSS remain local. The server uses psycopg; no browser-facing Supabase API or Supabase Auth is used.

## User roles

- **Teacher:** created by a local operator; owns classes, approves enrollment, manages activities, views submissions, and returns grades and feedback.
- **Student:** self-registers; requests class membership and accesses only approved classes and activities assigned to them.

Teachers cannot access another teacher's classes or activities. Students cannot access other students' submissions.

## Workflow

1. An operator initializes storage and creates a teacher account.
2. A teacher creates a class and gives its code to students.
3. Students register and request to join; the teacher approves each request.
4. The teacher creates an activity for the class or selected approved students.
5. Students view instructions, submit text and/or files, and resubmit only if enabled.
6. Teachers receive in-app notifications, review versions, and return grades or feedback.
7. Students see the latest status and may inspect previous versions and their feedback.
8. Approved students can open the class page to see members, their own assigned activities, announcements, and shared resources. Teachers manage announcements and resources from their class page.

Whole-class activities automatically include students approved later. Selected-student activities do not. Changes to an activity's audience can remove a student's access, but earlier submission records remain available to the teacher.

## Main modules

| Module | Responsibility |
|---|---|
| Command line (`app.py`) | Initialize storage, create teacher accounts, and start the server. |
| Storage (`stms/storage.py`) | PostgreSQL schema and connections, password hashing, account creation, and local file storage. |
| Web application (`stms/web.py`) | Sessions, authorization, forms, dashboards, classes, activities, submissions, grading, and notifications. |
| Presentation (`stms/static/style.css`) | Local responsive styling. |
| Progress tracking (`stms/progress.py`) | Monitor project files and append timestamped feature-area entries to `progress.md`. |
| Tests (`tests/`) | Automated workflow, access control, concurrency, and local HTTP checks. |

## Entities

| Entity | Important fields and relationships |
|---|---|
| `users` | Username, password hash, role; owns classes or submits work. |
| `sessions` | Hashed session token, user, form token, expiry. |
| `classes` | Teacher owner, name, unique join code. |
| `enrollments` | Class and student pair; pending or approved. |
| `activities` | Class, title, type, instructions, deadline, maximum score, audience, resubmission setting, deletion time. |
| `activity_targets` | Selected students for an individual-target activity. |
| `submissions` | Activity, student, answer, local file reference, timestamp, late flag; one row per version. |
| `feedback` | Submission version, optional grade, comments, return time. |
| `notifications` | Teacher, submission version, read status, creation time. |
| `announcements` | Class, title, message, creation/update timestamps, deletion time. |
| `class_resources` | Class, title, description, local file reference, original file name, creation/deletion timestamps. |

Uploads are stored separately from the database with generated names; access is checked before download. The `stms` PostgreSQL schema is private and must not be exposed to Supabase's browser API roles.

Class pages are accessible only to the owning teacher and approved students. Student pages show approved members' usernames but not pending requests, class codes, other students' submissions, or activities not assigned to the viewer. Announcements and resources can be soft-deleted and restored by the owning teacher.

## Status rules

- **Pending:** no current submission. If the deadline has passed, it is also overdue.
- **Submitted:** a latest version exists but has not been returned.
- **Returned:** the latest version has a published grade or feedback.
- **Late:** a submitted version arrived after the deadline. The late filter also includes overdue work with no submission.

Returning feedback on an earlier version does not mark a newer version returned. Editing a deadline recalculates late flags. The teacher dashboard counts a submission once per currently assigned student/activity pair, not once per historical version; pending includes overdue work.

## Deletion and protection

Deleting an activity sets a deletion timestamp and hides it from active views; its records are retained for restoration. Passwords are salted and hashed, sessions use random tokens, forms use CSRF tokens, and database queries use parameters. The local HTTP server does not provide transport encryption; see the README's LAN security limitations.

## Progress tracking

The server starts a background tracker; `python app.py track-progress` runs it independently. The tracker compares project-file hashes to a locally saved snapshot, appends detected additions, updates, and deletions to `progress.md`, and uses known function names to infer feature areas when possible. A project-local lock prevents simultaneous trackers. It excludes classroom data, uploads, its own files, common secrets, and generated directories; it does not record file contents. Timestamps represent detection time. See the README for polling and offline limitations.
