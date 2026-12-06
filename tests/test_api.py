from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
from pathlib import Path
from uuid import uuid4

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


def test_invalid_authentication_and_logout_revoke_session(client):
    create_user("alice")

    assert client.get("/me", headers={"Authorization": "Basic invalid"}).status_code == 401
    assert client.get(
        "/me", headers={"Authorization": "Bearer not-a-session"}
    ).status_code == 401
    assert client.post(
        "/login", json={"username": "alice", "pin": "9999"}
    ).status_code == 401

    headers = login(client)
    token = headers["Authorization"].removeprefix("Bearer ")
    with closing(bank.connect()) as db:
        session = db.execute(
            "SELECT token_hash FROM sessions WHERE username = 'alice'"
        ).fetchone()
        assert session["token_hash"] != token

    assert client.post("/logout", headers=headers).status_code == 200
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


def test_login_rate_limit_reserves_slots_before_concurrent_verification(client):
    create_user("alice")
    with ThreadPoolExecutor(max_workers=10) as executor:
        responses = list(executor.map(
            lambda _: client.post(
                "/login", json={"username": "alice", "pin": "9999"}
            ),
            range(10),
        ))

    assert sum(response.status_code == 401 for response in responses) == bank.AUTH_FAILURE_LIMIT
    assert sum(response.status_code == 429 for response in responses) == 10 - bank.AUTH_FAILURE_LIMIT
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


