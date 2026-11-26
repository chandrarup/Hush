"""Setup progress, permission refresh, and fail-closed completion behavior."""

import asyncio
import threading
from types import SimpleNamespace

import httpx
import pytest

from voiceflow.platform.backends.common import permissions as common
from voiceflow.platform.backends.macos import permissions as macos
from voiceflow.web import api_server


@pytest.fixture
def setup_permissions(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "is_packaged_macos_app", lambda: False)
    monkeypatch.setattr(common, "DATA_DIR", tmp_path)
    monkeypatch.setattr(common, "ONBOARDED_PATH", tmp_path / ".onboarded")
    return common.DesktopPermissions()


def test_progress_survives_app_restart_and_clears_after_completion(setup_permissions):
    first = setup_permissions
    first.save_onboarding_step(4)
    reopened = common.DesktopPermissions()
    assert reopened.onboarding_step() == 4
    assert reopened.is_onboarding_in_progress()
    reopened.mark_onboarded()
    assert common.DesktopPermissions().onboarding_step() == 1
    assert not common.DesktopPermissions().is_onboarding_in_progress()


@pytest.mark.parametrize("invalid", [True, None, "2", 0, 6, -1])
def test_bad_step_cannot_replace_saved_progress(setup_permissions, invalid):
    setup_permissions.save_onboarding_step(3)
    with pytest.raises(ValueError):
        setup_permissions.save_onboarding_step(invalid)
    assert setup_permissions.onboarding_step() == 3


def test_running_permission_request_does_not_block_live_checks(monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def request(_kind):
        started.set()
        release.wait(1)
        return False

    permissions = SimpleNamespace(
        request_permission=request,
        get_all_permissions=lambda: {"microphone": True, "input_monitoring": False, "accessibility": False},
    )
    monkeypatch.setattr(api_server, "get_platform_services", lambda: SimpleNamespace(permissions=permissions))

    async def scenario():
        transport = httpx.ASGITransport(app=api_server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            slow = asyncio.create_task(client.post("/permissions/request/input_monitoring", headers={"Origin": "http://localhost"}))
            try:
                await asyncio.to_thread(started.wait, 1)
                response = await asyncio.wait_for(client.get("/permissions"), .5)
                assert response.status_code == 200
                assert response.json()["input_monitoring"] is False
                assert not slow.done(), "Permission prompt blocked the web server"
            finally:
                release.set()
                await slow

    asyncio.run(scenario())


def test_api_restores_step_and_rechecks_access_before_finishing(monkeypatch, setup_permissions):
    snapshot = {"microphone": True, "input_monitoring": False, "accessibility": False}
    monkeypatch.setattr(setup_permissions, "get_all_permissions", lambda: dict(snapshot))
    monkeypatch.setattr(api_server, "get_platform_services", lambda: SimpleNamespace(permissions=setup_permissions))

    async def scenario():
        transport = httpx.ASGITransport(app=api_server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            headers = {"Origin": "http://localhost"}
            saved = await client.post("/onboarding/state", json={"step": 2}, headers=headers)
            assert saved.status_code == 200
            assert (await client.get("/onboarding/state")).json() == {"step": 2}
            assert (await client.post("/onboarding/complete", headers=headers)).status_code == 409
            assert not setup_permissions._onboarded_flag.exists()
            snapshot.update(input_monitoring=True, accessibility=True)
            assert (await client.get("/permissions")).json() == snapshot
            assert (await client.post("/onboarding/complete", headers=headers)).status_code == 200
            assert not setup_permissions.is_onboarding_in_progress()

    asyncio.run(scenario())


def test_fresh_probe_cannot_mark_untrusted_running_app_as_ready(monkeypatch):
    monkeypatch.setattr(macos, "is_packaged_macos_app", lambda: True)
    monkeypatch.setattr(macos, "is_microphone_authorized", lambda: True)
    monkeypatch.setattr(macos, "is_input_monitoring_trusted", lambda: False)
    permissions = macos.MacOSPermissions()
    monkeypatch.setattr(permissions, "check_accessibility_permission", lambda: False)
    monkeypatch.setattr(permissions, "_fresh_permission_snapshot", lambda: {
        "microphone": True, "input_monitoring": True, "accessibility": True,
    })
    snapshot = permissions.get_all_permissions()
    assert snapshot["restart_required"] is True
    assert snapshot["input_monitoring"] is False
    assert snapshot["accessibility"] is False
