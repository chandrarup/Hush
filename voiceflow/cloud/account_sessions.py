"""Account invitations, login limits, and revocable Hush sessions."""

import hashlib
import base64
import secrets
import time

from sqlalchemy import text
from sqlalchemy.engine import Engine


SESSION_SECONDS = 24 * 60 * 60
_LOGIN_WINDOW = 300
DESKTOP_CODE_SECONDS = 120


def token_digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def desktop_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


class AccountSessions:
    def __init__(self, engine: Engine):
        self._engine = engine

    def invited_ids(self) -> set[str]:
        with self._engine.connect() as connection:
            return set(connection.execute(text("SELECT user_id FROM hush_account_invites")).scalars())

    def allow_login_attempt(self, email: str) -> bool:
        now = int(time.time())
        minute = now - now % 60
        window = now - now % _LOGIN_WINDOW
        email_scope = "email:" + token_digest(email.strip().casefold())
        reserve = text("""
            INSERT INTO hush_login_attempts (scope, window_start, attempts)
            VALUES (:scope, :window, 1)
            ON CONFLICT (scope) DO UPDATE SET
                attempts = CASE WHEN hush_login_attempts.window_start < :window
                                THEN 1 ELSE hush_login_attempts.attempts + 1 END,
                window_start = :window
            WHERE hush_login_attempts.window_start < :window OR
                  (hush_login_attempts.window_start = :window AND hush_login_attempts.attempts < :limit)
            RETURNING attempts
        """)
        with self._engine.begin() as connection:
            global_attempt = connection.execute(
                reserve, {"scope": "global", "window": minute, "limit": 120}
            ).scalar_one_or_none()
            if global_attempt is None:
                return False
            if global_attempt == 1:
                connection.execute(text(
                    "DELETE FROM hush_login_attempts WHERE window_start < :cutoff"
                ), {"cutoff": window - _LOGIN_WINDOW})
            return connection.execute(
                reserve, {"scope": email_scope, "window": window, "limit": 8}
            ).scalar_one_or_none() is not None

    def issue(self, user_id: str, *, replace_token: str = "") -> str | None:
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        with self._engine.begin() as connection:
            connection.execute(text(
                "DELETE FROM hush_account_sessions WHERE expires_at <= :now"
            ), {"now": now})
            created = connection.execute(text("""
                INSERT INTO hush_account_sessions (token_digest, user_id, expires_at)
                SELECT :digest, user_id, :expires FROM hush_account_invites WHERE user_id = :user_id
                RETURNING user_id
            """), {"digest": token_digest(token), "user_id": user_id, "expires": now + SESSION_SECONDS})
            if created.scalar_one_or_none() is None:
                return None
            if _valid_token_format(replace_token):
                connection.execute(text(
                    "DELETE FROM hush_account_sessions WHERE token_digest = :digest AND kind = 'browser'"
                ), {"digest": token_digest(replace_token)})
            return token

    def resolve(self, token: str) -> str | None:
        session = self.resolve_with_expiry(token)
        return session[0] if session else None

    def resolve_with_expiry(self, token: str, *, kind: str = "browser") -> tuple[str, int] | None:
        if not _valid_token_format(token):
            return None
        with self._engine.connect() as connection:
            row = connection.execute(text("""
                SELECT sessions.user_id, sessions.expires_at
                FROM hush_account_sessions AS sessions
                JOIN hush_account_invites AS invites ON invites.user_id = sessions.user_id
                WHERE sessions.token_digest = :digest AND sessions.expires_at > :now AND sessions.kind = :kind
            """), {"digest": token_digest(token), "now": int(time.time()), "kind": kind}).one_or_none()
            return (row.user_id, row.expires_at) if row else None

    def authorize_desktop(self, browser_token: str, challenge: str) -> str | None:
        if not _valid_token_format(browser_token) or not _valid_token_format(challenge):
            return None
        code = secrets.token_urlsafe(32)
        now = int(time.time())
        with self._engine.begin() as connection:
            connection.execute(text(
                "DELETE FROM hush_desktop_codes WHERE expires_at <= :now"
            ), {"now": now})
            created = connection.execute(text("""
                INSERT INTO hush_desktop_codes (code_digest, session_digest, challenge, expires_at)
                SELECT :code, token_digest, :challenge, :expires
                FROM hush_account_sessions WHERE token_digest = :session AND expires_at > :now AND kind = 'browser'
                RETURNING code_digest
            """), {"code": token_digest(code), "session": token_digest(browser_token), "challenge": challenge,
                   "expires": now + DESKTOP_CODE_SECONDS, "now": now}).scalar_one_or_none()
        return code if created else None

    def exchange_desktop(self, code: str, verifier: str) -> tuple[str, int] | None:
        if not _valid_token_format(code) or not _valid_token_format(verifier):
            return None
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        expiry = now + SESSION_SECONDS
        with self._engine.begin() as connection:
            parent = connection.execute(text("""
                DELETE FROM hush_desktop_codes
                WHERE code_digest = :code AND challenge = :challenge AND expires_at > :now
                RETURNING session_digest
            """), {"code": token_digest(code), "challenge": desktop_challenge(verifier),
                   "now": now}).scalar_one_or_none()
            if parent is None:
                return None
            issued = connection.execute(text("""
                INSERT INTO hush_account_sessions (token_digest, user_id, expires_at, kind)
                SELECT :digest, user_id, :expiry, 'desktop' FROM hush_account_sessions
                WHERE token_digest = :parent AND expires_at > :now
                RETURNING expires_at
            """), {"digest": token_digest(token), "expiry": expiry, "parent": parent,
                   "now": now}).scalar_one_or_none()
        return (token, issued) if issued else None

    def revoke(self, token: str, *, kind: str = "browser") -> None:
        if not _valid_token_format(token):
            return
        with self._engine.begin() as connection:
            connection.execute(text(
                "DELETE FROM hush_account_sessions WHERE token_digest = :digest AND kind = :kind"
            ), {"digest": token_digest(token), "kind": kind})


def _valid_token_format(token: str) -> bool:
    return len(token) == 43 and token.isascii() and all(
        c.isalnum() or c in "-_" for c in token
    )