def test_transaction_rolls_back_when_commit_fails():
    connection = sqlite3.connect(":memory:", isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("CREATE TABLE parents (id INTEGER PRIMARY KEY)")
    connection.execute(
        """CREATE TABLE children (
             parent_id INTEGER REFERENCES parents(id) DEFERRABLE INITIALLY DEFERRED
           )"""
    )
    db = bank.Database(connection)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            with db.transaction():
                db.execute("INSERT INTO children (parent_id) VALUES (?)", (99,))

        assert db.execute("SELECT COUNT(*) AS count FROM children").fetchone()["count"] == 0
        db.execute("INSERT INTO parents (id) VALUES (?)", (99,))
    finally:
        db.close()


def test_vercel_requires_database_url_instead_of_falling_back_to_sqlite(
    monkeypatch, tmp_path
):
    database_file = tmp_path / "vercel.sqlite"
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(bank, "DATABASE_URL", "")
    monkeypatch.setattr(bank, "DB_FILE", database_file)

    with pytest.raises(RuntimeError, match="Vercel deployments require DATABASE_URL"):
        bank.connect()
    with pytest.raises(RuntimeError, match="Vercel deployments require DATABASE_URL"):
        bank.initialize_database()

    assert not database_file.exists()


def test_profile_rendering_uses_safe_text_nodes(client):
    source = (Path(bank.BASE_DIR) / "frontend" / "app.js").read_text()

    assert ".innerHTML" not in source
    assert ".outerHTML" not in source
    assert "insertAdjacentHTML" not in source
    assert "node.textContent = text" in source
    assert "sessionStorage.setItem" in source
    assert "sessionStorage.removeItem" in source
    assert "localStorage.setItem" not in source
    assert client.get("/app").status_code == 200


def test_legacy_endpoint_aliases_and_health_endpoints_remain_available(client):
    create_user("alice")
    headers = login(client)

    assert client.get("/").status_code == 200
    assert client.get("/health/live").status_code == 200
    assert client.get("/health/ready").status_code == 200
    assert client.get("/app").status_code == 200
    assert client.get("/profile", headers=headers).status_code == 200
    assert client.get("/account-statement", headers=headers).status_code == 200
    assert client.get("/statement", headers=headers).status_code == 200
    assert client.get("/statements", headers=headers).status_code == 200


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


def test_pin_change_rolls_back_if_session_revocation_fails(client):
    create_user("alice")
    headers = login(client)
    with closing(bank.connect()) as db:
        db.execute(
            """CREATE TRIGGER fail_session_revocation BEFORE DELETE ON sessions
               BEGIN SELECT RAISE(ABORT, 'forced session deletion failure'); END"""
        )

    response = client.post(
        "/change-pin",
        headers=headers,
        json={"current_pin": "1234", "new_pin": "5678", "confirm_pin": "5678"},
    )

    assert response.status_code == 409
    assert client.get("/me", headers=headers).status_code == 200
    assert client.post("/login", json={"username": "alice", "pin": "1234"}).status_code == 200
    assert client.post("/login", json={"username": "alice", "pin": "5678"}).status_code == 401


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
    assert client.post(
        "/admin/accounts/bob/status", headers=admin, json={"status": "invalid"}
    ).status_code == 400


def test_admin_status_change_rolls_back_if_notification_fails(client):
    create_user("alice")
    create_user("admin", role="admin")
    admin = login(client, "admin")
    with closing(bank.connect()) as db:
        db.execute(
            """CREATE TRIGGER fail_status_notification BEFORE INSERT ON notifications
               WHEN NEW.username = 'alice'
               BEGIN SELECT RAISE(ABORT, 'forced notification failure'); END"""
        )

    response = client.post(
        "/admin/accounts/alice/status",
        headers=admin,
        json={"status": "suspended"},
    )

    assert response.status_code == 409
    assert client.post("/login", json={"username": "alice", "pin": "1234"}).status_code == 200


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
    assert client.get(
        "/transactions?date_from=20260201", headers=headers
    ).status_code == 400
    assert client.get(
        "/statement?date_from=not-a-date", headers=headers
    ).status_code == 400
    assert client.get(
        "/statement?date_from=2026-01-01-extra", headers=headers
    ).status_code == 422

    assert client.patch(
        "/me", headers=headers,
        json={"name": "Alice Sample", "email": "alice@example.test", "address": "<b>home</b>"},
    ).json()["email"] == "alice@example.test"
    assert client.patch(
        "/me", headers=headers, json={"email": "invalid-email"}
    ).status_code == 422
    profile = client.get("/me", headers=headers).json()
    assert profile["address"] == "<b>home</b>"


def test_two_factor_challenges_expire_and_are_single_use(client, otp_mailbox):
    create_user("alice")
    headers = login(client)
    assert client.patch(
        "/me", headers=headers, json={"email": "alice@example.test"}
    ).status_code == 200

    response = client.post("/2fa/enable", headers=headers)
    assert response.status_code == 200
    expired = otp_mailbox[-1][1]
    assert "demo_code" not in response.json()
    assert expired not in response.text
    with closing(bank.connect()) as db:
        challenge = db.execute(
            "SELECT two_factor_code_hash FROM users WHERE username = 'alice'"
        ).fetchone()["two_factor_code_hash"]
    assert challenge != expired
    assert bank.verify_otp(expired, challenge)
    with closing(bank.connect()) as db:
        db.execute(
            "UPDATE users SET two_factor_code_expires = ? WHERE username = 'alice'",
            ("2000-01-01T00:00:00+00:00",),
        )
    assert client.post(
        "/2fa/confirm", headers=headers, json={"code": expired}
    ).status_code == 400

    enrollment_response = client.post("/2fa/enable", headers=headers)
    enrollment_code = otp_mailbox[-1][1]
    assert enrollment_code not in enrollment_response.text
    assert client.post(
        "/2fa/confirm", headers=headers, json={"code": enrollment_code}
    ).json()["enabled"] is True
    assert client.post(
        "/2fa/confirm", headers=headers, json={"code": enrollment_code}
    ).status_code == 400
    assert client.post(
        "/login", json={"username": "alice", "pin": "1234", "otp": enrollment_code}
    ).status_code == 401

    response = client.post("/2fa/enable", headers=headers)
    login_code = otp_mailbox[-1][1]
    assert "demo_code" not in response.json()
    assert login_code not in response.text
    assert client.post(
        "/login", json={"username": "alice", "pin": "1234", "otp": login_code}
    ).status_code == 200
    assert client.post(
        "/login", json={"username": "alice", "pin": "1234", "otp": login_code}
    ).status_code == 401


def test_two_factor_wrong_attempts_invalidate_challenge(client, otp_mailbox):
    create_user("alice")
    headers = login(client)
    client.patch("/me", headers=headers, json={"email": "alice@example.test"})
    enrollment_response = client.post("/2fa/enable", headers=headers)
    code = otp_mailbox[-1][1]

    assert enrollment_response.status_code == 200
    assert code not in enrollment_response.text
    for attempt in range(bank.OTP_MAX_ATTEMPTS):
        wrong_code = "000000" if code != "000000" else "000001"
        response = client.post(
            "/2fa/confirm", headers=headers, json={"code": wrong_code}
        )
        assert response.status_code == 400
        if attempt == bank.OTP_MAX_ATTEMPTS - 1:
            with closing(bank.connect()) as db:
                challenge = db.execute(
                    """SELECT two_factor_code_hash, two_factor_code_expires
                       FROM users WHERE username = 'alice'"""
                ).fetchone()
                assert challenge["two_factor_code_hash"] is None
                assert challenge["two_factor_code_expires"] is None

    assert client.post(
        "/2fa/confirm", headers=headers, json={"code": code}
    ).status_code == 429
    assert client.get("/2fa/status", headers=headers).json()["enabled"] is False


def test_two_factor_login_wrong_attempts_and_missing_code(client, otp_mailbox):
    create_user("alice")
    headers = login(client)
    client.patch("/me", headers=headers, json={"email": "alice@example.test"})
    client.post("/2fa/enable", headers=headers)
    enrollment_code = otp_mailbox[-1][1]
    assert client.post(
        "/2fa/confirm", headers=headers, json={"code": enrollment_code}
    ).status_code == 200

    assert client.post("/login", json={"username": "alice", "pin": "1234"}).status_code == 401
    login_code = otp_mailbox[-1][1]
    with closing(bank.connect()) as db:
        db.execute(
            "DELETE FROM auth_attempts WHERE username = 'alice' AND operation = 'login'"
        )
    for _ in range(bank.OTP_MAX_ATTEMPTS):
        wrong_code = "000000" if login_code != "000000" else "000001"
        assert client.post(
            "/login",
            json={"username": "alice", "pin": "1234", "otp": wrong_code},
        ).status_code == 401

    with closing(bank.connect()) as db:
        challenge = db.execute(
            "SELECT two_factor_code_hash FROM users WHERE username = 'alice'"
        ).fetchone()["two_factor_code_hash"]
        assert challenge is None
    assert client.post(
        "/login", json={"username": "alice", "pin": "1234", "otp": login_code}
    ).status_code == 429


def test_login_requests_an_email_code_after_password_verification(client, otp_mailbox):
    create_user("alice")
    headers = login(client)
    client.patch("/me", headers=headers, json={"email": "alice@example.test"})
    client.post("/2fa/enable", headers=headers)
    enrollment_code = otp_mailbox[-1][1]
    assert client.post(
        "/2fa/confirm", headers=headers, json={"code": enrollment_code}
    ).status_code == 200
    assert client.patch(
        "/me", headers=headers, json={"email": "attacker@example.test"}
    ).status_code == 400
    assert client.post("/logout", headers=headers).status_code == 200

    response = client.post("/login", json={"username": "alice", "pin": "1234"})

    assert response.status_code == 401
    assert "sent to your account email" in response.json()["detail"]
    assert "otp" not in response.json()
    login_code = otp_mailbox[-1][1]
    assert login_code not in response.text
    authenticated = client.post(
        "/login",
        json={"username": "alice", "pin": "1234", "otp": login_code},
    )
    assert authenticated.status_code == 200
    assert "token" in authenticated.json()


def test_two_factor_requires_email_and_delivery_failure_clears_challenge(client, monkeypatch):
    create_user("alice")
    headers = login(client)
    assert client.post("/2fa/enable", headers=headers).status_code == 400
    client.patch("/me", headers=headers, json={"email": "alice@example.test"})

    def fail_delivery(recipient, code):
        raise RuntimeError("private SMTP configuration detail")

    monkeypatch.setattr(bank, "send_otp_email", fail_delivery)
    response = client.post("/2fa/enable", headers=headers)

    assert response.status_code == 503
    assert "private SMTP" not in response.text
    with closing(bank.connect()) as db:
        challenge = db.execute(
            "SELECT two_factor_code_hash FROM users WHERE username = 'alice'"
        ).fetchone()["two_factor_code_hash"]
        assert challenge is None


def test_two_factor_challenge_cannot_be_consumed_by_two_concurrent_logins(
    client, otp_mailbox
):
    create_user("alice")
    headers = login(client)
    client.patch("/me", headers=headers, json={"email": "alice@example.test"})
    client.post("/2fa/enable", headers=headers)
    enrollment_code = otp_mailbox[-1][1]
    assert client.post(
        "/2fa/confirm", headers=headers, json={"code": enrollment_code}
    ).status_code == 200
    issue_response = client.post("/2fa/enable", headers=headers)
    login_code = otp_mailbox[-1][1]
    assert "demo_code" not in issue_response.json()
    assert login_code not in issue_response.text

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(
            lambda _: client.post(
                "/login",
                json={"username": "alice", "pin": "1234", "otp": login_code},
            ),
            range(2),
        ))

    assert sorted(response.status_code for response in responses) == [200, 401]


