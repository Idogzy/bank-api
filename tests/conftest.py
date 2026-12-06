import os
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

import main as bank


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("BOOTSTRAP_ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("BOOTSTRAP_ADMIN_NAME", raising=False)
    monkeypatch.delenv("BOOTSTRAP_ADMIN_PIN", raising=False)
    monkeypatch.setattr(bank, "DATABASE_URL", "")
    monkeypatch.setattr(bank, "DB_FILE", tmp_path / "test.sqlite")
    with TestClient(bank.app) as test_client:
        yield test_client


@pytest.fixture
def postgres_client(monkeypatch):
    database_url = os.getenv("TEST_POSTGRES_URL")
    if not database_url:
        pytest.skip("TEST_POSTGRES_URL is not configured")
    monkeypatch.setattr(bank, "DATABASE_URL", database_url)
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.delenv("BOOTSTRAP_ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("BOOTSTRAP_ADMIN_NAME", raising=False)
    monkeypatch.delenv("BOOTSTRAP_ADMIN_PIN", raising=False)
    with TestClient(bank.app) as test_client:
        yield test_client


@pytest.fixture
def otp_mailbox(monkeypatch):
    messages = []
    monkeypatch.setattr(
        bank, "send_otp_email", lambda recipient, code: messages.append((recipient, code))
    )
    return messages


def create_user(
    username: str,
    pin: str = "1234",
    balance_cents: int = 0,
    role: str = "user",
    account_status: str = "active",
):
    account_suffix = {"alice": 1, "bob": 3, "admin": 2, "carol": 4}.get(
        username, sum(ord(character) for character in username) % 1_000_000_000
    )
    with closing(bank.connect()) as db:
        db.execute(
            """
            INSERT INTO users
              (username, name, account_num, pin_hash, role, account_status,
               balance_cents, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                username,
                f"{username.title()} Example",
                f"7{account_suffix:09d}",
                bank.hash_pin(pin),
                role,
                account_status,
                balance_cents,
                bank.now(),
            ),
        )


def login(client: TestClient, username: str = "alice", pin: str = "1234", **extra):
    response = client.post("/login", json={"username": username, "pin": pin, **extra})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}
