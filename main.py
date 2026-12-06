from __future__ import annotations

import hashlib
import hmac
import io
import csv
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

BASE_DIR = Path(__file__).parent
DB_FILE = BASE_DIR / "bank.db"
SESSION_TTL_SECONDS = 60 * 60 * 24
AUTH_FAILURE_LIMIT = 5
AUTH_LOCK_SECONDS = 15 * 60
OTP_TTL_SECONDS = 10 * 60
OTP_MAX_ATTEMPTS = 5
OTP_HASH_ITERATIONS = 200_000
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

try:
    import psycopg
    from psycopg.rows import dict_row
    POSTGRES_INTEGRITY_ERRORS = (psycopg.IntegrityError,)
except ImportError:  # psycopg is only needed when DATABASE_URL is configured.
    psycopg = None
    dict_row = None
    POSTGRES_INTEGRITY_ERRORS = ()
INTEGRITY_ERRORS = (sqlite3.IntegrityError,) + POSTGRES_INTEGRITY_ERRORS

@asynccontextmanager
async def lifespan(_: FastAPI):
    initialize_database()
    yield


app = FastAPI(
    title="Mario Bank API",
    version="2.0.0",
    description="A secure foundation for customer accounts and money movement.",
    lifespan=lifespan,
)


class LoginRequest(BaseModel):
    username: str = Field(min_length=3, max_length=50)
    pin: str = Field(pattern=r"^\d{4}$")
    otp: str | None = Field(default=None, pattern=r"^\d{6}$")


class RegisterRequest(BaseModel):
    name: str = Field(min_length=5, max_length=120)
    username: str = Field(min_length=3, max_length=50, pattern=r"^[a-zA-Z0-9_]+$")

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        words = value.split()
        if len(words) < 2 or any(len(word) < 3 for word in words):
            raise ValueError("Please enter a full name with at least 3 letters per name")
        return " ".join(words)


class AmountRequest(BaseModel):
    amount: Decimal = Field(gt=Decimal("0"), max_digits=14, decimal_places=2)
    description: str = Field(default="", max_length=200)


class WithdrawRequest(AmountRequest):
    pin: str = Field(pattern=r"^\d{4}$")


class TransferRequest(WithdrawRequest):
    account_number: str = Field(pattern=r"^7\d{9}$")


class ChangePinRequest(BaseModel):
    current_pin: str = Field(pattern=r"^\d{4}$")
    new_pin: str = Field(pattern=r"^\d{4}$")
    confirm_pin: str = Field(pattern=r"^\d{4}$")


class StatusRequest(BaseModel):
    status: str


class ProfileUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=5, max_length=120)
    email: str | None = Field(default=None, max_length=160)
    phone: str | None = Field(default=None, max_length=40)
    address: str | None = Field(default=None, max_length=240)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        if value is None:
            return value
        words = value.split()
        if len(words) < 2 or any(len(word) < 3 for word in words):
            raise ValueError("Please enter a full name with at least 3 letters per name")
        return " ".join(words)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str | None) -> str | None:
        if value is None:
            return value
        value = value.strip()
        if value and ("@" not in value or value.startswith("@") or value.endswith("@")
                      or any(character.isspace() for character in value)
                      or "." not in value.rsplit("@", 1)[-1]):
            raise ValueError("Please enter a valid email address")
        return value


