# SPDX-License-Identifier: AGPL-3.0-or-later
"""Failed sign-in limits, and the visitor address they rely on."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from app.config import Settings
from app.db import SessionLocal
from app.models import IPBlock, LoginAttempt, UserSession, utcnow
from app.services import auth as auth_service, login_limits, support as support_service

GOOD = "correct-horse-battery"


@pytest.fixture(autouse=True)
def _fast_hashing(monkeypatch):
    real = auth_service.hash_password
    monkeypatch.setattr(auth_service, "hash_password", lambda p: real(p, iterations=1000))
    monkeypatch.setattr(auth_service, "needs_rehash", lambda h: False)


def sign_in(client, name, password="wrong-password", xff="198.51.100.1"):
    client.cookies.clear()
    csrf = client.get("/login").cookies.get("fb_csrf")
    return client.post("/login", data={"identifier": name, "password": password, "csrf_token": csrf}, headers={"x-forwarded-for": xff}, follow_redirects=False)


def test_guessing_is_stopped_even_with_the_right_password_and_a_faked_address(client, alice):
    for i in range(login_limits.MAX_PER_NAME_AND_ADDRESS):
        assert sign_in(client, "alice", xff=f"10.9.8.{i}, 198.51.100.1").status_code == 401
    r = sign_in(client, " ALICE ", GOOD, xff="10.1.1.1, 198.51.100.1")
    assert r.status_code == 429 and "Too many failed sign-ins" in r.text and r.headers["retry-after"] == "900"
    # someone elsewhere is not locked out by it
    assert sign_in(client, "alice", GOOD, xff="198.51.100.2").status_code == 303


def test_limit_ends_after_the_window_and_refusals_do_not_extend_it(client, db, alice):
    for _ in range(login_limits.MAX_PER_NAME_AND_ADDRESS + 3):
        sign_in(client, "alice")
    assert db.query(LoginAttempt).count() == login_limits.MAX_PER_NAME_AND_ADDRESS
    db.query(LoginAttempt).update({"created_at": utcnow() - login_limits.WINDOW - timedelta(seconds=1)})
    db.commit()
    assert sign_in(client, "alice", GOOD).status_code == 303
    assert db.query(LoginAttempt).count() == 0


def test_success_clears_only_that_name_from_that_address(client, db, alice, bob):
    for _ in range(3):
        sign_in(client, "bob")
        sign_in(client, "alice")
    assert sign_in(client, "alice", GOOD).status_code == 303
    assert {r.name_key for r in db.query(LoginAttempt)} == {login_limits.name_key("bob")}
    assert db.query(LoginAttempt).count() == 3


def test_one_address_trying_many_names_is_stopped(client, alice):
    for i in range(login_limits.MAX_PER_ADDRESS):
        assert sign_in(client, f"nobody{i}", xff=f"2001:db8:1:2::{i + 1:x}").status_code == 401
    assert sign_in(client, "alice", GOOD, xff="2001:db8:1:2:ffff::1").status_code == 429
    assert sign_in(client, "alice", GOOD, xff="2001:db8:1:3::1").status_code == 303


def test_many_addresses_trying_one_name_are_stopped_until_a_password_reset(client, db, alice):
    for i in range(login_limits.MAX_PER_NAME):
        assert sign_in(client, "alice", xff=f"198.51.100.{i + 1}").status_code == 401
    assert sign_in(client, "alice", GOOD, xff="203.0.113.1").status_code == 429
    token = auth_service.create_password_reset(db, alice)
    db.commit()
    client.cookies.clear()
    csrf = client.get("/login").cookies.get("fb_csrf")
    r = client.post(f"/password/reset/{token}", data={"password": "a-brand-new-one", "password2": "a-brand-new-one", "csrf_token": csrf}, follow_redirects=False)
    assert r.status_code == 303
    assert sign_in(client, "alice", "a-brand-new-one", xff="203.0.113.1").status_code == 303


def test_parallel_guesses_cannot_pass_the_limit():
    def one(_):
        with SessionLocal() as s:
            return login_limits.begin(s, "alice", "198.51.100.1") is not None

    with ThreadPoolExecutor(8) as pool:
        allowed = sum(pool.map(one, range(40)))
    assert 0 < allowed <= login_limits.MAX_PER_NAME_AND_ADDRESS


def test_typed_names_are_not_stored_readably(client, db):
    sign_in(client, "my-secret-password")
    row = db.query(LoginAttempt).one()
    assert "secret" not in row.name_key and len(row.name_key) == 64


def test_a_faked_address_neither_dodges_a_block_nor_reaches_the_session(client, db, alice):
    db.add(IPBlock(cidr="203.0.113.0/24", reason="abuse"))
    db.commit()
    assert client.get("/healthz", headers={"x-forwarded-for": "8.8.8.8, 203.0.113.9"}).status_code == 403
    assert client.get("/healthz", headers={"x-forwarded-for": "203.0.113.9, 8.8.8.8"}).status_code == 200
    assert sign_in(client, "alice", GOOD, xff="8.8.8.8, 198.51.100.7").status_code == 303
    assert db.query(UserSession).one().ip_address == "198.51.100.7"


def test_support_limit_ignores_faked_addresses(client, monkeypatch):
    monkeypatch.setattr(support_service.mail_service, "send_mail", lambda *a, **k: True)
    support_service._recent.clear()
    csrf = client.get("/support").cookies.get("fb_csrf")
    data = {"email": "s@example.com", "message": "I cannot sign in at all.", "csrf_token": csrf}
    codes = [client.post("/support", data=data, headers={"cf-connecting-ip": f"9.9.9.{i}", "x-forwarded-for": f"9.9.9.{i}, 198.51.100.1"}).status_code
             for i in range(support_service.settings.FLOWBOARD_SUPPORT_MAX_PER_HOUR + 1)]
    support_service._recent.clear()
    assert codes[-1] == 400 and set(codes[:-1]) == {200}


def test_only_the_local_proxy_is_trusted_by_default(monkeypatch):
    monkeypatch.delenv("FLOWBOARD_TRUSTED_PROXIES")
    assert Settings().trusted_proxies == ["127.0.0.1"]
