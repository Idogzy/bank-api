# Mario Bank API

A FastAPI Nigerian banking foundation for customer accounts and money movement. The service uses PostgreSQL in production (with SQLite as a zero-configuration local fallback), integer kobo internally, an auditable transaction ledger, PBKDF2-hashed PINs, and persisted expiring sessions. The frontend displays all amounts in Nigerian naira (NGN/₦).

## Setup

Python 3.10+ is required.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -r requirements-dev.txt  # optional: test dependencies
uvicorn main:app --reload
```

The API runs at `http://127.0.0.1:8000`. The banking frontend is available at `/app`; interactive documentation is available at `/docs` and `/redoc`.

## Storage and database setup

The database is selected by the `DATABASE_URL` environment variable:

- If `DATABASE_URL` is absent, the app creates/uses `bank.db` (SQLite), which is convenient for beginners.
- If `DATABASE_URL` is set, the app connects to PostgreSQL using psycopg 3. `postgres://...`, `postgresql://...`, and common `postgresql+psycopg://...` URLs are normalized automatically.

On a new database, registration creates a pending customer account. Configure an initial administrator through environment variables before starting the service:

```bash
export BOOTSTRAP_ADMIN_USERNAME=bankadmin
export BOOTSTRAP_ADMIN_NAME="Bank Administrator"
export BOOTSTRAP_ADMIN_PIN=7391
uvicorn main:app --reload
```

All three values must be set together. The account is created only if that username does not already exist. Use a unique PIN, keep it in a secrets manager or local environment (never source control), and remove the bootstrap variables after initialization. The administrator can then activate registered accounts from `/admin` or the admin API.

For a hosted PostgreSQL database:

