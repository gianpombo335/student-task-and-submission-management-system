# Testing

## Automated tests

Install the dependencies, then run:

```powershell
python -m unittest -v
```

Without `STMS_TEST_DATABASE_URL`, the database integration tests are skipped; unit and progress-tracker tests still run.

For the full suite, use a **separate disposable PostgreSQL database**, never the live classroom database. Set its URI in the terminal before running:

```powershell
$env:STMS_TEST_DATABASE_URL = "postgresql://USER:PASSWORD@HOST:PORT/DATABASE"
python -m unittest -v
```

The database role must be able to create schemas. Each integration test creates and removes its own randomly named `stms_test_...` schema. Tests do not use the application's `stms` schema, but still must only be run against a test database. For a disposable local PostgreSQL server without TLS, set `$env:STMS_TEST_SSLMODE = "disable"` for the tests only. The application always requires TLS.

Latest run: **27 tests passed** on Windows with Python 3.15.2 and a temporary local PostgreSQL 17 server using TLS and simulated Supabase browser roles. This covered initialization, case-insensitive authentication, authorization, uploads, grading, concurrent submissions, local HTTP, and progress tracking. An actual Supabase connection has not yet been tested.

## Manual checks still required

- Create a Supabase project and verify the session-pooler URI, TLS connection, and initial setup.
- Test LAN access from another device and responsive keyboard navigation.
- Test backup and restore of matching Supabase data and local uploads.