def test_concurrent_withdrawals_cannot_overdraw_account(client):
    create_user("alice", balance_cents=1_000)
    headers = login(client)

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(
            lambda _: client.post(
                "/withdraw",
                headers=headers,
                json={"amount": "8.00", "pin": "1234"},
            ),
            range(2),
        ))

    assert sorted(response.status_code for response in responses) == [200, 400]
    assert client.get("/balance", headers=headers).json()["balance"] == 2.0
    assert client.get("/transactions", headers=headers).json()["total"] == 1


def test_concurrent_opposite_direction_transfers_are_safe(client):
    create_user("alice", balance_cents=10_000)
    create_user("bob", balance_cents=10_000)
    alice = login(client)
    bob = login(client, "bob")
    requests = [
        (alice, "7000000003"),
        (bob, "7000000001"),
    ]

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(
            lambda args: client.post(
                "/transfer",
                headers=args[0],
                json={
                    "amount": "1.00",
                    "pin": "1234",
                    "account_number": args[1],
                },
            ),
            requests,
        ))

    assert [response.status_code for response in responses] == [200, 200]
    assert client.get("/balance", headers=alice).json()["balance"] == 100.0
    assert client.get("/balance", headers=bob).json()["balance"] == 100.0


def test_export_rejects_invalid_filters(client):
    create_user("alice")
    headers = login(client)
    assert client.get("/transactions/export", headers=headers).status_code == 200
    assert client.get(
        "/transactions/export?transaction_type=unknown", headers=headers
    ).status_code == 422
    assert client.get(
        "/transactions/export?date_from=2026-01-01-extra", headers=headers
    ).status_code == 422


