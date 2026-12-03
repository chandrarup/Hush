"""Verify invited users' email and password with Google Cloud Identity Platform."""

from collections.abc import Set

import requests


_SIGN_IN_URL = "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword"
_REJECTED_CREDENTIALS = {
    "EMAIL_NOT_FOUND",
    "INVALID_EMAIL",
    "INVALID_LOGIN_CREDENTIALS",
    "INVALID_PASSWORD",
    "USER_DISABLED",
}


class PasswordSignInRejected(Exception):
    """The credentials or invitation did not grant access."""


class PasswordSignInUnavailable(Exception):
    """The provider could not safely complete sign-in."""


class PasswordIdentity:
    """Return a stable account ID after verifying credentials and invitation."""

    def __init__(self, api_key: str):
        self._api_key = api_key.strip()
        if not self._api_key:
            raise ValueError("An Identity Platform API key is required.")

    def authenticate(
        self, email: str, password: str, *, invited_user_ids: Set[str]
    ) -> str:
        if not isinstance(invited_user_ids, Set):
            raise TypeError("Invited user IDs must be a set.")
        email = email.strip()
        if not email or len(email) > 254 or not password or len(password) > 4096:
            raise PasswordSignInRejected("Sign-in was rejected.")

        try:
            response = requests.post(
                _SIGN_IN_URL,
                params={"key": self._api_key},
                json={"email": email, "password": password, "returnSecureToken": True},
                timeout=(3, 5),
                allow_redirects=False,
            )
            result = response.json()
        except (requests.RequestException, ValueError):
            raise PasswordSignInUnavailable("Sign-in is temporarily unavailable.") from None

        if not isinstance(result, dict):
            raise PasswordSignInUnavailable("Sign-in is temporarily unavailable.")
        if response.status_code == 200:
            user_id = result.get("localId")
            if not isinstance(user_id, str) or not user_id:
                raise PasswordSignInUnavailable("Sign-in is temporarily unavailable.")
            if user_id not in invited_user_ids:
                raise PasswordSignInRejected("Sign-in was rejected.")
            return user_id

        if response.status_code == 400:
            error = result.get("error")
            code = error.get("message") if isinstance(error, dict) else None
            if isinstance(code, str) and code.split(" : ", 1)[0] in _REJECTED_CREDENTIALS:
                raise PasswordSignInRejected("Sign-in was rejected.")

        raise PasswordSignInUnavailable("Sign-in is temporarily unavailable.")
