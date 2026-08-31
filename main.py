from __future__ import annotations

import hashlib
import hmac
import io
import csv
import os
import secrets
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

BASE_DIR = Path(__file__).parent
DB_FILE = BASE_DIR / "bank.db"
LEGACY_FILE = BASE_DIR / "users.json"
SESSION_TTL_SECONDS = 60 * 60 * 24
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

app = FastAPI(
    title="Mario Bank API",
    version="2.0.0",
    description="A secure foundation for customer accounts and money movement.",
)


class LoginRequest(BaseModel):
    username: str = Field(min_length=3, max_length=50)
    pin: str = Field(min_length=4, max_length=4)
    otp: str | None = Field(default=None, max_length=6)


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
    pin: str = Field(min_length=4, max_length=4)


class TransferRequest(WithdrawRequest):
    account_number: str = Field(pattern=r"^7\d{9}$")


class ChangePinRequest(BaseModel):
    current_pin: str = Field(min_length=4, max_length=4)
    new_pin: str = Field(min_length=4, max_length=4)
    confirm_pin: str = Field(min_length=4, max_length=4)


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


class BeneficiaryRequest(BaseModel):
    account_number: str = Field(pattern=r"^7\d{9}$")
    nickname: str = Field(min_length=1, max_length=80)


class BeneficiaryUpdateRequest(BaseModel):
    nickname: str = Field(min_length=1, max_length=80)


class TwoFactorCodeRequest(BaseModel):
    code: str = Field(min_length=6, max_length=6)


class PinOnlyRequest(BaseModel):
    pin: str = Field(min_length=4, max_length=4)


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
        except BaseException:
            self.rollback()
            raise
        else:
            self.commit()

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


def connect() -> Database:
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
    migrate_legacy_users(db)


def migrate_legacy_users(db: Database) -> None:
    if not LEGACY_FILE.exists() or db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
        return
    import json

    with LEGACY_FILE.open(encoding="utf-8") as file:
        legacy_users = json.load(file)
    now = datetime.now(timezone.utc).isoformat()
    for user in legacy_users.values():
        db.execute(
            """
            INSERT INTO users
              (username, name, account_num, pin_hash, role, account_status, balance_cents, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user["username"],
                user["name"],
                user["account_num"],
                hash_pin(user["pin"]),
                user.get("status", "user"),
                user.get("account_status", "pending"),
                round(float(user.get("balance", 0)) * 100),
                now,
            ),
        )
        for transaction in user.get("transactions", []):
            db.execute(
                """
                INSERT INTO transactions
                  (username, transaction_type, amount_cents, description, reference, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    user["username"],
                    transaction["type"],
                    round(float(transaction["amount"]) * 100),
                    transaction.get("description", ""),
                    secrets.token_urlsafe(18),
                    transaction.get("date", now),
                ),
            )


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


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


def generate_demo_code() -> str:
    return "".join(str(secrets.randbelow(10)) for _ in range(6))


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


initialize_database()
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
def login(body: LoginRequest):
    with closing(connect()) as db:
        user = db.execute("SELECT * FROM users WHERE username = ?", (body.username,)).fetchone()
        if user is None or not verify_pin(body.pin, user["pin_hash"]):
            raise HTTPException(status_code=401, detail="Incorrect username or pin")
        if user["account_status"] == "pending":
            raise HTTPException(status_code=403, detail="Your account is still pending, wait for activation")
        if user["account_status"] != "active":
            raise HTTPException(status_code=403, detail="Your account has been suspended. Please contact customer care")
        if user["two_factor_enabled"]:
            if (not body.otp or len(body.otp) != 6 or not user["two_factor_code_hash"]
                    or not user["two_factor_code_expires"]):
                raise HTTPException(status_code=401, detail="Two-factor code required")
            if user["two_factor_code_expires"] <= now() or not hmac.compare_digest(
                user["two_factor_code_hash"], hashlib.sha256(body.otp.encode()).hexdigest()
            ):
                raise HTTPException(status_code=401, detail="Invalid or expired two-factor code")
        token = secrets.token_urlsafe(32)
        db.execute(
            "INSERT INTO sessions (token_hash, username, expires_at, created_at) VALUES (?, ?, ?, ?)",
            (
                token_digest(token),
                user["username"],
                datetime.fromtimestamp(datetime.now().timestamp() + SESSION_TTL_SECONDS, timezone.utc).isoformat(),
                now(),
            ),
        )
    return {"token": token, "user": profile(user), "expires_in": SESSION_TTL_SECONDS}


