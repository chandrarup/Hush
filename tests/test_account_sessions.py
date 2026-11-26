import asyncio
from pathlib import Path
import secrets
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text

from voiceflow.cloud import account_sessions
from voiceflow.cloud.managed_state import account_owner
from voiceflow.cloud.password_identity import PasswordSignInRejected
from voiceflow.web import api_server


@pytest.fixture
def database(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'accounts.db'}")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    with engine.begin() as connection:
        for name in ("002_account_sessions.sql", "004_desktop_codes.sql"):
            for statement in Path("migrations", name).read_text().split(";"):
                if statement.strip():
                    connection.exec_driver_sql(statement)
        connection.execute(text("INSERT INTO hush_account_invites VALUES ('invited-id')"))
    yield engine
    engine.dispose()


@pytest.fixture
def sessions(database):
    return account_sessions.AccountSessions(database)


def test_sessions_expire_revoke_and_store_only_digests(database, sessions, monkeypatch):
    monkeypatch.setattr(account_sessions.time, "time", lambda: 1_000_000)
    first = sessions.issue("invited-id")
    second = sessions.issue("invited-id")
    assert first != second
    assert sessions.issue("unknown-id") is None
    with database.connect() as connection:
        stored = set(connection.execute(text("SELECT token_digest FROM hush_account_sessions")).scalars())
    assert stored == {account_sessions.token_digest(first), account_sessions.token_digest(second)}
    assert sessions.resolve(first) == "invited-id"
    sessions.revoke(first)
    assert sessions.resolve(first) is None
    assert sessions.resolve(second) == "invited-id"
    monkeypatch.setattr(account_sessions.time, "time", lambda: 1_086_400)
    assert sessions.resolve(second) is None


def test_invite_removal_revokes_all_sessions_and_reinvite_does_not_restore_them(database, sessions):
    token = sessions.issue("invited-id")
    with database.begin() as connection:
        connection.execute(text("DELETE FROM hush_account_invites WHERE user_id = 'invited-id'"))
        connection.execute(text("INSERT INTO hush_account_invites VALUES ('invited-id')"))
    assert sessions.resolve(token) is None


def test_signing_in_again_replaces_the_existing_session(sessions):
    current = sessions.issue("invited-id")
    assert sessions.issue("unknown-id", replace_token=current) is None
    assert sessions.resolve(current) == "invited-id"
    replacement = sessions.issue("invited-id", replace_token=current)
    assert sessions.resolve(current) is None
    assert sessions.resolve(replacement) == "invited-id"


def test_desktop_code_is_bound_to_verifier_expires_and_can_only_be_used_once(sessions, monkeypatch):
    monkeypatch.setattr(account_sessions.time, "time", lambda: 1_000_000)
    browser = sessions.issue("invited-id")
    verifier = secrets.token_urlsafe(32)
    challenge = account_sessions.desktop_challenge(verifier)
    code = sessions.authorize_desktop(browser, challenge)
    assert sessions.exchange_desktop(code, secrets.token_urlsafe(32)) is None
    token, expires = sessions.exchange_desktop(code, verifier)
    assert sessions.resolve(token) is None
    assert sessions.resolve_with_expiry(token, kind="desktop") == ("invited-id", expires)
    assert sessions.authorize_desktop(token, challenge) is None
    assert sessions.exchange_desktop(code, verifier) is None

    second = sessions.authorize_desktop(browser, challenge)
    monkeypatch.setattr(account_sessions.time, "time", lambda: 1_000_120)
    assert sessions.exchange_desktop(second, verifier) is None
    third = sessions.authorize_desktop(browser, challenge)
    sessions.revoke(browser)
    assert sessions.exchange_desktop(third, verifier) is None
    assert sessions.resolve_with_expiry(token, kind="desktop") == ("invited-id", expires)
    sessions.revoke(token, kind="desktop")
    assert sessions.resolve_with_expiry(token, kind="desktop") is None


def test_login_limits_are_shared_case_insensitive_and_expire(database, sessions, monkeypatch):
    other_replica = account_sessions.AccountSessions(database)
    monkeypatch.setattr(account_sessions.time, "time", lambda: 1_000_200)
    for _ in range(8):
        assert sessions.allow_login_attempt(" tester@example.test")
    assert not other_replica.allow_login_attempt("Tester@example.test")
    for number in range(111):
        assert other_replica.allow_login_attempt(f"other{number}@example.test")
    assert not sessions.allow_login_attempt("another@example.test")
    monkeypatch.setattr(account_sessions.time, "time", lambda: 1_000_500)
    assert other_replica.allow_login_attempt("tester@example.test")


