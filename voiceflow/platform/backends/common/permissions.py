"""Portable permission implementation and shared onboarding state."""

from __future__ import annotations

from pathlib import Path
import json
import sys

from ....config.paths import DATA_DIR, ONBOARDED_PATH
from voiceflow.runtime import is_packaged_macos_app, user_data_dir


def _packaged_app_install_marker() -> str | None:
    """Identify a copied Hush.app bundle without treating source runs as installs."""
    if not is_packaged_macos_app():
        return None

    executable = Path(sys.executable).resolve()
    app_bundle = next((path for path in (executable, *executable.parents) if path.suffix == ".app"), None)
    if app_bundle is None:
        return None

    try:
        stat = app_bundle.stat()
    except OSError:
        return None

    # Finder gives a copied application bundle a new creation timestamp. Use
    # mtime as a fallback for filesystems that do not expose birth time.
    created_at = getattr(stat, "st_birthtime", stat.st_mtime)
    return f"{app_bundle}:{created_at}"


class DesktopPermissions:
    """Best-effort permission checks for platforms without special privacy APIs."""

    def __init__(self, permission_guide: str = "") -> None:
        self._data_dir = user_data_dir() if is_packaged_macos_app() else DATA_DIR
        self._onboarded_flag = (
            self._data_dir / ".onboarded" if is_packaged_macos_app() else ONBOARDED_PATH
        )
        self._onboarding_in_progress_flag = self._data_dir / ".onboarding_in_progress"
        self._install_marker_flag = self._data_dir / ".installed_bundle"
        self._onboarding_step_path = self._data_dir / ".onboarding_step"
        self._permission_guide = permission_guide

    def is_first_launch(self) -> bool:
        if not self._onboarded_flag.exists():
            return True

        install_marker = _packaged_app_install_marker()
        if install_marker is None:
            return False

        try:
            return self._install_marker_flag.read_text(encoding="utf-8") != install_marker
        except OSError:
            return True

    def mark_onboarded(self) -> None:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._onboarded_flag.touch()
        self._onboarding_in_progress_flag.unlink(missing_ok=True)
        self._onboarding_step_path.unlink(missing_ok=True)
        install_marker = _packaged_app_install_marker()
        if install_marker is not None:
            self._install_marker_flag.write_text(install_marker, encoding="utf-8")

    def begin_onboarding(self) -> None:
        """Remember an unfinished setup so a TCC-requested restart resumes it."""
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._onboarding_in_progress_flag.touch()

    def is_onboarding_in_progress(self) -> bool:
        return self._onboarding_in_progress_flag.exists()

    def onboarding_step(self) -> int:
        try:
            step = json.loads(self._onboarding_step_path.read_text())
            if type(step) is int and 1 <= step <= 5:
                return step
        except (OSError, ValueError):
            pass
        return 2 if self.is_onboarding_in_progress() else 1

    def save_onboarding_step(self, step: int) -> None:
        if type(step) is not int or not 1 <= step <= 5:
            raise ValueError("Choose a setup step from 1 to 5.")
        self.begin_onboarding()
        temporary = self._onboarding_step_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(step), encoding="utf-8")
        temporary.replace(self._onboarding_step_path)

    def check_accessibility_permission(self) -> bool:
        return True

    def get_all_permissions(self) -> dict:
        return {
            "microphone": self._check_microphone(),
            "input_monitoring": self._check_input_monitoring(),
            "accessibility": True,
        }

    def request_permission(self, permission_type: str) -> bool:
        return self.open_system_settings(permission_type)

    def open_system_settings(self, permission_type: str) -> bool:
        return False

    def print_permission_guide(self) -> None:
        if self._permission_guide:
            print(self._permission_guide)

    @staticmethod
    def _check_microphone() -> bool:
        try:
            import sounddevice as sd

            devices = sd.query_devices()
            if isinstance(devices, dict):
                return devices.get("max_input_channels", 0) > 0
            return any(device.get("max_input_channels", 0) > 0 for device in devices)
        except Exception:
            return False

    @staticmethod
    def _check_input_monitoring() -> bool:
        try:
            from pynput import keyboard

            listener = keyboard.Listener(on_press=lambda _: None, on_release=lambda _: None)
            listener.start()
            trusted = getattr(listener, "IS_TRUSTED", None)
            listener.stop()
            return trusted is not False
        except Exception:
            return True
