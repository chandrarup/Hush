from unittest.mock import Mock

import pytest
import requests

from voiceflow.cloud.password_identity import (
    PasswordIdentity,
    PasswordSignInRejected,
    PasswordSignInUnavailable,
)


@pytest.fixture
def identity_provider(monkeypatch):
    post = Mock()
    monkeypatch.setattr(requests, "post", post)
    return post


def test_sign_in_returns_only_the_invited_provider_id(identity_provider):
    response = identity_provider.return_value
    response.status_code = 200
    response.json.return_value = {
        "localId": "invited-id",
        "idToken": "provider-token",
        "refreshToken": "provider-refresh-token",
    }
    auth = PasswordIdentity("test-api-key")

    assert auth.authenticate(
        " invited@example.test ", " exact password ", invited_user_ids={"invited-id"}
    ) == "invited-id"
    identity_provider.assert_called_once_with(
        "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword",
        params={"key": "test-api-key"},
        json={
            "email": "invited@example.test",
            "password": " exact password ",
            "returnSecureToken": True,
        },
        timeout=(3, 5),
        allow_redirects=False,
    )


def test_correct_password_for_uninvited_account_is_rejected(identity_provider):
    response = identity_provider.return_value
    response.status_code = 200
    response.json.return_value = {"localId": "uninvited-id"}

    with pytest.raises(PasswordSignInRejected, match="^Sign-in was rejected[.]$"):
        PasswordIdentity("test-api-key").authenticate(
            "uninvited@example.test", "correct password", invited_user_ids={"invited-id"}
        )


def test_invite_configuration_requires_a_set_of_ids(identity_provider):
    with pytest.raises(TypeError, match="Invited user IDs must be a set"):
        PasswordIdentity("test-api-key").authenticate(
            "invited@example.test", "correct password", invited_user_ids="invited-id"
        )
    identity_provider.assert_not_called()


@pytest.mark.parametrize("code", [
    "EMAIL_NOT_FOUND",
    "INVALID_EMAIL",
    "INVALID_LOGIN_CREDENTIALS",
    "INVALID_PASSWORD : provider diagnostic",
    "USER_DISABLED",
])
def test_credential_failures_use_the_same_message(identity_provider, code):
    response = identity_provider.return_value
    response.status_code = 400
    response.json.return_value = {"error": {"message": code}}

    with pytest.raises(PasswordSignInRejected, match="^Sign-in was rejected[.]$"):
        PasswordIdentity("test-api-key").authenticate(
            "invited@example.test", "wrong password", invited_user_ids={"invited-id"}
        )


@pytest.mark.parametrize(("status", "body"), [
    (200, {}),
    (200, {"localId": []}),
    (200, []),
    (302, {"localId": "invited-id"}),
    (400, {"error": {"message": "API_KEY_INVALID"}}),
    (429, {"error": {"message": "TOO_MANY_ATTEMPTS_TRY_LATER"}}),
    (503, {"error": {"message": "internal provider detail"}}),
])
def test_unexpected_provider_responses_fail_closed(identity_provider, status, body):
    response = identity_provider.return_value
    response.status_code = status
    response.json.return_value = body

    with pytest.raises(PasswordSignInUnavailable, match="^Sign-in is temporarily unavailable[.]$"):
        PasswordIdentity("test-api-key").authenticate(
            "invited@example.test", "correct password", invited_user_ids={"invited-id"}
        )


@pytest.mark.parametrize("provider_error", [
    requests.Timeout("provider diagnostics with sensitive request data"),
    requests.ConnectionError("provider diagnostics with sensitive request data"),
    ValueError("invalid provider JSON"),
])
def test_transport_and_decode_errors_are_sanitized(identity_provider, provider_error):
    if isinstance(provider_error, requests.RequestException):
        identity_provider.side_effect = provider_error
    else:
        identity_provider.return_value.json.side_effect = provider_error

    with pytest.raises(PasswordSignInUnavailable, match="^Sign-in is temporarily unavailable[.]$"):
        PasswordIdentity("test-api-key").authenticate(
            "invited@example.test", "correct password", invited_user_ids={"invited-id"}
        )


@pytest.mark.parametrize(("email", "password"), [
    (" ", "valid"),
    ("invited@example.test", ""),
    ("x" * 255, "valid"),
    ("invited@example.test", "x" * 4097),
])
def test_invalid_input_is_rejected_before_calling_provider(identity_provider, email, password):
    with pytest.raises(PasswordSignInRejected):
        PasswordIdentity("test-api-key").authenticate(
            email, password, invited_user_ids={"invited-id"}
        )
    identity_provider.assert_not_called()
