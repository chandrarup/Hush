"""Type the transcript into the focused application while the user speaks.

Each partial transcript replaces the previous one with the smallest edit: the
shared beginning stays, the changed end is deleted with backspaces, and the new
end is typed. The final cleaned text is applied the same way, so the rough live
text turns into the finished text in one quick step.

Safety rules:
  * Only characters this writer typed are ever deleted.
  * If the user moves to another application, the writer stops editing and the
    caller inserts the final text in the normal way.
"""

from __future__ import annotations

import threading
from typing import Protocol


class Typist(Protocol):
    def type_text(self, text: str) -> bool: ...
    def delete_backward(self, count: int) -> bool: ...
    def focus_token(self) -> object: ...


def live_safe_text(text: str) -> str:
    """Remove pieces that editors rewrite on their own while text is typed.

    Smart punctuation turns ``...`` and ``--`` into one character, which would
    make the count of typed characters wrong. The final text is not filtered.
    """
    cleaned = " ".join(str(text or "").split())
    while cleaned.endswith(("...", "…", "..")):
        cleaned = cleaned.rstrip(".…").rstrip()
    return cleaned.replace("...", ",").replace("--", ",")


def _shared_prefix(first: str, second: str) -> int:
    limit = min(len(first), len(second))
    index = 0
    while index < limit and first[index] == second[index]:
        index += 1
    return index


class LiveTextWriter:
    """Keep the focused text field in step with the newest transcript."""

    def __init__(self, typist: Typist) -> None:
        self._typist = typist
        self._focus = self._read_focus()
        self._typed = ""
        self._pending: str | None = None
        self._detached = False
        self._closed = False
        self._condition = threading.Condition()
        self._edit_lock = threading.Lock()
        self._worker = threading.Thread(
            target=self._run, daemon=True, name="live-text-writer"
        )
        self._worker.start()

    @property
    def typed_text(self) -> str:
        return self._typed

    @property
    def detached(self) -> bool:
        return self._detached

    def update(self, text: str) -> None:
        """Show a newer partial transcript. Never blocks; the newest text wins."""
        safe = live_safe_text(text)
        if not safe:
            return
        with self._condition:
            if self._closed:
                return
            self._pending = safe
            self._condition.notify()

    def finish(self, final_text: str) -> bool:
        """Replace the live text with the final text.

        Returns ``False`` when the writer could not do it (focus moved, typing
        failed, or no live text was typed). The caller then inserts the final
        text normally.
        """
        self._stop_worker()
        with self._edit_lock:
            if self._detached:
                return False
            text = str(final_text or "").strip()
            if not self._typed:
                # Nothing was typed live, so there is nothing to replace: the
                # caller inserts the final text with its normal method.
                return not text
            return self._apply(text)

    def cancel(self) -> None:
        """Stop editing and leave what is already typed in place."""
        self._stop_worker()

    def _stop_worker(self) -> None:
        with self._condition:
            self._closed = True
            self._pending = None
            self._condition.notify()
        if self._worker is not threading.current_thread():
            self._worker.join(timeout=2.0)

    def _run(self) -> None:
        while True:
            with self._condition:
                while self._pending is None and not self._closed:
                    self._condition.wait()
                if self._closed:
                    return
                text, self._pending = self._pending, None
            with self._edit_lock:
                if not self._detached:
                    self._apply(text)

    def _read_focus(self) -> object:
        try:
            return self._typist.focus_token()
        except Exception:
            return None

    def _apply(self, text: str) -> bool:
        if text == self._typed:
            return True
        if self._read_focus() != self._focus:
            self._detached = True
            print("[live] The focused application changed; live editing stopped.")
            return False
        keep = _shared_prefix(self._typed, text)
        remove = len(self._typed) - keep
        addition = text[keep:]
        try:
            if remove and not self._typist.delete_backward(remove):
                raise RuntimeError("delete failed")
            # Record progress after each step so a failure never loses count.
            self._typed = self._typed[:keep]
            if addition and not self._typist.type_text(addition):
                raise RuntimeError("typing failed")
            self._typed = text
            return True
        except Exception as exc:
            self._detached = True
            print(f"[live] Live editing stopped: {exc}")
            return False
