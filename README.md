# School Portal Backend

FastAPI + PostgreSQL backend for a preparatory school (Creche to JHS 3). It covers school setup, students, parents, academics and exams, fees, HR and payroll, attendance, communication, facilities, analytics and backups.

Interactive API docs are served at `/docs` when `ENVIRONMENT` is not `production`.

For a ready-made demo school with a login for every role (password `Demo1234`), run `python -m app.cli reset-dev-db --yes` and then `python -m app.cli demo-data` on a development database.

## Run it

### With Docker

```powershell
$env:POSTGRES_PASSWORD = "choose-a-strong-password"
$env:JWT_SECRET = "at-least-32-random-characters-go-here-please"
docker compose up -d --build
docker compose exec api python -m app.cli create-user --name "Proprietor" --role director --phone 0244000000
```

The container applies database migrations on start. `ENABLE_SCHEDULER` is on in the compose file, so SMS sending, fee reminders, the nightly backup and token cleanup all run by themselves.

### Without Docker

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -e ".[dev]"
copy .env.example .env
.\.venv\Scripts\alembic upgrade head
.\.venv\Scripts\python -m app.cli create-user --name "Proprietor" --role director --phone 0244000000
.\.venv\Scripts\python -m app.cli seed-defaults
.\.venv\Scripts\uvicorn app.main:app --reload
```

`seed-defaults` creates Creche, KG1-2, Basic 1-6, JHS 1-3 (each with a promotion path), the four houses and the standard subjects. The same thing is available from the API at `POST /admin/classes/seed-defaults`.

## Main settings

| Setting | Purpose |
| --- | --- |
| `DATABASE_URL` | Postgres connection (`postgresql+psycopg://...`) |
| `JWT_SECRET` | 32+ random characters. The app refuses to start without it |
| `SCHOOL_CODE` | Prefix for student index numbers, e.g. `JPS` gives `JPS260001` |
| `CORS_ORIGINS` | Comma separated web origins allowed to call the API |
| `ENABLE_SCHEDULER` | Runs background jobs inside the API process |
| `SMS_HTTP_URL`, `SMS_HTTP_API_KEY` | SMS gateway (see below) |
| `SMTP_*` | Email sending |
| `PAYMENT_WEBHOOK_SECRET` | Shared secret used to sign payment confirmations |
| `BIOMETRIC_DEVICE_KEYS` | Comma separated keys for attendance devices |
| `GDRIVE_CREDENTIALS_FILE`, `GDRIVE_FOLDER_ID` | Google Drive backups |

## Roles and access

Director, Headmaster, Teacher, Accountant, Parent and Student. Staff access is driven by a permission list per role (`GET /admin/roles`). Only the director can change it. The Admin module (`/admin/*`) is limited to the Director and Headmaster. Parents and students only reach their own children through `/portal/*`.

Teachers can only enter marks and attendance for classes and subjects they are assigned to (`/hr/assignments`, `/hr/sections/{id}/class-teacher`).

## How the main flows work

**Login.** `POST /auth/login` with phone number or email plus password. Phone numbers are accepted as `0244...`, `233244...` or `+233244...`. You get a 30 minute access token and a rotating refresh token. Five wrong passwords lock the account for 15 minutes. Reset and password change sign the user out everywhere. Parents get their login automatically when a child is admitted; the temporary password is returned once in the response and they must change it at first login.

**Admission to promotion.** Public form `POST /public/admissions`, tracked with `GET /public/admissions/track`. Staff move it through review, interview and accepted, then `POST /admissions/{id}/enroll` creates the student, an index number and the parent login. At year end `POST /students/promotion` moves every active pupil to the next class in one call (`dry_run: true` previews it, `exclude_student_ids` holds pupils back, JHS 3 become alumni, `/students/promotion/undo` reverses it).

**Results.** Classwork and tests are scored through `/assessments`, exams through `/exams`. `POST /results/compute` calculates class score and exam score with the school's weights (30/70 by default), grades, subject positions and overall positions (ties share a position). `POST /results/publish` makes the report card visible to parents and locks the scores. Report cards, transcripts and broadsheets come as JSON and PDF; the broadsheet also exports to Excel.