1. Create a database on [Neon](https://neon.tech), [Supabase](https://supabase.com), or a Render PostgreSQL instance.
2. Copy its pooled or direct connection string (including the password).
3. Set `DATABASE_URL` in the service's environment variables; do not put it in source code or commit it.
4. Install dependencies and start the service:

```bash
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port "${PORT:-8000}"
```

For Render, use `uvicorn main:app --host 0.0.0.0 --port $PORT` as the **Start Command**, and add `DATABASE_URL` under **Environment Variables**. Render PostgreSQL, Neon, and Supabase may require SSL parameters in their URL; keep the provider-generated URL unchanged.

Schema initialization runs automatically at application startup. It creates the `users`, `transactions`, `sessions`, `notifications`, `beneficiaries`, and authentication-attempt tables and indexes, then adds missing profile and 2FA columns to an existing `users` table. This startup migration is intentionally small and idempotent; use a dedicated migration tool before making future breaking schema changes.

## Running and testing

Start the API with `uvicorn main:app --reload`. Visit `/app` for the frontend, `/docs` for interactive API documentation, `/health/live` for liveness, and `/health/ready` for database readiness.

Run tests in an isolated temporary SQLite database (the suite never opens `bank.db`):

```bash
pip install -r requirements-dev.txt
pytest -q
```

GitHub Actions runs this suite for pushes and pull requests.

## Deploy on Render

This repository includes a `render.yaml` Blueprint that creates a Python web service and a linked Render PostgreSQL database.

1. Push this repository to GitHub (including `render.yaml`).
2. In the [Render dashboard](https://dashboard.render.com/), choose **New → Blueprint** and connect the repository.
3. Select `render.yaml`, review the generated `mario-bank-api` service and `mario-bank-db` database, then apply the Blueprint.
4. Render injects the database connection string into the service as `DATABASE_URL`; do not add a password to the repository or to `render.yaml`.
5. Wait for the first deploy to finish. Render should report the service healthy at `/health/ready`.
6. Open `/app` for the banking frontend, `/docs` for the API documentation, and `/health/ready` to verify database readiness.

The Blueprint uses `pip install -r requirements.txt` to build and
`uvicorn main:app --host 0.0.0.0 --port $PORT` to start. To configure services manually instead, create a Render PostgreSQL database, create a Python web service with those same commands, and link its connection string to the service's `DATABASE_URL` environment variable.

## Deploy on Vercel

Vercel uses its native Python runtime to serve the FastAPI application exported as `main:app`. The repository pins Python 3.12 and configures that entrypoint. In the Vercel project settings, use the FastAPI framework preset (or automatic detection) and remove any legacy `@vercel/python` builder or runtime override. SQLite remains available for local development and tests, but Vercel startup fails with a clear error unless `DATABASE_URL` is configured.

Before deploying, create a PostgreSQL database with a provider such as Neon or Supabase, then add its provider-generated connection string as `DATABASE_URL` in the Vercel project's **Settings > Environment Variables**. Configure it for every environment that will receive deployments (Production, Preview, and Development as applicable), then redeploy. Keep the connection string secret and use PostgreSQL; Vercel's serverless filesystem is not persistent database storage.

## Storage and security

- `bank.db` is created automatically and is excluded from source control.
- No seeded credentials or account database are distributed with the application.
- Money is stored as integer kobo to avoid floating-point rounding errors.
- Deposits, withdrawals, and transfers update balances and ledger/notification rows in database transactions; conditional debits prevent negative balances during concurrent requests.
- Login tokens are high-entropy opaque values. Only their SHA-256 digests are stored, and sessions expire after 24 hours.
- Login, PIN, 2FA verification, and 2FA email issuance are rate limited per username, operation, and client IP.
- The frontend keeps the bearer token in tab-scoped `sessionStorage` and migrates/removes the prior `localStorage` token on load. This limits persistence across browser sessions but does not prevent same-origin JavaScript from reading it.
- Changing a PIN invalidates all active sessions for that user. Sessions expire after 24 hours; logout revokes the current token and account suspension revokes all sessions.
- Email 2FA challenge codes are generated with Python's cryptographically secure `secrets` module. The database stores a per-code salted PBKDF2 hash, purpose, expiry, and failed-attempt count; codes expire after ten minutes, are single-use, and are invalidated after five incorrect attempts. Codes are sent by SMTP and are never included in API responses.

The deposit endpoint remains a local/demo funding operation. A commercial product must connect it to a regulated payment provider and reconciliation process.

### Deployment limitations

- Render web-service filesystems are ephemeral. Use the linked PostgreSQL database; the SQLite fallback (`bank.db`) is suitable for local development only and can be lost on a redeploy.
- Existing records in a previously deployed database are retained. The demo `users.json` seed file has been removed; old local databases are not automatically imported.
- The built-in deposit and email-based two-factor flows are demonstrations, not regulated payments or production MFA. The account email address is not independently verified, and email security depends on the user's mailbox and the SMTP provider. Use a verified contact channel or standards-based authenticator for real accounts.
- Session tokens are bearer credentials accessible to same-origin JavaScript, even in `sessionStorage`; use HTTPS, a strict Content Security Policy, and secure, HttpOnly cookie sessions for a production deployment.
- Rate limiting is stored in the application database and keyed by client IP; it is not distributed abuse detection and can be evaded through multiple IPs. Add edge throttling, monitoring, and alerting before deployment.
- The schema initializer is not a replacement for production migrations, and the ledger is not a double-entry accounting system with idempotency/reconciliation.

## Endpoints

| Method | URL | Auth | Description |
|---|---|---|---|
| GET | `/` | - | Service information |
| GET | `/health/live` | - | Process liveness check |
| GET | `/health/ready` | - | PostgreSQL/SQLite readiness check |
| GET | `/app` | - | Banking frontend |
| POST | `/login` | - | Create a 24-hour session |
| POST | `/register` | - | Create a pending account |
| GET | `/me` | token | Current profile |
| GET | `/balance` | token | Current balance |
| POST | `/deposit` | token | Demo deposit |
| POST | `/withdraw` | token | Withdraw with PIN |
| POST | `/transfer` | token | Transfer with PIN |
| GET | `/transactions` | token | Searchable, filterable, paginated ledger history |
| GET | `/transactions/{reference}` | token | Transaction detail |
| GET | `/transactions/export` | token | Filtered transaction CSV export |
| GET | `/statement` | token | Download account statement CSV |
| POST | `/change-pin` | token | Change PIN and revoke sessions |
| POST | `/logout` | token | Revoke current session |
| PATCH | `/me` | token | Update profile details |
| GET | `/notifications` | token | Persisted in-app notifications |
| POST | `/notifications/{id}/read` | token | Mark a notification read |
| GET | `/beneficiaries` | token | List saved beneficiaries |
| POST | `/beneficiaries` | token | Add a beneficiary |
| PUT | `/beneficiaries/{id}` | token | Rename a beneficiary |
| DELETE | `/beneficiaries/{id}` | token | Remove a beneficiary |
| GET | `/2fa/status` | token | Check email 2FA status |
| POST | `/2fa/enable` | token | Send an email OTP for enrollment or login |
| POST | `/2fa/confirm` | token | Confirm and enable email 2FA |
| POST | `/2fa/disable` | token | Disable email 2FA with PIN |
| GET | `/admin/users` | admin | List users |
| GET | `/admin/metrics` | admin | Account and transaction metrics |
| POST | `/admin/accounts/{username}/status` | admin | Activate or suspend an account |

## Email two-factor demo

Email 2FA requires an account email address and SMTP settings in the service environment. Example settings (use provider-issued credentials and a secrets manager):

```bash
export SMTP_HOST=smtp.example.test
export SMTP_PORT=587
export SMTP_USERNAME=mailer@example.test
export SMTP_PASSWORD='provider-issued-secret'
export SMTP_FROM=mailer@example.test
```

The service sends short-lived codes by email; it never returns them in API responses or logs them. Set an email address under **Settings** before enabling 2FA. During enrollment, choose **Enable email 2FA**, retrieve the code from the mailbox, and enter it to confirm. After enrollment, entering a valid username and PIN at sign-in automatically sends the login code; the authenticated settings page can also request one. The code expires after ten minutes, is single-use, and five incorrect attempts invalidate it. If SMTP is missing or unavailable, code delivery fails with an error and no challenge remains usable.

This is not production MFA: email addresses are not verified independently, email accounts may be weaker than dedicated authenticators, and SMS/email delivery is vulnerable to mailbox compromise and provider outages. Use a verified channel or standards-based authenticator with production-grade recovery, monitoring, and rate limiting before handling real accounts.

## Commercial production roadmap

1. Add a dedicated migration tool, connection pooling, backups, and disaster recovery.
2. Introduce double-entry accounting, immutable audit events, idempotency keys, and reconciliation.
3. Add KYC/AML workflows, MFA, rate limiting, fraud monitoring, device/session management, and notifications.
4. Replace demo deposits with licensed payment/banking integrations.
5. Add customer, operations, compliance, and support applications with role-based permissions.
6. Expand API, security, concurrency, integration, CI/CD, monitoring, and incident-response coverage.
