# Mario Bank API

A FastAPI Nigerian banking foundation for customer accounts and money movement. The service uses PostgreSQL in production (with SQLite as a zero-configuration local fallback), integer kobo internally, an auditable transaction ledger, PBKDF2-hashed PINs, and persisted expiring sessions. The frontend displays all amounts in Nigerian naira (NGN/₦).

## Setup

Python 3.10+ is required.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --reload
```

The API runs at `http://127.0.0.1:8000`. The banking frontend is available at `/app`; interactive documentation is available at `/docs` and `/redoc`.

## Storage and database setup

The database is selected by the `DATABASE_URL` environment variable:

- If `DATABASE_URL` is absent, the app creates/uses `bank.db` (SQLite), which is convenient for beginners.
- If `DATABASE_URL` is set, the app connects to PostgreSQL using psycopg 3. `postgres://...`, `postgresql://...`, and common `postgresql+psycopg://...` URLs are normalized automatically.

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

Schema initialization runs automatically at application startup. It creates the `users`, `transactions`, `sessions`, `notifications`, and `beneficiaries` tables and indexes, then adds missing profile and 2FA columns to an existing `users` table. Existing local `users.json` data is imported only when the selected database has no users. This startup migration is intentionally small and idempotent; use a dedicated migration tool before making future breaking schema changes.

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

## Storage and security

- `bank.db` is created automatically and is excluded from source control.
- Existing `users.json` data is imported once on first startup; PINs are hashed during migration.
- Money is stored as integer kobo to avoid floating-point rounding errors.
- Withdrawals and transfers use database transactions and conditional debits, preventing negative balances during concurrent requests.
- Login tokens are high-entropy opaque values. Only their SHA-256 digests are stored, and sessions expire after 24 hours.
- Changing a PIN invalidates all active sessions for that user.

The deposit endpoint remains a local/demo funding operation. A commercial product must connect it to a regulated payment provider and reconciliation process.

### Deployment limitations

- Render web-service filesystems are ephemeral. Use the linked PostgreSQL database; the SQLite fallback (`bank.db`) is suitable for local development only and can be lost on a redeploy.
- On an empty database, startup imports the fictional accounts in `users.json`, including the demo admin account. Remove or replace that file and create real administrative access before a production launch.
- The built-in deposit and two-factor flows are demonstrations, not regulated payments or production MFA. No live PostgreSQL credentials are included here, so a real database connection cannot be validated locally.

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
| GET | `/2fa/status` | token | Check demo 2FA status |
| POST | `/2fa/enable` | token | Generate a demo OTP challenge |
| POST | `/2fa/confirm` | token | Confirm and enable demo 2FA |
| POST | `/2fa/disable` | token | Disable demo 2FA with PIN |
| GET | `/admin/users` | admin | List users |
| GET | `/admin/metrics` | admin | Account and transaction metrics |
| POST | `/admin/accounts/{username}/status` | admin | Activate or suspend an account |

## Sample accounts

The legacy seed file contains fictional development accounts. Do not use them in production. An admin must activate newly registered accounts before login.

The optional two-factor feature is deliberately development-safe: it returns a short-lived OTP in the API response so the demo can be exercised without an SMS/email provider. It is not production MFA; use a standards-based authenticator or regulated identity provider before deploying.

## Commercial production roadmap

1. Add a dedicated migration tool, connection pooling, backups, and disaster recovery.
2. Introduce double-entry accounting, immutable audit events, idempotency keys, and reconciliation.
3. Add KYC/AML workflows, MFA, rate limiting, fraud monitoring, device/session management, and notifications.
4. Replace demo deposits with licensed payment/banking integrations.
5. Add customer, operations, compliance, and support applications with role-based permissions.
6. Add automated API, security, concurrency, integration, CI/CD, monitoring, and incident-response coverage.