@app.post("/register", status_code=status.HTTP_201_CREATED)
def register(body: RegisterRequest):
    with closing(connect()) as db:
        if db.execute("SELECT 1 FROM users WHERE username = ?", (body.username,)).fetchone():
            raise HTTPException(status_code=409, detail="Username already exists. Try another")
        pin = "".join(str(secrets.randbelow(10)) for _ in range(4))
        db.execute(
            """
            INSERT INTO users
              (username, name, account_num, pin_hash, account_status, created_at)
            VALUES (?, ?, ?, ?, 'pending', ?)
            """,
            (body.username, body.name, generate_account_number(db), hash_pin(pin), now()),
        )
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
        with db.transaction():
            db.execute(
                "UPDATE users SET balance_cents = balance_cents + ? WHERE username = ?",
                (amount_cents, user["username"]),
            )
            add_transaction(db, user["username"], "deposit", amount_cents, body.description)
            add_notification(db, user["username"], "Deposit received", f"{cents_to_money(amount_cents):,.2f} was added to your account.")
            balance_cents = db.execute(
                "SELECT balance_cents FROM users WHERE username = ?", (user["username"],)
            ).fetchone()["balance_cents"]
    return {"message": "Money deposited successfully", "balance": cents_to_money(balance_cents)}


@app.post("/withdraw")
def withdraw(body: WithdrawRequest, user: Any = Depends(get_current_user)):
    amount_cents = money_to_cents(body.amount)
    if not verify_pin(body.pin, user["pin_hash"]):
        raise HTTPException(status_code=401, detail="Incorrect pin")
    with closing(connect()) as db:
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
    return {"message": "Transaction successful", "balance": cents_to_money(balance_cents)}


