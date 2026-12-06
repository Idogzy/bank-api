from contextlib import closing

import pytest

import main as bank
from conftest import create_user, login


def test_pin_hashing_and_registration_login_and_expiry(client):
    stored_hash = bank.hash_pin("1234")
    assert stored_hash != "1234"
    assert bank.verify_pin("1234", stored_hash)
    assert not bank.verify_pin("9999", stored_hash)
    assert not bank.verify_pin("1234", "not-a-valid-hash")

    registered = client.post(
        "/register", json={"name": "Alice Example", "username": "alice"}
    )
    assert registered.status_code == 201
    body = registered.json()
    assert len(body["pin"]) == 4 and body["pin"].isdigit()
    assert client.post("/login", json={"username": "alice", "pin": body["pin"]}).status_code == 403
    with closing(bank.connect()) as db:
        account = db.execute(
            "SELECT pin_hash FROM users WHERE username = 'alice'"
        ).fetchone()
        assert account["pin_hash"] != body["pin"]
        db.execute("UPDATE users SET account_status = 'active' WHERE username = 'alice'")

    headers = login(client, pin=body["pin"])
    assert client.get("/me", headers=headers).json()["username"] == "alice"
    assert client.get("/me").status_code == 401
    with closing(bank.connect()) as db:
        db.execute(
            "UPDATE sessions SET expires_at = ?",
            ("2000-01-01T00:00:00+00:00",),
        )
    assert client.get("/me", headers=headers).status_code == 401


def test_login_rate_limit(client):
    create_user("alice")
    for _ in range(bank.AUTH_FAILURE_LIMIT):
        assert client.post(
            "/login", json={"username": "alice", "pin": "9999"}
        ).status_code == 401
    assert client.post(
        "/login", json={"username": "alice", "pin": "1234"}
    ).status_code == 429


def test_deposit_withdraw_transfer_and_complete_rollback(client):
    create_user("alice", balance_cents=100_000)
    create_user("bob")
    alice = login(client)
    bob = login(client, "bob")

    assert client.post("/deposit", headers=alice, json={"amount": "12.35"}).json()["balance"] == 1012.35
    assert client.post(
        "/withdraw", headers=alice,
        json={"amount": "5.00", "pin": "1234"},
    ).json()["balance"] == 1007.35
    assert client.post(
        "/transfer", headers=alice,
        json={"amount": "20.00", "pin": "1234", "account_number": "7000000003"},
    ).json()["balance"] == 987.35
    assert client.get("/balance", headers=bob).json()["balance"] == 20.0

    alice_tx_count = client.get("/transactions", headers=alice).json()["total"]
    insufficient = client.post(
        "/withdraw", headers=alice,
        json={"amount": "10000", "pin": "1234"},
    )
    assert insufficient.status_code == 400
    failed_transfer = client.post(
        "/transfer", headers=alice,
        json={"amount": "10000", "pin": "1234", "account_number": "7000000003"},
    )
    assert failed_transfer.status_code == 400
    assert client.get("/balance", headers=alice).json()["balance"] == 987.35
    assert client.get("/balance", headers=bob).json()["balance"] == 20.0
    assert client.get("/transactions", headers=alice).json()["total"] == alice_tx_count

    with closing(bank.connect()) as db:
        db.execute(
            """CREATE TRIGGER fail_alice_deposit BEFORE INSERT ON transactions
               WHEN NEW.username = 'alice' AND NEW.transaction_type = 'deposit'
               BEGIN SELECT RAISE(ABORT, 'forced ledger failure'); END"""
        )
    failed_deposit = client.post(
        "/deposit", headers=alice, json={"amount": "50.00"}
    )
    assert failed_deposit.status_code == 409
    assert client.get("/balance", headers=alice).json()["balance"] == 987.35
    assert client.get("/transactions", headers=alice).json()["total"] == alice_tx_count
    assert len(client.get("/notifications", headers=alice).json()["notifications"]) == 3

    with closing(bank.connect()) as db:
        db.execute("DROP TRIGGER fail_alice_deposit")
        db.execute(
            """CREATE TRIGGER fail_bob_transfer BEFORE INSERT ON transactions
               WHEN NEW.username = 'bob' AND NEW.transaction_type = 'deposit'
               BEGIN SELECT RAISE(ABORT, 'forced recipient ledger failure'); END"""
        )
    failed_transfer = client.post(
        "/transfer", headers=alice,
        json={"amount": "10.00", "pin": "1234", "account_number": "7000000003"},
    )
    assert failed_transfer.status_code == 409
    assert client.get("/balance", headers=alice).json()["balance"] == 987.35
    assert client.get("/balance", headers=bob).json()["balance"] == 20.0
    assert client.get("/transactions", headers=alice).json()["total"] == alice_tx_count
    assert len(client.get("/notifications", headers=alice).json()["notifications"]) == 3