class BeneficiaryRequest(BaseModel):
    account_number: str = Field(pattern=r"^7\d{9}$")
    nickname: str = Field(min_length=1, max_length=80)

    @field_validator("nickname")
    @classmethod
    def validate_nickname(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Nickname cannot be empty")
        return value


class BeneficiaryUpdateRequest(BaseModel):
    nickname: str = Field(min_length=1, max_length=80)

    @field_validator("nickname")
    @classmethod
    def validate_nickname(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Nickname cannot be empty")
        return value


class TwoFactorCodeRequest(BaseModel):
    code: str = Field(pattern=r"^\d{6}$")


class PinOnlyRequest(BaseModel):
    pin: str = Field(pattern=r"^\d{4}$")


class Database:
    """Small adapter for the SQLite fallback and PostgreSQL production database."""

    def __init__(self, connection: Any, postgres: bool = False):
        self.connection = connection
        self.postgres = postgres

    @staticmethod
    def _convert_placeholders(query: str) -> str:
        """Convert qmark placeholders without changing question marks in SQL strings."""
        converted: list[str] = []
        in_single_quote = False
        in_double_quote = False
        for character in query:
            if character == "'" and not in_double_quote:
                in_single_quote = not in_single_quote
            elif character == '"' and not in_single_quote:
                in_double_quote = not in_double_quote
            converted.append("%s" if character == "?" and not in_single_quote and not in_double_quote else character)
        return "".join(converted)

    def execute(self, query: str, params: Any = ()) -> Any:
        if self.postgres:
            query = self._convert_placeholders(query)
            if query.strip().upper() == "BEGIN IMMEDIATE":
                query = "BEGIN"
        return self.connection.execute(query, params)

    @contextmanager
    def transaction(self):
        self.execute("BEGIN IMMEDIATE")
        try:
            yield self
            self.commit()
        except BaseException:
            self.rollback()
            raise

    def commit(self) -> None:
        self.connection.commit()

    def rollback(self) -> None:
        self.connection.rollback()

    def close(self) -> None:
        self.connection.close()


def configured_database_url() -> str:
    """Return a psycopg-compatible URL while preserving provider query parameters."""
    value = os.getenv("DATABASE_URL")
    if value is None:
        value = DATABASE_URL
    value = value.strip()
    for prefix in ("postgres://", "postgres+psycopg://", "postgresql+psycopg://"):
        if value.lower().startswith(prefix):
            return "postgresql://" + value[len(prefix):]
    return value


def require_database_url_on_vercel() -> None:
    if os.getenv("VERCEL") == "1" and not configured_database_url():
        raise RuntimeError(
            "Vercel deployments require DATABASE_URL to use PostgreSQL; "
            "SQLite is only supported for local development and tests."
        )


def connect() -> Database:
    require_database_url_on_vercel()
    database_url = configured_database_url()
    if database_url:
        if psycopg is None:
            raise RuntimeError(
                "DATABASE_URL is configured, but psycopg is not installed. "
                "Install dependencies with: pip install -r requirements.txt"
            )
        return Database(
            psycopg.connect(database_url, autocommit=True, row_factory=dict_row),
            postgres=True,
        )

    connection = sqlite3.connect(DB_FILE, timeout=10, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 10000")
    return Database(connection)


def money_to_cents(value: Decimal | int | float) -> int:
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid amount") from exc
    if amount <= 0:
        raise HTTPException(status_code=400, detail="That is an invalid amount")
    return int(amount * 100)


def cents_to_money(cents: int) -> float:
    return float((Decimal(cents) / 100).quantize(Decimal("0.01")))


def hash_pin(pin: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, 210_000)
    return f"{salt.hex()}:{digest.hex()}"


def verify_pin(pin: str, stored_hash: str) -> bool:
    try:
        salt_hex, digest_hex = stored_hash.split(":", 1)
        actual = hashlib.pbkdf2_hmac(
            "sha256", pin.encode(), bytes.fromhex(salt_hex), 210_000
        )
        return hmac.compare_digest(actual.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def initialize_database() -> None:
    require_database_url_on_vercel()
    try:
        with closing(connect()) as db:
            with db.transaction():
                _initialize_database(db)
    except Exception as exc:
        raise RuntimeError(
            "Database schema initialization failed. Verify DATABASE_URL, database "
            "availability, and schema permissions."
        ) from exc


def _initialize_database(db: Database) -> None:
    if db.postgres:
        schema = """
            CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                account_num TEXT NOT NULL UNIQUE,
                pin_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                account_status TEXT NOT NULL DEFAULT 'pending',
                balance_cents BIGINT NOT NULL DEFAULT 0 CHECK (balance_cents >= 0),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS transactions (
                id BIGSERIAL PRIMARY KEY,
                username TEXT NOT NULL REFERENCES users(username),
                transaction_type TEXT NOT NULL,
                amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
                description TEXT NOT NULL DEFAULT '',
                reference TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS notifications (
                id BIGSERIAL PRIMARY KEY,
                username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                is_read BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS beneficiaries (
                id BIGSERIAL PRIMARY KEY,
                username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
                account_number TEXT NOT NULL,
                nickname TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(username, account_number)
            );
            CREATE TABLE IF NOT EXISTS auth_attempts (
                username TEXT NOT NULL,
                operation TEXT NOT NULL,
                client_key TEXT NOT NULL,
                failed_attempts INTEGER NOT NULL DEFAULT 0,
                locked_until TEXT,
                PRIMARY KEY (username, operation, client_key)
            );
            CREATE INDEX IF NOT EXISTS idx_transactions_user_date
                ON transactions(username, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_sessions_expiry ON sessions(expires_at);
            CREATE INDEX IF NOT EXISTS idx_notifications_user_date
                ON notifications(username, created_at DESC);
        """
    else:
        schema = """
            CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                account_num TEXT NOT NULL UNIQUE,
                pin_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                account_status TEXT NOT NULL DEFAULT 'pending',
                balance_cents INTEGER NOT NULL DEFAULT 0 CHECK (balance_cents >= 0),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL REFERENCES users(username),
                transaction_type TEXT NOT NULL,
                amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
                description TEXT NOT NULL DEFAULT '',
                reference TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                is_read INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS beneficiaries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
                account_number TEXT NOT NULL,
                nickname TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(username, account_number)
            );
            CREATE TABLE IF NOT EXISTS auth_attempts (
                username TEXT NOT NULL,
                operation TEXT NOT NULL,
                client_key TEXT NOT NULL,
                failed_attempts INTEGER NOT NULL DEFAULT 0,
                locked_until TEXT,
                PRIMARY KEY (username, operation, client_key)
            );
            CREATE INDEX IF NOT EXISTS idx_transactions_user_date
                ON transactions(username, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_sessions_expiry ON sessions(expires_at);
            CREATE INDEX IF NOT EXISTS idx_notifications_user_date
                ON notifications(username, created_at DESC);
            """
    for statement in schema.split(";"):
        if statement.strip():
            db.execute(statement)

    if db.postgres:
        columns = {
            row["column_name"]
            for row in db.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = 'users'
                """
            ).fetchall()
        }
    else:
        columns = {row["name"] for row in db.execute("PRAGMA table_info(users)")}
    column_definitions = (
        {
            "email": "TEXT NOT NULL DEFAULT ''",
            "phone": "TEXT NOT NULL DEFAULT ''",
            "address": "TEXT NOT NULL DEFAULT ''",
            "two_factor_enabled": "BOOLEAN NOT NULL DEFAULT FALSE",
            "two_factor_code_hash": "TEXT",
            "two_factor_code_expires": "TEXT",
            "two_factor_code_purpose": "TEXT",
            "two_factor_code_attempts": "INTEGER NOT NULL DEFAULT 0",
        }
        if db.postgres
        else
        {
            "email": "TEXT NOT NULL DEFAULT ''",
            "phone": "TEXT NOT NULL DEFAULT ''",
            "address": "TEXT NOT NULL DEFAULT ''",
            "two_factor_enabled": "INTEGER NOT NULL DEFAULT 0",
            "two_factor_code_hash": "TEXT",
            "two_factor_code_expires": "TEXT",
            "two_factor_code_purpose": "TEXT",
            "two_factor_code_attempts": "INTEGER NOT NULL DEFAULT 0",
        }
    )
    for name, definition in column_definitions.items():
        if name not in columns:
            if db.postgres:
                db.execute(
                    f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {name} {definition}"
                )
            else:
                db.execute(f"ALTER TABLE users ADD COLUMN {name} {definition}")
    bootstrap_admin(db)


def bootstrap_admin(db: Database) -> None:
    username = os.getenv("BOOTSTRAP_ADMIN_USERNAME", "").strip()
    name = os.getenv("BOOTSTRAP_ADMIN_NAME", "").strip()
    pin = os.getenv("BOOTSTRAP_ADMIN_PIN", "")
    if not any((username, name, pin)):
        return
    if not username or not name or not pin:
        raise RuntimeError(
            "Set BOOTSTRAP_ADMIN_USERNAME, BOOTSTRAP_ADMIN_NAME, and "
            "BOOTSTRAP_ADMIN_PIN together."
        )
    if not 3 <= len(username) <= 50 or not all(
        character.isalnum() or character == "_" for character in username
    ):
        raise RuntimeError("BOOTSTRAP_ADMIN_USERNAME must be 3-50 letters, numbers, or underscores.")
    if not pin.isdigit() or len(pin) != 4:
        raise RuntimeError("BOOTSTRAP_ADMIN_PIN must be exactly four digits.")
    if len(name.split()) < 2:
        raise RuntimeError("BOOTSTRAP_ADMIN_NAME must contain a first and last name.")
    if db.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
        return
    db.execute(
        """
        INSERT INTO users
          (username, name, account_num, pin_hash, role, account_status, created_at)
        VALUES (?, ?, ?, ?, 'admin', 'active', ?)
        """,
        (username, name, generate_account_number(db), hash_pin(pin), now()),
    )


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def request_client_key(request: Request) -> str:
    client_host = request.client.host if request.client else "unknown"
    return hashlib.sha256(client_host.encode()).hexdigest()


def reserve_auth_attempt(
    db: Database, username: str, operation: str, client_key: str
) -> None:
    current_time = now()
    lock_until = (
        datetime.now(timezone.utc) + timedelta(seconds=AUTH_LOCK_SECONDS)
    ).isoformat()
    locked = False
    with db.transaction():
        db.execute(
            """INSERT INTO auth_attempts
                 (username, operation, client_key, failed_attempts, locked_until)
               VALUES (?, ?, ?, 0, NULL)
               ON CONFLICT (username, operation, client_key) DO NOTHING""",
            (username, operation, client_key),
        )
        query = """SELECT failed_attempts, locked_until FROM auth_attempts
                   WHERE username = ? AND operation = ? AND client_key = ?"""
        if db.postgres:
            query += " FOR UPDATE"
        attempt = db.execute(query, (username, operation, client_key)).fetchone()
        if attempt["locked_until"] and attempt["locked_until"] > current_time:
            locked = True
        else:
            failed_attempts = attempt["failed_attempts"]
            if attempt["locked_until"]:
                failed_attempts = 0
            if failed_attempts >= AUTH_FAILURE_LIMIT:
                db.execute(
                    """UPDATE auth_attempts SET locked_until = ?
                       WHERE username = ? AND operation = ? AND client_key = ?""",
                    (lock_until, username, operation, client_key),
                )
                locked = True
            else:
                db.execute(
                    """UPDATE auth_attempts
                       SET failed_attempts = ?, locked_until = NULL
                       WHERE username = ? AND operation = ? AND client_key = ?""",
                    (failed_attempts + 1, username, operation, client_key),
                )
    if locked:
        raise HTTPException(
            status_code=429,
            detail="Too many failed attempts. Please try again later.",
        )


def clear_failed_attempts(
    db: Database, username: str, operation: str, client_key: str
) -> None:
    db.execute(
        "DELETE FROM auth_attempts WHERE username = ? AND operation = ? AND client_key = ?",
        (username, operation, client_key),
    )


def verify_pin_or_raise(
    user: Any, pin: str, operation: str, request: Request
) -> None:
    key = request_client_key(request)
    with closing(connect()) as db:
        reserve_auth_attempt(db, user["username"], operation, key)
        if not verify_pin(pin, user["pin_hash"]):
            raise HTTPException(status_code=401, detail="Incorrect pin")
        clear_failed_attempts(db, user["username"], operation, key)


def validated_date_range(date_from: str, date_to: str) -> tuple[str, str]:
    if any(
        value and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)
        for value in (date_from, date_to)
    ):
        raise HTTPException(status_code=400, detail="Dates must use YYYY-MM-DD format")
    try:
        parsed_from = date.fromisoformat(date_from) if date_from else None
        parsed_to = date.fromisoformat(date_to) if date_to else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Dates must use YYYY-MM-DD format") from exc
    if parsed_from and parsed_to and parsed_from > parsed_to:
        raise HTTPException(status_code=400, detail="Start date must not be after end date")
    return (
        parsed_from.isoformat() if parsed_from else "",
        parsed_to.isoformat() if parsed_to else "",
    )


def generate_account_number(db: Database) -> str:
    while True:
        account_number = "7" + "".join(str(secrets.randbelow(10)) for _ in range(9))
        if not db.execute(
            "SELECT 1 FROM users WHERE account_num = ?", (account_number,)
        ).fetchone():
            return account_number


def profile(user: Any) -> dict[str, Any]:
    return {
        "name": user["name"],
        "username": user["username"],
        "account_num": user["account_num"],
        "status": user["role"],
        "account_status": user["account_status"],
        "balance": cents_to_money(user["balance_cents"]),
        "email": user["email"] if "email" in user.keys() else "",
        "phone": user["phone"] if "phone" in user.keys() else "",
        "address": user["address"] if "address" in user.keys() else "",
        "two_factor_enabled": bool(user["two_factor_enabled"]) if "two_factor_enabled" in user.keys() else False,
    }


def add_transaction(
    db: Database,
    username: str,
    transaction_type: str,
    amount_cents: int,
    description: str,
) -> None:
    db.execute(
        """
        INSERT INTO transactions
          (username, transaction_type, amount_cents, description, reference, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (username, transaction_type, amount_cents, description, secrets.token_urlsafe(18), now()),
    )


def add_notification(db: Database, username: str, title: str, message: str) -> None:
    db.execute(
        "INSERT INTO notifications (username, title, message, created_at) VALUES (?, ?, ?, ?)",
        (username, title, message, now()),
    )


def generate_otp() -> str:
    return "".join(str(secrets.randbelow(10)) for _ in range(6))


def hash_otp(code: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", code.encode(), salt, OTP_HASH_ITERATIONS
    )
    return f"{salt.hex()}:{digest.hex()}"


def verify_otp(code: str, stored_hash: str) -> bool:
    try:
        salt_hex, digest_hex = stored_hash.split(":", 1)
        digest = hashlib.pbkdf2_hmac(
            "sha256", code.encode(), bytes.fromhex(salt_hex), OTP_HASH_ITERATIONS
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def send_otp_email(recipient: str, code: str) -> None:
    host = os.getenv("SMTP_HOST", "").strip()
    if not host:
        raise RuntimeError("OTP email delivery is not configured")

    port = int(os.getenv("SMTP_PORT", "587"))
    username = os.getenv("SMTP_USERNAME", "")
    password = os.getenv("SMTP_PASSWORD", "")
    sender = os.getenv("SMTP_FROM", username or "")
    if not sender or bool(username) != bool(password):
        raise RuntimeError("OTP email delivery configuration is incomplete")

    message = EmailMessage()
    message["Subject"] = "Mario Bank security code"
    message["From"] = sender
    message["To"] = recipient
    message.set_content(
        f"Your Mario Bank security code is {code}. "
        f"It expires in {OTP_TTL_SECONDS // 60} minutes and can only be used once."
    )

    with smtplib.SMTP(host, port, timeout=10) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        if username:
            smtp.login(username, password)
        smtp.send_message(message)


def issue_otp_challenge(user: Any, request: Request, purpose: str) -> None:
    recipient = user["email"].strip()
    if not recipient:
        raise HTTPException(
            status_code=400, detail="Add an email address before using 2FA"
        )

    client_key = request_client_key(request)
    code = generate_otp()
    code_hash = hash_otp(code)
    with closing(connect()) as db:
        reserve_auth_attempt(db, user["username"], "2fa_issue", client_key)
        db.execute(
            """UPDATE users SET two_factor_code_hash = ?,
                      two_factor_code_expires = ?, two_factor_code_purpose = ?,
                      two_factor_code_attempts = 0
               WHERE username = ?""",
            (
                code_hash,
                (datetime.now(timezone.utc) + timedelta(seconds=OTP_TTL_SECONDS)).isoformat(),
                purpose,
                user["username"],
            ),
        )
    try:
        send_otp_email(recipient, code)
    except (RuntimeError, ValueError, OSError, smtplib.SMTPException) as exc:
        with closing(connect()) as db:
            db.execute(
                """UPDATE users SET two_factor_code_hash = NULL,
                          two_factor_code_expires = NULL,
                          two_factor_code_purpose = NULL,
                          two_factor_code_attempts = 0
                   WHERE username = ? AND two_factor_code_hash = ?""",
                (user["username"], code_hash),
            )
        raise HTTPException(
            status_code=503,
            detail="Email delivery is unavailable. Check SMTP configuration and try again.",
        ) from exc


def register_invalid_otp(
    db: Database, username: str, code_hash: str, purpose: str
) -> None:
    with db.transaction():
        db.execute(
            """UPDATE users
               SET two_factor_code_hash =
                     CASE WHEN two_factor_code_attempts + 1 >= ? THEN NULL
                          ELSE two_factor_code_hash END,
                   two_factor_code_expires =
                     CASE WHEN two_factor_code_attempts + 1 >= ? THEN NULL
                          ELSE two_factor_code_expires END,
                   two_factor_code_purpose =
                     CASE WHEN two_factor_code_attempts + 1 >= ? THEN NULL
                          ELSE two_factor_code_purpose END,
                   two_factor_code_attempts =
                     CASE WHEN two_factor_code_attempts + 1 >= ? THEN 0
                          ELSE two_factor_code_attempts + 1 END
               WHERE username = ? AND two_factor_code_hash = ?
                 AND two_factor_code_purpose = ?
                 AND two_factor_code_expires > ?""",
            (
                OTP_MAX_ATTEMPTS,
                OTP_MAX_ATTEMPTS,
                OTP_MAX_ATTEMPTS,
                OTP_MAX_ATTEMPTS,
                username,
                code_hash,
                purpose,
                now(),
            ),
        )


def get_current_user(authorization: str | None = Header(default=None)) -> Any:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    token = authorization.removeprefix("Bearer ").strip()
    with closing(connect()) as db:
        session = db.execute(
            """
            SELECT u.*, s.token_hash, s.expires_at
            FROM sessions s JOIN users u ON u.username = s.username
            WHERE s.token_hash = ? AND s.expires_at > ?
            """,
            (token_digest(token), now()),
        ).fetchone()
    if session is None:
        raise HTTPException(status_code=401, detail="Session expired, please log in again")
    return session


def require_admin(user: Any) -> None:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin access only")


app.mount("/assets", StaticFiles(directory=BASE_DIR / "frontend"), name="assets")


@app.get("/app", include_in_schema=False)
def banking_app():
    return FileResponse(BASE_DIR / "frontend" / "index.html")


@app.get("/health/live", include_in_schema=False)
def liveness():
    return {"status": "alive"}


@app.get("/health/ready", include_in_schema=False)
def readiness():
    try:
        with closing(connect()) as db:
            db.execute("SELECT 1").fetchone()
    except Exception:
        raise HTTPException(status_code=503, detail="Database unavailable")
    return {"status": "ready", "database": "ok"}


@app.get("/")
def home():
    return {"message": "Welcome to Mario Bank API", "docs": "/docs", "version": app.version}


@app.post("/login")
def login(body: LoginRequest, request: Request):
    client_key = request_client_key(request)
    attempt_username = body.username.casefold()
    with closing(connect()) as db:
        reserve_auth_attempt(db, attempt_username, "login", client_key)
        user = db.execute("SELECT * FROM users WHERE username = ?", (body.username,)).fetchone()
        if user is None or not verify_pin(body.pin, user["pin_hash"]):
            raise HTTPException(status_code=401, detail="Incorrect username or pin")
        if user["account_status"] == "pending":
            clear_failed_attempts(db, attempt_username, "login", client_key)
            raise HTTPException(status_code=403, detail="Your account is still pending, wait for activation")
        if user["account_status"] != "active":
            clear_failed_attempts(db, attempt_username, "login", client_key)
            raise HTTPException(status_code=403, detail="Your account has been suspended. Please contact customer care")
        challenge_hash = None
        if user["two_factor_enabled"]:
            if not body.otp:
                issue_otp_challenge(user, request, "login")
                raise HTTPException(
                    status_code=401,
                    detail="A two-factor code was sent to your account email.",
                )
            stored_hash = user["two_factor_code_hash"]
            if (
                not stored_hash
                or user["two_factor_code_purpose"] != "login"
                or not user["two_factor_code_expires"]
            ):
                raise HTTPException(status_code=401, detail="Invalid or expired two-factor code")
            if user["two_factor_code_expires"] <= now():
                db.execute(
                    """UPDATE users SET two_factor_code_hash = NULL,
                              two_factor_code_expires = NULL,
                              two_factor_code_purpose = NULL,
                              two_factor_code_attempts = 0
                       WHERE username = ? AND two_factor_code_hash = ?
                         AND two_factor_code_expires <= ?""",
                    (user["username"], stored_hash, now()),
                )
                raise HTTPException(status_code=401, detail="Invalid or expired two-factor code")
            if not verify_otp(body.otp, stored_hash):
                register_invalid_otp(db, user["username"], stored_hash, "login")
                raise HTTPException(status_code=401, detail="Invalid or expired two-factor code")
            challenge_hash = stored_hash
        token = secrets.token_urlsafe(32)
        try:
            with db.transaction():
                if challenge_hash:
                    consumed = db.execute(
                        """UPDATE users SET two_factor_code_hash = NULL,
                                  two_factor_code_expires = NULL,
                                  two_factor_code_purpose = NULL,
                                  two_factor_code_attempts = 0
                           WHERE username = ? AND two_factor_code_hash = ?
                             AND two_factor_code_purpose = 'login'
                             AND two_factor_code_expires > ?""",
                        (user["username"], challenge_hash, now()),
                    )
                    if consumed.rowcount != 1:
                        raise HTTPException(status_code=401, detail="Invalid or expired two-factor code")
                db.execute(
                    "INSERT INTO sessions (token_hash, username, expires_at, created_at) VALUES (?, ?, ?, ?)",
                    (
                        token_digest(token),
                        user["username"],
                        (datetime.now(timezone.utc) + timedelta(seconds=SESSION_TTL_SECONDS)).isoformat(),
                        now(),
                    ),
                )
                clear_failed_attempts(db, attempt_username, "login", client_key)
        except INTEGRITY_ERRORS as exc:
            raise HTTPException(status_code=409, detail="Unable to create session") from exc
    return {"token": token, "user": profile(user), "expires_in": SESSION_TTL_SECONDS}


@app.post("/register", status_code=status.HTTP_201_CREATED)
def register(body: RegisterRequest):
    with closing(connect()) as db:
        if db.execute("SELECT 1 FROM users WHERE username = ?", (body.username,)).fetchone():
            raise HTTPException(status_code=409, detail="Username already exists. Try another")
        pin = "".join(str(secrets.randbelow(10)) for _ in range(4))
        try:
            db.execute(
                """
                INSERT INTO users
                  (username, name, account_num, pin_hash, account_status, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (body.username, body.name, generate_account_number(db), hash_pin(pin), now()),
            )
        except INTEGRITY_ERRORS as exc:
            raise HTTPException(status_code=409, detail="Username or account number already exists") from exc
        account_num = db.execute(
            "SELECT account_num FROM users WHERE username = ?", (body.username,)
        ).fetchone()["account_num"]
    return {
        "message": f"Account created for {body.name}. Wait for activation.",
        "account_num": account_num,
        "pin": pin,
    }


@app.get("/me")
def me(user: Any = Depends(get_current_user)):
    return profile(user)


@app.patch("/me")
@app.put("/profile")
def update_profile(body: ProfileUpdateRequest, user: Any = Depends(get_current_user)):
    updates = body.model_dump(exclude_none=True)
    if not updates:
        return profile(user)
    if (
        user["two_factor_enabled"]
        and "email" in updates
        and updates["email"] != user["email"]
    ):
        raise HTTPException(
            status_code=400,
            detail="Disable two-factor authentication before changing your email address.",
        )
    with closing(connect()) as db:
        assignments = ", ".join(f"{key} = ?" for key in updates)
        db.execute(
            f"UPDATE users SET {assignments} WHERE username = ?",
            [*updates.values(), user["username"]],
        )
        updated = db.execute("SELECT * FROM users WHERE username = ?", (user["username"],)).fetchone()
    return profile(updated)


@app.get("/profile")
def get_profile(user: Any = Depends(get_current_user)):
    return profile(user)


@app.get("/balance")
def balance(user: Any = Depends(get_current_user)):
    return {"balance": cents_to_money(user["balance_cents"])}


@app.post("/deposit")
def deposit(body: AmountRequest, user: Any = Depends(get_current_user)):
    amount_cents = money_to_cents(body.amount)
    with closing(connect()) as db:
        try:
            with db.transaction():
                result = db.execute(
                    "UPDATE users SET balance_cents = balance_cents + ? WHERE username = ?",
                    (amount_cents, user["username"]),
                )
                if result.rowcount != 1:
                    raise HTTPException(status_code=404, detail="Account not found")
                add_transaction(db, user["username"], "deposit", amount_cents, body.description)
                add_notification(db, user["username"], "Deposit received", f"{cents_to_money(amount_cents):,.2f} was added to your account.")
                balance_cents = db.execute(
                    "SELECT balance_cents FROM users WHERE username = ?", (user["username"],)
                ).fetchone()["balance_cents"]
        except INTEGRITY_ERRORS as exc:
            raise HTTPException(status_code=409, detail="Unable to record deposit") from exc
    return {"message": "Money deposited successfully", "balance": cents_to_money(balance_cents)}


@app.post("/withdraw")
def withdraw(body: WithdrawRequest, request: Request, user: Any = Depends(get_current_user)):
    amount_cents = money_to_cents(body.amount)
    verify_pin_or_raise(user, body.pin, "pin", request)
    with closing(connect()) as db:
        try:
            with db.transaction():
                result = db.execute(
                    "UPDATE users SET balance_cents = balance_cents - ? WHERE username = ? AND balance_cents >= ?",
                    (amount_cents, user["username"], amount_cents),
                )
                if result.rowcount != 1:
                    raise HTTPException(status_code=400, detail="Insufficient balance")
                add_transaction(db, user["username"], "withdrawal", amount_cents, body.description)
                add_notification(db, user["username"], "Withdrawal completed", f"{cents_to_money(amount_cents):,.2f} was withdrawn from your account.")
                balance_cents = db.execute(
                    "SELECT balance_cents FROM users WHERE username = ?", (user["username"],)
                ).fetchone()["balance_cents"]
        except INTEGRITY_ERRORS as exc:
            raise HTTPException(status_code=409, detail="Unable to record withdrawal") from exc
    return {"message": "Transaction successful", "balance": cents_to_money(balance_cents)}


@app.post("/transfer")
def transfer(body: TransferRequest, request: Request, user: Any = Depends(get_current_user)):
    amount_cents = money_to_cents(body.amount)
    if body.account_number == user["account_num"]:
        raise HTTPException(status_code=400, detail="Cannot transfer to self")
    verify_pin_or_raise(user, body.pin, "pin", request)
    with closing(connect()) as db:
        try:
            with db.transaction():
                recipient = db.execute(
                    "SELECT * FROM users WHERE account_num = ? AND account_status = 'active'",
                    (body.account_number,),
                ).fetchone()
                if recipient is None:
                    raise HTTPException(status_code=404, detail="Invalid account. User does not exist")
                if db.postgres:
                    locked_users = db.execute(
                        """SELECT username, account_num, account_status FROM users
                           WHERE username IN (?, ?) ORDER BY username FOR UPDATE""",
                        (user["username"], recipient["username"]),
                    ).fetchall()
                    recipient = next(
                        (
                            account for account in locked_users
                            if account["account_num"] == body.account_number
                            and account["account_status"] == "active"
                        ),
                        None,
                    )
                    if recipient is None:
                        raise HTTPException(status_code=404, detail="Invalid account. User does not exist")
                result = db.execute(
                    "UPDATE users SET balance_cents = balance_cents - ? WHERE username = ? AND balance_cents >= ?",
                    (amount_cents, user["username"], amount_cents),
                )
                if result.rowcount != 1:
                    raise HTTPException(status_code=400, detail="Insufficient balance")
                db.execute(
                    "UPDATE users SET balance_cents = balance_cents + ? WHERE username = ?",
                    (amount_cents, recipient["username"]),
                )
                add_transaction(db, user["username"], "transfer", amount_cents, body.description)
                add_transaction(
                    db, recipient["username"], "deposit", amount_cents, f"Transfer from {user['username']}"
                )
                add_notification(db, user["username"], "Transfer sent", f"{cents_to_money(amount_cents):,.2f} was sent to {recipient['account_num']}.")
                add_notification(db, recipient["username"], "Transfer received", f"{cents_to_money(amount_cents):,.2f} was received from {user['account_num']}.")
                balance_cents = db.execute(
                    "SELECT balance_cents FROM users WHERE username = ?", (user["username"],)
                ).fetchone()["balance_cents"]
        except INTEGRITY_ERRORS as exc:
            raise HTTPException(status_code=409, detail="Unable to record transfer") from exc
    return {"message": "Transaction successful", "balance": cents_to_money(balance_cents)}


def transaction_payload(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "type": row["type"],
        "amount": cents_to_money(row["amount_cents"]),
        "description": row["description"],
        "date": row["date"],
        "reference": row["reference"],
    }


@app.get("/transactions")
def transactions(
    search: str = Query(default="", max_length=200),
    transaction_type: str = Query(default="", pattern=r"^(|deposit|withdrawal|transfer)$"),
    type: str = Query(default="", pattern=r"^(|deposit|withdrawal|transfer)$"),
    date_from: str = Query(default="", max_length=10),
    date_to: str = Query(default="", max_length=10),
    start_date: str = Query(default="", max_length=10),
    end_date: str = Query(default="", max_length=10),
    page: int = Query(default=1, ge=1, le=1_000_000),
    page_size: int = Query(default=20, ge=1, le=100),
    user: Any = Depends(get_current_user),
):
    transaction_type = transaction_type or type
    date_from = date_from or start_date
    date_to = date_to or end_date
    date_from, date_to = validated_date_range(date_from, date_to)
    conditions = ["username = ?"]
    params: list[Any] = [user["username"]]
    if search:
        conditions.append("(description LIKE ? OR reference LIKE ? OR transaction_type LIKE ?)")
        term = f"%{search}%"
        params.extend([term, term, term])
    if transaction_type:
        conditions.append("transaction_type = ?")
        params.append(transaction_type)
    if date_from:
        conditions.append("created_at >= ?")
        params.append(date_from)
    if date_to:
        conditions.append("created_at <= ?")
        params.append(f"{date_to}T23:59:59.999999")
    where = " AND ".join(conditions)
    with closing(connect()) as db:
        total = db.execute(
            f"SELECT COUNT(*) AS total FROM transactions WHERE {where}", params
        ).fetchone()["total"]
        rows = db.execute(
            f"""SELECT id, transaction_type AS type, amount_cents, description,
                       created_at AS date, reference
                FROM transactions WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?""",
            [*params, page_size, (page - 1) * page_size],
        ).fetchall()
    return {"transactions": [transaction_payload(row) for row in rows],
            "total": total, "page": page, "page_size": page_size,
            "pages": (total + page_size - 1) // page_size}


def csv_response(rows: list[dict[str, Any]], filename: str) -> StreamingResponse:
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=["date", "type", "amount", "description", "reference"])
    writer.writeheader()
    writer.writerows(rows)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/transactions/export")
def export_transactions(
    search: str = Query(default="", max_length=200),
    transaction_type: str = Query(default="", pattern=r"^(|deposit|withdrawal|transfer)$"),
    type: str = Query(default="", pattern=r"^(|deposit|withdrawal|transfer)$"),
    date_from: str = Query(default="", max_length=10),
    date_to: str = Query(default="", max_length=10),
    start_date: str = Query(default="", max_length=10),
    end_date: str = Query(default="", max_length=10),
    user: Any = Depends(get_current_user),
):
    result = transactions(
        search=search, transaction_type=transaction_type or type,
        date_from=date_from or start_date, date_to=date_to or end_date,
        type="", start_date="", end_date="",
        page=1, page_size=10000, user=user,
    )
    return csv_response(
        [{key: item[key] for key in ("date", "type", "amount", "description", "reference")}
         for item in result["transactions"]],
        "transactions.csv",
    )


@app.get("/account-statement")
@app.get("/statement")
@app.get("/statements")
def account_statement(
    date_from: str = Query(default="", max_length=10),
    date_to: str = Query(default="", max_length=10),
    start_date: str = Query(default="", max_length=10),
    end_date: str = Query(default="", max_length=10),
    user: Any = Depends(get_current_user),
):
    result = transactions(
        date_from=date_from or start_date, date_to=date_to or end_date,
        search="", transaction_type="", type="", start_date="", end_date="",
        page=1, page_size=10000, user=user,
    )
    return csv_response(
        [{key: item[key] for key in ("date", "type", "amount", "description", "reference")}
         for item in result["transactions"]],
        "account-statement.csv",
    )


@app.get("/transactions/{reference}")
def transaction_detail(reference: str, user: Any = Depends(get_current_user)):
    with closing(connect()) as db:
        row = db.execute(
            """SELECT id, transaction_type AS type, amount_cents, description,
                      created_at AS date, reference
               FROM transactions WHERE username = ? AND reference = ?""",
            (user["username"], reference),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return transaction_payload(row)


@app.get("/notifications")
def notifications(user: Any = Depends(get_current_user)):
    with closing(connect()) as db:
        rows = db.execute(
            """SELECT id, title, message, is_read, created_at
               FROM notifications WHERE username = ? ORDER BY id DESC LIMIT 100""",
            (user["username"],),
        ).fetchall()
    return {
        "notifications": [
            {**dict(row), "is_read": bool(row["is_read"]), "date": row["created_at"]}
            for row in rows
        ],
        "unread": sum(not row["is_read"] for row in rows),
    }


@app.post("/notifications/read-all")
def mark_all_notifications_read(user: Any = Depends(get_current_user)):
    with closing(connect()) as db:
        db.execute(
            "UPDATE notifications SET is_read = ? WHERE username = ?",
            (True, user["username"]),
        )
    return {"message": "Notifications marked as read"}


@app.post("/notifications/{notification_id}/read")
@app.patch("/notifications/{notification_id}")
def mark_notification_read(notification_id: int, user: Any = Depends(get_current_user)):
    with closing(connect()) as db:
        result = db.execute(
            "UPDATE notifications SET is_read = ? WHERE id = ? AND username = ?",
            (True, notification_id, user["username"]),
        )
    if result.rowcount != 1:
        raise HTTPException(status_code=404, detail="Notification not found")
    return {"message": "Notification marked as read"}


@app.get("/beneficiaries")
def beneficiaries(user: Any = Depends(get_current_user)):
    with closing(connect()) as db:
        rows = db.execute(
            """SELECT b.id, b.account_number, b.nickname, b.created_at,
                      u.name AS account_name
               FROM beneficiaries b LEFT JOIN users u ON u.account_num = b.account_number
               WHERE b.username = ? ORDER BY b.id DESC""",
            (user["username"],),
        ).fetchall()
    return {"beneficiaries": [dict(row) for row in rows]}


@app.post("/beneficiaries", status_code=status.HTTP_201_CREATED)
def add_beneficiary(body: BeneficiaryRequest, user: Any = Depends(get_current_user)):
    if body.account_number == user["account_num"]:
        raise HTTPException(status_code=400, detail="You cannot add your own account")
    with closing(connect()) as db:
        recipient = db.execute(
            "SELECT name FROM users WHERE account_num = ? AND account_status = 'active'",
            (body.account_number,),
        ).fetchone()
        if recipient is None:
            raise HTTPException(status_code=404, detail="Active beneficiary account not found")
        try:
            result = db.execute(
                """INSERT INTO beneficiaries (username, account_number, nickname, created_at)
                   VALUES (?, ?, ?, ?) RETURNING id""",
                (user["username"], body.account_number, body.nickname.strip(), now()),
            )
        except INTEGRITY_ERRORS as exc:
            raise HTTPException(status_code=409, detail="Beneficiary already exists") from exc
        beneficiary_id = result.fetchone()["id"]
    return {"id": beneficiary_id, "account_number": body.account_number,
            "nickname": body.nickname.strip(), "account_name": recipient["name"]}


@app.delete("/beneficiaries/{beneficiary_id}")
def remove_beneficiary(beneficiary_id: int, user: Any = Depends(get_current_user)):
    with closing(connect()) as db:
        result = db.execute(
            "DELETE FROM beneficiaries WHERE id = ? AND username = ?",
            (beneficiary_id, user["username"]),
        )
    if result.rowcount != 1:
        raise HTTPException(status_code=404, detail="Beneficiary not found")
    return {"message": "Beneficiary removed"}


@app.put("/beneficiaries/{beneficiary_id}")
def update_beneficiary(
    beneficiary_id: int,
    body: BeneficiaryUpdateRequest,
    user: Any = Depends(get_current_user),
):
    with closing(connect()) as db:
        result = db.execute(
            "UPDATE beneficiaries SET nickname = ? WHERE id = ? AND username = ?",
            (body.nickname.strip(), beneficiary_id, user["username"]),
        )
    if result.rowcount != 1:
        raise HTTPException(status_code=404, detail="Beneficiary not found")
    return {"message": "Beneficiary updated", "id": beneficiary_id, "nickname": body.nickname.strip()}


@app.get("/2fa/status")
def two_factor_status(user: Any = Depends(get_current_user)):
    return {"enabled": bool(user["two_factor_enabled"]), "method": "email_otp"}


@app.post("/2fa/enable")
def enable_two_factor(request: Request, user: Any = Depends(get_current_user)):
    issue_otp_challenge(
        user, request, "login" if user["two_factor_enabled"] else "enrollment"
    )
    return {
        "enabled": bool(user["two_factor_enabled"]),
        "delivery": "email",
        "message": "A one-time security code was sent to your account email address.",
    }


@app.post("/2fa/confirm")
def confirm_two_factor(body: TwoFactorCodeRequest, request: Request, user: Any = Depends(get_current_user)):
    client_key = request_client_key(request)
    with closing(connect()) as db:
        reserve_auth_attempt(db, user["username"], "2fa_confirm", client_key)
        record = db.execute(
            """SELECT two_factor_code_hash, two_factor_code_expires,
                      two_factor_code_purpose
               FROM users WHERE username = ?""",
            (user["username"],),
        ).fetchone()
        if (
            not record["two_factor_code_hash"]
            or record["two_factor_code_purpose"] != "enrollment"
            or not record["two_factor_code_expires"]
        ):
            raise HTTPException(status_code=400, detail="Invalid or expired one-time code")
        if record["two_factor_code_expires"] <= now():
            db.execute(
                """UPDATE users SET two_factor_code_hash = NULL,
                          two_factor_code_expires = NULL,
                          two_factor_code_purpose = NULL,
                          two_factor_code_attempts = 0
                   WHERE username = ? AND two_factor_code_hash = ?
                     AND two_factor_code_expires <= ?""",
                (user["username"], record["two_factor_code_hash"], now()),
            )
            raise HTTPException(status_code=400, detail="Invalid or expired one-time code")
        if not verify_otp(body.code, record["two_factor_code_hash"]):
            register_invalid_otp(
                db, user["username"], record["two_factor_code_hash"], "enrollment"
            )
            raise HTTPException(status_code=400, detail="Invalid or expired one-time code")
        with db.transaction():
            result = db.execute(
                """UPDATE users SET two_factor_enabled = ?,
                          two_factor_code_hash = NULL,
                          two_factor_code_expires = NULL,
                          two_factor_code_purpose = NULL,
                          two_factor_code_attempts = 0
                   WHERE username = ? AND two_factor_code_hash = ?
                     AND two_factor_code_purpose = 'enrollment'
                     AND two_factor_code_expires > ?""",
                (True, user["username"], record["two_factor_code_hash"], now()),
            )
            if result.rowcount != 1:
                raise HTTPException(status_code=400, detail="Invalid or expired one-time code")
            clear_failed_attempts(db, user["username"], "2fa_confirm", client_key)
    return {"enabled": True, "message": "Email two-factor authentication enabled"}


@app.post("/2fa/disable")
def disable_two_factor(body: PinOnlyRequest, request: Request, user: Any = Depends(get_current_user)):
    verify_pin_or_raise(user, body.pin, "pin", request)
    with closing(connect()) as db:
        db.execute(
            """UPDATE users SET two_factor_enabled = ?,
                      two_factor_code_hash = NULL,
                      two_factor_code_expires = NULL,
                      two_factor_code_purpose = NULL,
                      two_factor_code_attempts = 0 WHERE username = ?""",
            (False, user["username"]),
        )
    return {"enabled": False, "message": "Two-factor authentication disabled"}


@app.post("/change-pin")
def change_pin(body: ChangePinRequest, request: Request, user: Any = Depends(get_current_user)):
    verify_pin_or_raise(user, body.current_pin, "pin", request)
    if not body.new_pin.isdigit():
        raise HTTPException(status_code=400, detail="New pin must only contain numbers")
    if any(body.new_pin.count(digit) >= 3 for digit in body.new_pin):
        raise HTTPException(status_code=400, detail="Pin must contain different numbers")
    if body.new_pin == body.current_pin:
        raise HTTPException(status_code=400, detail="New pin can not be the same with current pin")
    if body.new_pin != body.confirm_pin:
        raise HTTPException(status_code=400, detail="New pin must match confirm pin")
    with closing(connect()) as db:
        try:
            with db.transaction():
                db.execute("UPDATE users SET pin_hash = ? WHERE username = ?", (hash_pin(body.new_pin), user["username"]))
                db.execute("DELETE FROM sessions WHERE username = ?", (user["username"],))
        except INTEGRITY_ERRORS as exc:
            raise HTTPException(status_code=409, detail="Unable to update PIN") from exc
    return {"message": "Pin changed successfully. Please log in again."}


@app.post("/logout")
def logout(authorization: str | None = Header(default=None)):
    if authorization and authorization.startswith("Bearer "):
        with closing(connect()) as db:
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_digest(authorization.removeprefix("Bearer ").strip()),))
    return {"message": "Logged out"}


@app.get("/admin/users")
def admin_users(user: Any = Depends(get_current_user)):
    require_admin(user)
    with closing(connect()) as db:
        users = db.execute("SELECT * FROM users ORDER BY created_at").fetchall()
    return {"users": [profile(item) for item in users]}


@app.get("/admin/dashboard")
@app.get("/admin/metrics")
def admin_metrics(user: Any = Depends(get_current_user)):
    require_admin(user)
    with closing(connect()) as db:
        counts = db.execute(
            """SELECT COUNT(*) AS total_users,
                      SUM(CASE WHEN account_status = 'active' THEN 1 ELSE 0 END) AS active_users,
                      SUM(CASE WHEN account_status = 'pending' THEN 1 ELSE 0 END) AS pending_users,
                      SUM(CASE WHEN account_status = 'suspended' THEN 1 ELSE 0 END) AS suspended_users,
                      COALESCE(SUM(balance_cents), 0) AS total_balance
               FROM users"""
        ).fetchone()
        activity = db.execute(
            """SELECT COUNT(*) AS transaction_count,
                      COALESCE(SUM(amount_cents), 0) AS transaction_volume
               FROM transactions"""
        ).fetchone()
    return {
        "total_users": counts["total_users"],
        "active_users": counts["active_users"] or 0,
        "pending_users": counts["pending_users"] or 0,
        "suspended_users": counts["suspended_users"] or 0,
        "total_balance": cents_to_money(counts["total_balance"]),
        "transaction_count": activity["transaction_count"],
        "transaction_volume": cents_to_money(activity["transaction_volume"]),
    }


@app.post("/admin/accounts/{username}/status")
def admin_set_status(username: str, body: StatusRequest, user: Any = Depends(get_current_user)):
    require_admin(user)
    if body.status not in ("active", "pending", "suspended"):
        raise HTTPException(status_code=400, detail="Status must be active, pending or suspended")
    with closing(connect()) as db:
        try:
            with db.transaction():
                result = db.execute("UPDATE users SET account_status = ? WHERE username = ?", (body.status, username))
                if result.rowcount != 1:
                    raise HTTPException(status_code=404, detail=f"{username} does not exist")
                if body.status != "active":
                    db.execute("DELETE FROM sessions WHERE username = ?", (username,))
                add_notification(
                    db, username, "Account status updated",
                    f"Your account is now {body.status}.",
                )
        except INTEGRITY_ERRORS as exc:
            raise HTTPException(status_code=409, detail="Unable to update account status") from exc
    return {"message": f"{username} is now {body.status}"}
