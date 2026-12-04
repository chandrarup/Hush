"""macOS text injection strategies."""

from __future__ import annotations

import subprocess
import threading
import time

from ..common.clipboard import paste_with_gui, print_injection_failure
from .tcc import is_accessibility_trusted


class MacOSTextInjector:
    """Inject text through Quartz, clipboard paste, or pyautogui fallback."""

    def inject_text(self, text: str, preferred_method: str = "auto") -> bool:
        if not text or not text.strip():
            return False
        text = text.strip()
        strategies = {
            "auto": (self._quartz, self._clipboard_paste, self._gui_paste),
            "quartz": (self._quartz, self._clipboard_paste, self._gui_paste),
            "clipboard": (self._clipboard_paste, self._quartz, self._gui_paste),
            "pyautogui": (self._gui_paste, self._quartz, self._clipboard_paste),
        }
        for strategy in strategies.get(preferred_method, strategies["auto"]):
            if strategy(text):
                return True
        return print_injection_failure()

    @staticmethod
    def _quartz(text: str) -> bool:
        try:
            from Quartz import (
                CGEventCreateKeyboardEvent,
                CGEventKeyboardSetUnicodeString,
                CGEventPost,
                CGEventSourceCreate,
                kCGEventSourceStateHIDSystemState,
                kCGHIDEventTap,
            )

            source = CGEventSourceCreate(kCGEventSourceStateHIDSystemState)
            for start in range(0, len(text), 50):
                for char in text[start : start + 50]:
                    key_down = CGEventCreateKeyboardEvent(source, 0, True)
                    CGEventKeyboardSetUnicodeString(key_down, len(char), char)
                    CGEventPost(kCGHIDEventTap, key_down)
                    key_up = CGEventCreateKeyboardEvent(source, 0, False)
                    CGEventKeyboardSetUnicodeString(key_up, len(char), char)
                    CGEventPost(kCGHIDEventTap, key_up)
                if start + 50 < len(text):
                    time.sleep(0.01)
            print(f"[text] Quartz injected {len(text)} characters.")
            return True
        except Exception as exc:
            print(f"[text] Quartz injection failed: {exc}")
            return False

    # ── Live editing while the hotkey is still held ──────────────────── #
    #
    # These events use a private event source and carry no modifier flags.
    # The user is holding the hotkey (often Control) while they speak; without
    # this, every typed character would arrive as a keyboard shortcut.

    @staticmethod
    def _post_key(source, key_code: int, text: str | None = None) -> None:
        from Quartz import (
            CGEventCreateKeyboardEvent,
            CGEventKeyboardSetUnicodeString,
            CGEventPost,
            CGEventSetFlags,
            kCGHIDEventTap,
        )

        for is_down in (True, False):
            event = CGEventCreateKeyboardEvent(source, key_code, is_down)
            if text is not None:
                units = len(text.encode("utf-16-le")) // 2
                CGEventKeyboardSetUnicodeString(event, units, text)
            CGEventSetFlags(event, 0)
            CGEventPost(kCGHIDEventTap, event)

    @staticmethod
    def _private_source():
        from Quartz import CGEventSourceCreate, kCGEventSourceStatePrivate

        return CGEventSourceCreate(kCGEventSourceStatePrivate)

    def type_text(self, text: str) -> bool:
        """Type characters at the cursor without touching the clipboard."""
        try:
            source = self._private_source()
            for index, char in enumerate(text):
                self._post_key(source, 0, char)
                if index % 40 == 39:
                    time.sleep(0.004)
            return True
        except Exception as exc:
            print(f"[text] Live typing failed: {exc}")
            return False

    def delete_backward(self, count: int) -> bool:
        """Press Delete ``count`` times."""
        try:
            source = self._private_source()
            for index in range(max(0, count)):
                self._post_key(source, 51)
                if index % 40 == 39:
                    time.sleep(0.004)
            if count:
                # Let the application finish deleting before new text arrives.
                time.sleep(0.008)
            return True
        except Exception as exc:
            print(f"[text] Live delete failed: {exc}")
            return False

    @staticmethod
    def focus_token() -> object:
        """Identify the frontmost application; live editing stops if it changes."""
        from AppKit import NSWorkspace

        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        return int(app.processIdentifier()) if app is not None else None

    @staticmethod
    def _clipboard_paste(text: str) -> bool:
        try:
            previous = subprocess.run(["pbpaste"], capture_output=True, timeout=2).stdout
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, timeout=3)
            time.sleep(0.06)
            result = subprocess.run(
                ["osascript", "-e", 'tell application "System Events" to keystroke "v" using command down'],
                capture_output=True,
                timeout=5,
            )
            if previous:
                threading.Thread(
                    target=MacOSTextInjector._restore_clipboard,
                    args=(previous,),
                    daemon=True,
                    name="clipboard-restore",
                ).start()
            return result.returncode == 0
        except Exception as exc:
            print(f"[text] Clipboard paste failed: {exc}")
            return False

    @staticmethod
    def _restore_clipboard(previous: bytes) -> None:
        time.sleep(0.5)
        try:
            subprocess.run(["pbcopy"], input=previous, timeout=2)
        except Exception:
            pass

    @staticmethod
    def _gui_paste(text: str) -> bool:
        return paste_with_gui(text, "command+v")


def check_accessibility_permission() -> bool:
    trusted = is_accessibility_trusted()
    if not trusted:
        print("[permission] Accessibility is required for text injection.")
        print("[permission] System Settings -> Privacy & Security -> Accessibility")
    return trusted
