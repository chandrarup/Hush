"""The desktop dashboard shows the account's cloud history through the local server."""

import asyncio
import time

import httpx
import pytest
import requests

from voiceflow.core import desktop_account
from voiceflow.core.desktop_account import DesktopAccount, DesktopAccountError
from voiceflow.web import api_server

TOKEN = "t" * 43
ENTRY = {"id": 7, "ts": "2026-12-04T10:00:00", "raw": "schedule a meeting", "clean": "Schedule a meeting.",
         "level": "light", "app": "Notes", "client_id": "mac", "status": "inserted", "words": 3}
STATS = {"total_words": 3, "avg_wpm": 36, "active_days": 1}


class FakeCloud:
    """Stands in for DesktopAccount: records calls, never touches the network."""

    def __init__(self, replies=None, error=None):
        self.calls = []
        self.replies = replies or {}
        self.error = error

    def status(self):
        return {"connected": True, "connecting": False, "expires_at": 0, "message": ""}

    def cloud_api(self, method, path, params=None):
        self.calls.append((method, path, params))
        if self.error:
            raise self.error
        return self.replies.get((method, path), (404, {"error": "Not found."}))


def _desktop(monkeypatch, client):
    monkeypatch.delenv("HUSH_CLOUD_MODE", raising=False)
    monkeypatch.delenv("HUSH_ACCOUNT_MODE", raising=False)
    monkeypatch.delenv("HUSH_TEAM_TOKEN", raising=False)
    monkeypatch.setattr(api_server, "_history_enabled", False)
    monkeypatch.setattr(api_server, "_desktop_account_client", client)


def _request(method, path):
    async def exercise():
        transport = httpx.ASGITransport(app=api_server.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1", headers={"Origin": "http://127.0.0.1"},
        ) as client:
            return await client.request(method, path)

    return asyncio.run(exercise())


def test_history_and_stats_come_from_the_cloud_account(monkeypatch):
    cloud = FakeCloud({("GET", "/history"): (200, [ENTRY]), ("GET", "/stats"): (200, STATS)})
    _desktop(monkeypatch, cloud)

    history = _request("GET", "/history?limit=50")
    stats = _request("GET", "/stats")

    assert history.json() == [ENTRY]
    assert history.headers["X-Hush-History-Source"] == "cloud"
    assert stats.json() == STATS
    assert ("GET", "/history", {"limit": 50, "offset": 0}) in cloud.calls
    assert TOKEN not in history.text


@pytest.mark.parametrize("client", [
    None,
    FakeCloud(error=DesktopAccountError("Sign in.")),
    FakeCloud({("GET", "/history"): (401, {"error": "Sign in to Hush."}), ("GET", "/stats"): (401, None)}),
    FakeCloud({("GET", "/history"): (503, None), ("GET", "/stats"): (503, None)}),
    FakeCloud({("GET", "/history"): (200, {"unexpected": True}), ("GET", "/stats"): (200, [])}),
])
def test_unavailable_history_is_empty_and_never_a_sign_in_error(monkeypatch, client):
    _desktop(monkeypatch, client)

    history = _request("GET", "/history")
    stats = _request("GET", "/stats")

    assert history.status_code == 200 and history.json() == []
    assert history.headers["X-Hush-History-Source"] == ("unavailable" if client else "signed-out")
    assert stats.status_code == 200
    assert stats.json() == {"total_words": 0, "avg_wpm": 0, "active_days": 0}


def test_delete_one_and_clear_all_are_sent_to_the_cloud(monkeypatch):
    cloud = FakeCloud({("DELETE", "/history/7"): (200, {"ok": True}), ("DELETE", "/history"): (200, {"ok": True})})
    _desktop(monkeypatch, cloud)

    assert _request("DELETE", "/history/7").json() == {"ok": True}
    assert _request("DELETE", "/history").json() == {"ok": True}
    assert cloud.calls == [("DELETE", "/history/7", None), ("DELETE", "/history", None)]


def test_failed_changes_report_an_error_without_a_sign_in_status(monkeypatch):
    cloud = FakeCloud({("DELETE", "/history/9"): (404, {"error": "Transcript not found."})})
    _desktop(monkeypatch, cloud)

    missing = _request("DELETE", "/history/9")
    assert missing.status_code == 404
    assert missing.json() == {"error": "Transcript not found."}

    _desktop(monkeypatch, FakeCloud(error=DesktopAccountError("offline")))
    offline = _request("DELETE", "/history")
    assert offline.status_code == 409
    assert "cloud dashboard" in offline.json()["error"]


def test_a_server_with_its_own_history_never_asks_the_cloud(monkeypatch):
    cloud = FakeCloud({("GET", "/history"): (200, [ENTRY])})
    _desktop(monkeypatch, cloud)
    monkeypatch.setattr(api_server, "_history_enabled", True)
    monkeypatch.setattr(api_server._history, "get_entries", lambda limit=200, offset=0: [])

    response = _request("GET", "/history")

    assert response.json() == []
    assert "X-Hush-History-Source" not in response.headers
    assert cloud.calls == []


class _Keychain:
    def __init__(self, value=""):
        self.value = value

    def read(self):
        return self.value


class _Reply:
    status_code = 200

    def json(self):
        return [ENTRY]


def test_cloud_api_sends_the_session_and_a_same_host_origin(monkeypatch):
    seen = {}

    def fake_request(method, url, **kwargs):
        seen.update(method=method, url=url, **kwargs)
        return _Reply()

    monkeypatch.setattr(desktop_account.requests, "request", fake_request)
    account = DesktopAccount("https://hush.example", _Keychain(f"{TOKEN}.{int(time.time()) + 3600}"))

    assert account.cloud_api("DELETE", "/history/7") == (200, [ENTRY])
    assert seen["url"] == "https://hush.example/history/7"
    assert seen["headers"] == {"Authorization": f"Bearer {TOKEN}", "Origin": "https://hush.example"}
    assert seen["allow_redirects"] is False


def test_cloud_api_refuses_without_a_live_session_and_hides_network_errors(monkeypatch):
    def unreachable(*_args, **_kwargs):
        raise requests.ConnectionError(f"failed with {TOKEN}")

    monkeypatch.setattr(desktop_account.requests, "request", unreachable)

    with pytest.raises(DesktopAccountError):
        DesktopAccount("https://hush.example", _Keychain()).cloud_api("GET", "/history")
    with pytest.raises(DesktopAccountError):
        DesktopAccount("https://hush.example", _Keychain(f"{TOKEN}.{int(time.time()) - 5}")).cloud_api("GET", "/history")
    with pytest.raises(DesktopAccountError) as raised:
        DesktopAccount("https://hush.example", _Keychain(f"{TOKEN}.{int(time.time()) + 3600}")).cloud_api("GET", "/history")
    assert TOKEN not in str(raised.value)