@app.post("/transfer")
def transfer(body: TransferRequest, user: Any = Depends(get_current_user)):
    amount_cents = money_to_cents(body.amount)
    if body.account_number == user["account_num"]:
        raise HTTPException(status_code=400, detail="Cannot transfer to self")
    if not verify_pin(body.pin, user["pin_hash"]):
        raise HTTPException(status_code=401, detail="Incorrect pin")
    with closing(connect()) as db:
        with db.transaction():
            recipient = db.execute(
                "SELECT * FROM users WHERE account_num = ? AND account_status = 'active'",
                (body.account_number,),
            ).fetchone()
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
    search: str = "",
    transaction_type: str = "",
    type: str = "",
    date_from: str = "",
    date_to: str = "",
    start_date: str = "",
    end_date: str = "",
    page: int = 1,
    page_size: int = 20,
    user: Any = Depends(get_current_user),
):
    transaction_type = transaction_type or type
    date_from = date_from or start_date
    date_to = date_to or end_date
    page = max(page, 1)
    page_size = min(max(page_size, 1), 10000)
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
    search: str = "",
    transaction_type: str = "",
    type: str = "",
    date_from: str = "",
    date_to: str = "",
    start_date: str = "",
    end_date: str = "",
    user: Any = Depends(get_current_user),
):
    result = transactions(
        search=search, transaction_type=transaction_type or type,
        date_from=date_from or start_date, date_to=date_to or end_date,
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
    date_from: str = "",
    date_to: str = "",
    start_date: str = "",
    end_date: str = "",
    user: Any = Depends(get_current_user),
):
    result = transactions(
        date_from=date_from or start_date, date_to=date_to or end_date,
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
    return {"enabled": bool(user["two_factor_enabled"]), "method": "demo_otp"}


@app.post("/2fa/enable")
def enable_two_factor(user: Any = Depends(get_current_user)):
    code = generate_demo_code()
    with closing(connect()) as db:
        db.execute(
            """UPDATE users SET two_factor_code_hash = ?, two_factor_code_expires = ?
               WHERE username = ?""",
            (hashlib.sha256(code.encode()).hexdigest(),
             datetime.fromtimestamp(datetime.now().timestamp() + 600, timezone.utc).isoformat(),
             user["username"]),
        )
    return {
        "enabled": False,
        "demo_code": code,
        "message": "Demo 2FA code generated. In production, deliver OTP through a trusted authenticator or provider.",
    }


@app.post("/2fa/confirm")
def confirm_two_factor(body: TwoFactorCodeRequest, user: Any = Depends(get_current_user)):
    with closing(connect()) as db:
        record = db.execute(
            "SELECT two_factor_code_hash, two_factor_code_expires FROM users WHERE username = ?",
            (user["username"],),
        ).fetchone()
        if (not record["two_factor_code_hash"] or not record["two_factor_code_expires"]
                or record["two_factor_code_expires"] <= now()
                or not hmac.compare_digest(record["two_factor_code_hash"], hashlib.sha256(body.code.encode()).hexdigest())):
            raise HTTPException(status_code=400, detail="Invalid or expired demo code")
        db.execute(
            "UPDATE users SET two_factor_enabled = ? WHERE username = ?",
            (True, user["username"]),
        )
    return {"enabled": True, "message": "Demo two-factor authentication enabled"}


@app.post("/2fa/disable")
def disable_two_factor(body: PinOnlyRequest, user: Any = Depends(get_current_user)):
    if not verify_pin(body.pin, user["pin_hash"]):
        raise HTTPException(status_code=401, detail="Incorrect pin")
    with closing(connect()) as db:
        db.execute(
            """UPDATE users SET two_factor_enabled = ?,
                      two_factor_code_hash = NULL,
                      two_factor_code_expires = NULL WHERE username = ?""",
            (False, user["username"]),
        )
    return {"enabled": False, "message": "Two-factor authentication disabled"}


@app.post("/change-pin")
def change_pin(body: ChangePinRequest, user: Any = Depends(get_current_user)):
    if not verify_pin(body.current_pin, user["pin_hash"]):
        raise HTTPException(status_code=401, detail="Wrong pin")
    if not body.new_pin.isdigit():
        raise HTTPException(status_code=400, detail="New pin must only contain numbers")
    if any(body.new_pin.count(digit) >= 3 for digit in body.new_pin):
        raise HTTPException(status_code=400, detail="Pin must contain different numbers")
    if body.new_pin == body.current_pin:
        raise HTTPException(status_code=400, detail="New pin can not be the same with current pin")
    if body.new_pin != body.confirm_pin:
        raise HTTPException(status_code=400, detail="New pin must match confirm pin")
    with closing(connect()) as db:
        db.execute("UPDATE users SET pin_hash = ? WHERE username = ?", (hash_pin(body.new_pin), user["username"]))
        db.execute("DELETE FROM sessions WHERE username = ?", (user["username"],))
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
        result = db.execute("UPDATE users SET account_status = ? WHERE username = ?", (body.status, username))
        if result.rowcount != 1:
            raise HTTPException(status_code=404, detail=f"{username} does not exist")
        if body.status != "active":
            db.execute("DELETE FROM sessions WHERE username = ?", (username,))
        add_notification(
            db, username, "Account status updated",
            f"Your account is now {body.status}.",
        )
    return {"message": f"{username} is now {body.status}"}