**Fees.** Set fee items and amounts per class and year, then `POST /fees/invoices/generate` bills every pupil in one call. Running it twice never double bills. Payments are applied to the oldest invoice first, can be partial, and receipts go out by SMS. Overpayments are refused at the counter. Concurrent payments cannot overpay an invoice.

**Online payments.** A parent starts a payment with `POST /portal/children/{id}/pay`. The payment stays pending until your payment provider calls `POST /payments/webhook/{provider}` with this JSON body and an `X-Signature` header holding the hex HMAC-SHA256 of the raw body, using `PAYMENT_WEBHOOK_SECRET`:

```json
{"reference": "ONL-...", "status": "success", "amount": 300.00, "provider_reference": "MTN-1"}
```

Repeated calls are safe. A mismatched amount is rejected. Extra money becomes a credit that is applied to the next invoice automatically.

**Offline marks for teachers.** The mobile app downloads `GET /sync/bootstrap` (its classes, pupils, assessments, grade scale) and keeps working without internet. Each mark it records gets a client generated UUID and a timestamp. When online again it sends everything to `POST /sync/scores`. The server applies each entry once, ignores replays, refuses invalid marks, and reports a `conflict` (without overwriting) if someone entered a newer mark meanwhile. Use `?since=` on bootstrap for small incremental refreshes. Assessments created offline carry a `client_id`, and later marks can point at it.

**Attendance.** Teachers mark a class (`/attendance/students`), or biometric devices post punches with an `X-Device-Key` header (`/attendance/biometric`). After the cut off time `/attendance/close-day` marks everyone without a record absent. Each absence sends one SMS to the parent. `/analytics/ges/attendance` shows each class and every pupil below the 95% GES line.

**Backups.** The nightly job runs `pg_dump`, stores the file in `BACKUP_DIR`, uploads it to Google Drive, and removes backups older than `BACKUP_RETENTION_DAYS` from both places. A failed upload keeps the local copy and is retried on the next run. Directors can run one on demand and see the status at `/admin/backups`. To restore: `pg_restore --clean --no-owner -d <database> <file>.dump`.

For Google Drive, create a service account, put its key file on the server, and share a **Shared Drive** folder with it (service accounts have no storage of their own in a normal My Drive). Alternatively provide an authorized user JSON from an OAuth refresh token. Set `GDRIVE_CREDENTIALS_FILE` and `GDRIVE_FOLDER_ID`.

**Messaging.** Everything that sends (absence alerts, receipts, reminders, bulk messages) goes to a queue first and is delivered by the scheduler, with 3 attempts. If `SMS_HTTP_URL` is empty messages are only logged, nothing is sent. The HTTP adapter posts `{"sender", "message", "recipients": [number]}` with the key in the `SMS_HTTP_API_KEY_HEADER` header; check it against your gateway's documentation and adjust `HttpGatewayProvider` in `app/services/notifications.py` if the format differs. Email uses SMTP. Push notifications are queued per registered device (`POST /auth/devices`); a Firebase sender still needs to be plugged in.

## Tests

```powershell
.\.venv\Scripts\pytest
.\.venv\Scripts\ruff check .
.\.venv\Scripts\ruff format .
```

Tests need an empty Postgres database named in `TEST_DATABASE_URL`. The suite rebuilds its schema from the Alembic migrations, so it also proves the migrations work. It covers the full flows above, concurrency (payments, last library copy, hostel beds, stock, index numbers), permissions for every endpoint, and a real `pg_dump` / `pg_restore --list` round trip.

## Known limits

- Money is returned as JSON numbers with two decimals; amounts are stored exactly in Postgres.
- PAYE bands and the SSNIT rates in `app/services/payroll.py` and `.env` are defaults. Have the accountant confirm them against current GRA and SSNIT rules.
- The BECE aggregate uses the four core subjects plus the best two others, grades 1 to 9 from the JHS grade scale (editable at `/admin/grade-scales/jhs`).
- Biometric devices must be able to send HTTP requests in the format of `POST /attendance/biometric`.
- There is no web or mobile front end in this repository.