def test_pin_guessing_and_pin_change_revoke_sessions(client):
    create_user("alice", balance_cents=10_000)
    headers = login(client)
    for _ in range(bank.AUTH_FAILURE_LIMIT):
        response = client.post(
            "/withdraw", headers=headers,
            json={"amount": "1.00", "pin": "9999"},
        )
        assert response.status_code == 401
    assert client.post(
        "/withdraw", headers=headers,
        json={"amount": "1.00", "pin": "1234"},
    ).status_code == 429

    create_user("carol")
    carol_headers = login(client, "carol")
    changed = client.post(
        "/change-pin", headers=carol_headers,
        json={"current_pin": "1234", "new_pin": "5678", "confirm_pin": "5678"},
    )
    assert changed.status_code == 200
    assert client.get("/me", headers=carol_headers).status_code == 401
    assert client.post("/login", json={"username": "carol", "pin": "5678"}).status_code == 200


def test_ownership_admin_beneficiaries_notifications_and_history(client):
    create_user("alice", balance_cents=10_000)
    create_user("bob")
    create_user("admin", role="admin")
    alice = login(client)
    bob = login(client, "bob")
    admin = login(client, "admin")

    assert client.get("/admin/users", headers=alice).status_code == 403
    assert client.get("/admin/users", headers=admin).status_code == 200
    added = client.post(
        "/beneficiaries", headers=alice,
        json={"account_number": "7000000003", "nickname": " Bob "},
    )
    assert added.status_code == 201
    assert added.json()["nickname"] == "Bob"
    assert client.get("/beneficiaries", headers=bob).json()["beneficiaries"] == []
    assert client.post(
        "/beneficiaries", headers=alice,
        json={"account_number": "7000000003", "nickname": "Bob"},
    ).status_code == 409

    assert client.post(
        "/deposit", headers=bob, json={"amount": "10.00", "description": "Gift"}
    ).status_code == 200
    bob_transaction = client.get("/transactions", headers=bob).json()["transactions"][0]
    assert client.get(
        f"/transactions/{bob_transaction['reference']}", headers=alice
    ).status_code == 404
    notifications = client.get("/notifications", headers=bob).json()
    assert notifications["unread"] == 1
    notification_id = notifications["notifications"][0]["id"]
    assert client.post(f"/notifications/{notification_id}/read", headers=alice).status_code == 404
    assert client.post(
        f"/notifications/{notification_id}/read", headers=bob
    ).status_code == 200
    assert client.get("/notifications", headers=bob).json()["unread"] == 0

    assert client.post(
        "/admin/accounts/bob/status", headers=admin, json={"status": "suspended"}
    ).status_code == 200
    assert client.post("/login", json={"username": "bob", "pin": "1234"}).status_code == 403


def test_validation_profile_and_transaction_filters(client):
    create_user("alice")
    headers = login(client)
    assert client.post(
        "/register", json={"name": "Al", "username": "invalid"}
    ).status_code == 422
    assert client.post(
        "/deposit", headers=headers, json={"amount": "-1"}
    ).status_code == 422
    assert client.get(
        "/transactions?page=0", headers=headers
    ).status_code == 422
    assert client.get(
        "/transactions?page_size=101", headers=headers
    ).status_code == 422
    assert client.get(
        "/transactions?transaction_type=unknown", headers=headers
    ).status_code == 422
    assert client.get(
        "/transactions?date_from=not-a-date", headers=headers
    ).status_code == 400
    assert client.get(
        "/transactions?date_from=2026-02-02&date_to=2026-02-01", headers=headers
    ).status_code == 400

    assert client.patch(
        "/me", headers=headers,
        json={"name": "Alice Sample", "email": "alice@example.test", "address": "<b>home</b>"},
    ).json()["email"] == "alice@example.test"
    assert client.patch(
        "/me", headers=headers, json={"email": "invalid-email"}
    ).status_code == 422
    profile = client.get("/me", headers=headers).json()
    assert profile["address"] == "<b>home</b>"


def test_two_factor_challenges_expire_and_are_single_use(client):
    create_user("alice")
    headers = login(client)

    expired = client.post("/2fa/enable", headers=headers).json()["demo_code"]
    with closing(bank.connect()) as db:
        db.execute(
            "UPDATE users SET two_factor_code_expires = ? WHERE username = 'alice'",
            ("2000-01-01T00:00:00+00:00",),
        )
    assert client.post(
        "/2fa/confirm", headers=headers, json={"code": expired}
    ).status_code == 400

    enrollment_code = client.post("/2fa/enable", headers=headers).json()["demo_code"]
    assert client.post(
        "/2fa/confirm", headers=headers, json={"code": enrollment_code}
    ).json()["enabled"] is True
    assert client.post(
        "/2fa/confirm", headers=headers, json={"code": enrollment_code}
    ).status_code == 400
    assert client.post(
        "/login", json={"username": "alice", "pin": "1234", "otp": enrollment_code}
    ).status_code == 401

    login_code = client.post("/2fa/enable", headers=headers).json()["demo_code"]
    assert client.post(
        "/login", json={"username": "alice", "pin": "1234", "otp": login_code}
    ).status_code == 200
    assert client.post(
        "/login", json={"username": "alice", "pin": "1234", "otp": login_code}
    ).status_code == 401