def test_postgres_startup_transactions_and_concurrent_balance_safety(
    postgres_client, otp_mailbox
):
    username = f"pg{uuid4().hex[:16]}"
    account_suffix = uuid4().int % 1_000_000_000
    with closing(bank.connect()) as db:
        db.execute(
            """
            INSERT INTO users
              (username, name, account_num, pin_hash, account_status,
               balance_cents, created_at)
            VALUES (?, ?, ?, ?, 'active', 1000, ?)
            """,
            (
                username,
                "Postgres Customer",
                f"7{account_suffix:09d}",
                bank.hash_pin("1234"),
                bank.now(),
            ),
        )
    headers = login(postgres_client, username)

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(
            lambda _: postgres_client.post(
                "/withdraw",
                headers=headers,
                json={"amount": "8.00", "pin": "1234"},
            ),
            range(2),
        ))

    assert sorted(response.status_code for response in responses) == [200, 400]
    assert postgres_client.get("/balance", headers=headers).json()["balance"] == 2.0
    assert postgres_client.get("/health/ready").json()["database"] == "ok"

    peer_username = f"peer{uuid4().hex[:16]}"
    peer_account = f"7{(account_suffix + 1) % 1_000_000_000:09d}"
    with closing(bank.connect()) as db:
        db.execute(
            """
            INSERT INTO users
              (username, name, account_num, pin_hash, account_status,
               balance_cents, created_at)
            VALUES (?, ?, ?, ?, 'active', 10000, ?)
            """,
            (
                peer_username,
                "Postgres Peer",
                peer_account,
                bank.hash_pin("1234"),
                bank.now(),
            ),
        )
    peer_headers = login(postgres_client, peer_username)

    with ThreadPoolExecutor(max_workers=2) as executor:
        transfers = list(executor.map(
            lambda args: postgres_client.post(
                "/transfer",
                headers=args[0],
                json={"amount": "1.00", "pin": "1234", "account_number": args[1]},
            ),
            [(headers, peer_account), (peer_headers, f"7{account_suffix:09d}")],
        ))

    assert [response.status_code for response in transfers] == [200, 200]
    assert postgres_client.get("/balance", headers=headers).json()["balance"] == 2.0
    assert postgres_client.get("/balance", headers=peer_headers).json()["balance"] == 100.0

    assert postgres_client.patch(
        "/me", headers=headers, json={"email": "postgres@example.test"}
    ).status_code == 200
    postgres_client.post("/2fa/enable", headers=headers)
    enrollment_code = otp_mailbox[-1][1]
    for _ in range(2):
        wrong_code = "000000" if enrollment_code != "000000" else "000001"
        assert postgres_client.post(
            "/2fa/confirm", headers=headers, json={"code": wrong_code}
        ).status_code == 400
    assert postgres_client.post(
        "/2fa/confirm", headers=headers, json={"code": enrollment_code}
    ).status_code == 200
