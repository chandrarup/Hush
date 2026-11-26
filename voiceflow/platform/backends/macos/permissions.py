"""macOS privacy permission adapter."""

from __future__ import annotations

import subprocess
import json
from pathlib import Path
import sys
import threading
import time

from voiceflow.runtime import is_packaged_macos_app

from ..common.permissions import DesktopPermissions
from .text_injection import check_accessibility_permission
from .tcc import (
    is_input_monitoring_trusted,
    is_microphone_authorized,
    microphone_authorization_status,
    request_accessibility,
    request_input_monitoring,
    request_microphone,
)


class MacOSPermissions(DesktopPermissions):
    def __init__(self) -> None:
        super().__init__(
            """
macOS permissions:
  Hush requests permissions during onboarding.
  Input Monitoring: System Settings -> Privacy & Security -> Input Monitoring
  Accessibility: System Settings -> Privacy & Security -> Accessibility
            """.strip()
        )
        self._last_permission_request_opened_settings = False
        self._probe_lock = threading.Lock()
        self._probe_checked_at = 0.0
        self._probe_snapshot = {}

    @property
    def last_permission_request_opened_settings(self) -> bool:
        """Whether the last user action sent them to macOS Settings for recovery."""
        return self._last_permission_request_opened_settings

    def check_accessibility_permission(self) -> bool:
        return check_accessibility_permission()

    def get_all_permissions(self) -> dict:
        snapshot = {
            "microphone": is_microphone_authorized(),
            "input_monitoring": is_input_monitoring_trusted(),
            "accessibility": self.check_accessibility_permission(),
        }
        if not all(snapshot.values()) and is_packaged_macos_app():
            fresh = self._fresh_permission_snapshot()
            if fresh and all(fresh.values()):
                snapshot["restart_required"] = True
        return snapshot

    def _fresh_permission_snapshot(self) -> dict:
        """Detect stale process authorization without granting access or starting UI."""
        with self._probe_lock:
            if time.monotonic() - self._probe_checked_at < 5:
                return self._probe_snapshot
            executable = Path(sys.executable).resolve()
            bundle = next((p for p in executable.parents if p.suffix == ".app"), None)
            if bundle is None:
                return {}
            try:
                result = subprocess.run(
                    [str(bundle / "Contents/MacOS/Hush"), "--permission-probe"],
                    capture_output=True, text=True, timeout=4,
                )
                snapshot = json.loads(result.stdout.strip().splitlines()[-1])
                keys = ("microphone", "input_monitoring", "accessibility")
                if result.returncode or not isinstance(snapshot, dict) or not all(type(snapshot.get(k)) is bool for k in keys):
                    snapshot = {}
                self._probe_snapshot = {k: snapshot[k] for k in keys} if snapshot else {}
            except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
                self._probe_snapshot = {}
            self._probe_checked_at = time.monotonic()
            return self._probe_snapshot

    def request_permission(self, permission_type: str) -> bool:
        self._last_permission_request_opened_settings = False
        if permission_type == "microphone":
            if microphone_authorization_status() in {"denied", "restricted"}:
                self._last_permission_request_opened_settings = self.open_system_settings("microphone")
                return False
            return request_microphone()
        if permission_type == "accessibility":
            return request_accessibility()
        if permission_type == "input_monitoring":
            if is_input_monitoring_trusted():
                return True
            if request_input_monitoring():
                return True
            self._last_permission_request_opened_settings = self.open_system_settings(
                "input_monitoring"
            )
            return False
        return False

    def open_system_settings(self, permission_type: str) -> bool:
        urls = {
            "microphone": "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone",
            "input_monitoring": "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent",
            "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
        }
        url = urls.get(permission_type)
        if not url:
            return False
        try:
            subprocess.run(["open", url], check=True)
            return True
        except Exception as exc:
            print(f"[permission] Could not open System Settings: {exc}")
            return False
