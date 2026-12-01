# Testing

## Automated results

Command: `python -m unittest -v`  
Environment: Windows, Python 3.15.2.  
Result: **18 tests passed**. Tests use temporary data and do not alter the application's normal database.

| Feature | Test scenario | Expected result | Actual result | Result |
|---|---|---|---|---|
| Authentication and CSRF | Register, verify password hashing, try duplicate username, wrong password, missing form token, and restricted page. | Invalid requests and unauthorized access are rejected; password is hashed. | Rejections and hash verification matched expectations. | Pass |
| Selected assignments | Enroll two students, assign to one, and access as another teacher/student. | Only the selected student and owning teacher can access the activity. | Authorized access succeeded; other access returned 404. | Pass |
| Whole-class assignment | Request enrollment after an activity exists, then obtain approval. | Pending student cannot access; approved student can. | Access changed from 404 to 200 after approval. | Pass |
| Submission, grading, notification | Submit a file and answer, reject an out-of-range grade, return feedback, read notification. | File is downloadable by the teacher; grade, feedback, and notification work. | All checks matched expectations. | Pass |
| Resubmission and history | Submit twice with resubmission enabled; reject an unsupported file extension. | Both versions and earlier feedback remain visible; invalid file is rejected. | Both versions remained; unsupported file returned 400. | Pass |
| Deadline and deletion | Submit late, extend deadline, delete, and restore activity. | Late flag updates; deletion hides work without removing records; restore returns access. | Flag and access changed as expected; record remained. | Pass |
| File access and HTML escaping | Display a script-like title and access a file as an unrelated student. | Text is escaped and unrelated student is denied. | Escaped text rendered; file access returned 404. | Pass |
| Upload size | Submit a file larger than 10 MiB. | Request rejected without storing a submission or file. | Request returned 400; no submission or file was saved. | Pass |
| Concurrent submissions | Submit twice simultaneously when resubmission is disabled. | Only one submission is accepted. | One request returned 303 and the other 403; one record exists. | Pass |
| Local HTTP server | Start the server on loopback and request the login page and stylesheet. | Both resources load over local HTTP. | Both returned HTTP 200. | Pass |
| Student class pages | Open classes as approved and pending students; inspect members, selected tasks, and filters. | Approved students see only permitted information; pending students cannot open the page. | Navigation, visibility, and filtering matched expectations. | Pass |
| Announcements | Create, edit, delete, and restore an announcement; try unauthorized changes and HTML input. | Only the owning teacher can manage posts; students see safe, active content. | Permissions, escaping, deletion, and restoration matched expectations. | Pass |
| Shared class resources | Upload, download, delete, and restore a resource; try oversized and disallowed files and unauthorized access. | Only approved students and the owning teacher can download active resources. | File validation, access checks, and restoration matched expectations. | Pass |
| Existing database | Open an existing database twice after adding the new tables. | Existing records remain and new tables are created safely. | Existing user remained; both new tables were available. | Pass |
| Progress change log | Modify, add, and delete project files while changing excluded data. | The log records feature areas without recording private file contents or data paths. | Project changes were logged; excluded paths and contents were absent. | Pass |
| Progress after restart | Change a project file after saving a baseline, then restart tracking. | The difference is recorded once. | The change appeared once in the log. | Pass |
| Automatic progress tracking | Run a tracker and attempt to start another for the same project. | File changes are detected and only one tracker holds the lock. | Detection succeeded; the second tracker was refused until the lock was released. | Pass |
| Server tracker integration | Start and stop the server with mocked server and tracker objects. | Server startup and shutdown start and stop tracking. | Both tracker calls were made as expected. | Pass |

## Manual checks still required

| Feature | Test scenario | Expected result | Actual result | Result |
|---|---|---|---|---|
| LAN access | Open the host's private address from a second device on the same network. | Login page loads and classroom workflows work. | Not run. | Not run |
| Offline operation | Disconnect the LAN from the internet and complete a classroom workflow. | All features work without external connections. | Not run. | Not run |
| Responsive interface | Use the application on phone and desktop screen sizes, including keyboard navigation. | Forms and controls remain usable and readable. | Not run. | Not run |
| Backup and restore | Stop the server, copy data, restore it, and reopen a submitted file. | Database and file are restored together. | Not run. | Not run |

Update actual results and pass/fail status when these checks are performed.