def test_browser_account_preview_requires_https_origin_and_cannot_reach_history(sessions, monkeypatch):
    monkeypatch.setenv("HUSH_SERVER_MODE", "cloud")
    monkeypatch.setenv("HUSH_TEAM_TOKEN", "existing-team-token")
    monkeypatch.setenv("HUSH_ACCOUNT_PREVIEW", "1")
    monkeypatch.setenv("HUSH_IDENTITY_API_KEY", "scratch-key")
    monkeypatch.setenv("HUSH_ALLOWED_HOSTS", "test")
    monkeypatch.setattr(api_server, "_history_enabled", False)
    monkeypatch.setattr(api_server, "managed_state_enabled", lambda: True)
    monkeypatch.setattr(api_server, "_team_token", lambda: "existing-team-token")
    managed = SimpleNamespace(account_sessions=lambda: sessions, get_settings=dict, close=lambda: None)
    monkeypatch.setattr(api_server, "get_managed_state", lambda: managed)
    monkeypatch.setattr(api_server, "initialize_managed_state", lambda: managed)

    def authenticate(_identity, email, password, *, invited_user_ids):
        if (email, password) == ("tester@example.test", "correct") and "invited-id" in invited_user_ids:
            return "invited-id"
        raise PasswordSignInRejected

    monkeypatch.setattr(api_server.PasswordIdentity, "authenticate", authenticate)
    origin = {"Origin": "https://test"}
    credentials = {"email": "tester@example.test", "password": "correct"}
    endpoint = "/account/session"
    with TestClient(api_server.app, base_url="https://test") as browser:
        assert browser.get("/account").status_code == 200
        assert browser.get(endpoint).json() == {"connected": False}
        assert browser.post(endpoint, json=credentials, headers={"Origin": "https://elsewhere.test"}).status_code == 403
        assert browser.post(endpoint, json=credentials, headers={"Origin": "http://test"}).status_code == 403
        assert browser.post(endpoint, json={**credentials, "password": "wrong"}, headers=origin).status_code == 401
        login = browser.post(endpoint, json=credentials, headers=origin)
        assert login.status_code == 200
        cookie = login.headers["set-cookie"]
        for attribute in ("__Host-hush-account=", "HttpOnly", "Secure", "SameSite=strict", "Max-Age=86400"):
            assert attribute in cookie
        assert login.headers["cache-control"] == "no-store"
        assert browser.get(endpoint).json() == {"connected": True}
        assert browser.get("/history").status_code == 401
        assert browser.get("/events").status_code == 401
        assert browser.get("/history", headers={"Authorization": "Bearer existing-team-token"}).status_code == 200
        assert browser.delete(endpoint, headers={"Origin": "https://elsewhere.test"}).status_code == 403
        copied_cookie = browser.cookies.get("__Host-hush-account")
        assert browser.delete(endpoint, headers=origin).status_code == 200
        assert browser.get(endpoint, headers={"Cookie": f"__Host-hush-account={copied_cookie}"}).json() == {
            "connected": False
        }


def test_account_preview_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("HUSH_ACCOUNT_PREVIEW", raising=False)
    monkeypatch.delenv("HUSH_SERVER_MODE", raising=False)
    monkeypatch.setattr(api_server, "_history_enabled", False)
    with TestClient(api_server.app, base_url="https://localhost") as browser:
        assert browser.get("/account").status_code == 404
        assert browser.get("/account/session").status_code == 404


def test_account_events_are_sent_only_to_the_matching_account(monkeypatch):
    legacy, first, second = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
    monkeypatch.setattr(api_server, "_subscribers", [("", legacy), ("first", first), ("second", second)])
    monkeypatch.setattr(api_server, "_event_loop", SimpleNamespace(
        is_closed=lambda: False, call_soon_threadsafe=lambda callback: callback(),
    ))
    event = {"type": "final_transcript", "text": "First account"}
    owner_scope = account_owner.set("first")
    try:
        api_server.push_event(event)
    finally:
        account_owner.reset(owner_scope)

    assert first.get_nowait() == event
    assert legacy.empty() and second.empty()
