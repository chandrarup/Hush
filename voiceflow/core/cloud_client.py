"""Streaming client used by the thin Hush desktop application."""

from __future__ import annotations

import json
import queue
import threading
import time
import uuid
from collections.abc import Callable
from urllib.parse import urlsplit, urlunsplit

import numpy as np

from .audio import to_pcm16

WIRE_ENCODINGS = {"float32le", "s16le"}

_END_OF_AUDIO = object()


class CloudTranscriptionError(RuntimeError):
    """Raised when a cloud transcription session cannot complete."""


def ensure_client_id(config: dict) -> str:
    """Return a stable client id, generating one in the supplied config if needed."""
    value = str(config.get("client_id", "")).strip()
    if value:
        return value
    value = f"desktop-{uuid.uuid4().hex[:12]}"
    config["client_id"] = value
    return value


def websocket_url(base_url: str) -> str:
    """Build the authenticated cloud WebSocket URL from the HTTP base URL."""
    parsed = urlsplit(base_url.strip().rstrip("/"))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise CloudTranscriptionError(
            "Set cloud.base_url to the Hush VM address, including http:// or https://."
        )
    scheme = "wss" if parsed.scheme == "https" else "ws"
    path = f"{parsed.path.rstrip('/')}/ws/transcribe"
    return urlunsplit((scheme, parsed.netloc, path, "", ""))


# A new server says ``standby_ready`` right after accepting a connection and
# gives an idle connection no work slot. An older server stays silent and
# reserves a slot at once, so a connection is only kept waiting after this
# message was seen on it.
STANDBY_READY_TIMEOUT_SECONDS = 1.0
# A standby that accepted the start message but never confirmed the session is
# treated as dead after this long, and replaced once.
SESSION_START_TIMEOUT_SECONDS = 4.0


def _open_socket(connect, url: str, token: str, connect_timeout: float):
    return connect(
        url,
        open_timeout=connect_timeout,
        close_timeout=2,
        max_size=2 * 1024 * 1024,
        additional_headers={"Authorization": f"Bearer {token}"},
    )


def _socket_is_open(socket) -> bool:
    """Best-effort check that a WebSocket has not been closed by either side."""
    try:
        from websockets.protocol import State

        return socket.protocol.state is State.OPEN
    except Exception:
        # Test doubles and other socket types: trust them until a send fails.
        return not getattr(socket, "closed", False)


def _close_quietly(socket) -> None:
    try:
        socket.close()
    except Exception:
        pass


class StandbyConnection:
    """Hold one opened, authenticated connection ready for the next dictation.

    The handshake (TCP, TLS, WebSocket upgrade) is done before the hotkey is
    pressed. A connection is kept only after the server announced
    ``standby_ready`` on it; if a server does not, standby switches itself off
    until the app restarts and every dictation connects at key press instead.
    The standby is replaced before it gets old enough for the server or the
    load balancer to end it.

    ``token`` may be a callable. It is asked for the current token before each
    connection, and may raise or return "" while no valid token exists (for
    example when the account is signed out).
    """

    def __init__(
        self,
        *,
        base_url: str,
        token: str | Callable[[], str],
        connect_timeout: float = 5,
        max_age_seconds: float = 120,
        ready_timeout: float = STANDBY_READY_TIMEOUT_SECONDS,
        connect=None,
    ):
        if not callable(token) and not str(token).strip():
            raise CloudTranscriptionError("Set cloud.token before starting cloud dictation.")
        self._url = websocket_url(base_url)
        self._token = token
        self._connect_timeout = connect_timeout
        self._max_age = max_age_seconds
        self._ready_timeout = ready_timeout
        self._connect = connect
        self._socket = None
        self._socket_token = ""
        self._opened_at = 0.0
        self._opened_wall = 0.0
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stopped = False
        self._disabled = False
        self._thread: threading.Thread | None = None

    @property
    def disabled(self) -> bool:
        """True once a server without standby support was met."""
        return self._disabled

    def start(self) -> "StandbyConnection":
        if self._connect is None:
            from websockets.sync.client import connect

            self._connect = connect
        self._thread = threading.Thread(
            target=self._maintain, daemon=True, name="cloud-standby"
        )
        self._thread.start()
        return self

    def take(self, token: str | None = None):
        """Return the ready connection, or ``None``. A new one is then prepared.

        When ``token`` is given, a connection opened with a different token is
        discarded instead of returned.
        """
        with self._lock:
            socket, self._socket = self._socket, None
            socket_token = self._socket_token
            age = self._age()
        self._wake.set()
        if socket is None:
            return None
        stale = age > self._max_age + 30 or not _socket_is_open(socket)
        if stale or (token is not None and token != socket_token):
            _close_quietly(socket)
            return None
        return socket

    def stop(self) -> None:
        self._stopped = True
        self._wake.set()
        with self._lock:
            socket, self._socket = self._socket, None
        if socket is not None:
            _close_quietly(socket)

    def _age(self) -> float:
        # The monotonic clock stops while the computer sleeps; the wall clock
        # does not. Use whichever says the connection is older.
        return max(time.monotonic() - self._opened_at, time.time() - self._opened_wall)

    def _current_token(self) -> str:
        if not callable(self._token):
            return str(self._token)
        try:
            return str(self._token() or "")
        except Exception:
            return ""

    def _needs_replacement(self, token: str) -> bool:
        with self._lock:
            socket = self._socket
            socket_token = self._socket_token
            age = self._age()
        return (
            socket is None
            or age > self._max_age
            or socket_token != token
            or not _socket_is_open(socket)
        )

    def _server_is_ready(self, socket) -> bool | None:
        """True: standby supported. False: not supported. None: connection lost."""
        try:
            message = socket.recv(timeout=self._ready_timeout)
        except TimeoutError:
            return False
        except Exception:
            return None
        try:
            event = json.loads(message) if isinstance(message, str) else None
        except ValueError:
            event = None
        return isinstance(event, dict) and event.get("type") == "standby_ready"

    def _maintain(self) -> None:
        delay = 1.0
        while not self._stopped:
            token = self._current_token()
            if self._needs_replacement(token):
                fresh = None
                ready: bool | None = None
                if token.strip():
                    try:
                        fresh = _open_socket(
                            self._connect, self._url, token, self._connect_timeout
                        )
                    except Exception:
                        fresh = None
                if fresh is not None:
                    ready = self._server_is_ready(fresh)
                    if ready is False:
                        # An older server: waiting connections would occupy its
                        # work slots. Never hold one against it.
                        _close_quietly(fresh)
                        self._disabled = True
                        print("[cloud] This server does not support a warm connection; "
                              "connecting at key press instead.")
                        self.stop()
                        return
                    if ready is None:
                        _close_quietly(fresh)
                        fresh = None
                if fresh is None:
                    # Offline, signed out, or server away: try again later, a
                    # little slower each time.
                    self._wake.wait(delay)
                    self._wake.clear()
                    delay = min(delay * 2, 30.0)
                    continue
                delay = 1.0
                with self._lock:
                    old, self._socket = self._socket, fresh
                    self._socket_token = token
                    self._opened_at = time.monotonic()
                    self._opened_wall = time.time()
                if old is not None:
                    _close_quietly(old)
                if self._stopped:
                    self.stop()
                    return
            self._wake.wait(1.0)
            self._wake.clear()


class CloudTranscriptionSession:
    """Send microphone chunks to Hush Cloud and wait for one final result."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        client_id: str,
        app_context: dict | Callable[[], dict],
        cleanup_level: str = "light",
        sample_rate: int = 16_000,
        connect_timeout: float = 5,
        final_timeout: float = 90,
        on_partial: Callable[[str], None] | None = None,
        on_partial_event: Callable[[dict], None] | None = None,
        encoding: str = "s16le",
        standby: StandbyConnection | None = None,
    ):
        if not token.strip():
            raise CloudTranscriptionError("Set cloud.token before starting cloud dictation.")
        self._standby = standby
        self._used_standby = False
        self._connect = None
        self._start_payload = ""
        self._start_sent_at: float | None = None
        # While a standby connection has not confirmed the session, everything
        # sent on it is kept, so a connection that turns out to be dead can be
        # replaced without losing the first words.
        self._backlog: list[bytes | object] = []
        self._session_started = threading.Event()
        self._retry_requested = threading.Event()
        self._retries_left = 1
        self._state_lock = threading.RLock()
        self._url = websocket_url(base_url)
        self._token = token
        self._client_id = client_id
        # A callable is resolved on the connection thread, so a slow lookup of
        # the active application never delays the microphone.
        self._app_context = app_context if callable(app_context) else dict(app_context)
        self._cleanup_level = cleanup_level
        self._sample_rate = sample_rate
        self._encoding = encoding if encoding in WIRE_ENCODINGS else "s16le"
        self._connect_timeout = connect_timeout
        self._final_timeout = final_timeout
        self._on_partial = on_partial
        self._on_partial_event = on_partial_event
        self._socket = None
        # Audio waits here while the connection opens. One microphone block is
        # 64 ms (1024 frames, 2 KB as s16le), so 512 blocks hold about 33 s:
        # several times the longest connect, start and one reconnect together.
        self._send_queue: queue.Queue[bytes | object] = queue.Queue(maxsize=512)
        self._complete = threading.Event()
        self._sender: threading.Thread | None = None
        self._receiver: threading.Thread | None = None
        self._result: dict | None = None
        self._error: str | None = None
        self._closed = False
        self._started_at: float | None = None
        self._connected_at: float | None = None
        self._first_partial_at: float | None = None
        # Kept so a dictation cut short still leaves the user with what was heard.
        self._last_partial_text = ""
        self._connection_lost = False
        self._text_ready_at: float | None = None
        self._finish_requested_at: float | None = None
        self._completed_at: float | None = None

    def start(self) -> "CloudTranscriptionSession":
        """Begin connecting in the background and return immediately.

        Audio passed to ``send_audio`` is queued from this moment, so speech
        recorded while the connection opens is sent, in order, as soon as it is
        ready. A connection failure is reported by ``finish``.
        """
        try:
            from websockets.sync.client import connect
        except ImportError as exc:
            raise CloudTranscriptionError(
                "The cloud streaming dependency is missing. Run uv sync."
            ) from exc

        self._started_at = time.monotonic()
        self._sender = threading.Thread(
            target=self._connect_and_send,
            args=(connect,),
            daemon=True,
            name="cloud-audio-sender",
        )
        self._sender.start()
        return self

    def _resolve_app_context(self) -> dict:
        if not callable(self._app_context):
            return self._app_context
        try:
            return dict(self._app_context() or {})
        except Exception:
            return {}

    def _connect_failed(self) -> None:
        self._fail("Could not connect to Hush Cloud. Check the VM address, firewall, and token.")

    def _connect_and_send(self, connect) -> None:
        """Open the socket, announce the session, then drain the audio queue."""
        self._connect = connect
        context: dict = {}

        def load_context() -> None:
            context.update(self._resolve_app_context())

        context_thread = threading.Thread(
            target=load_context, daemon=True, name="cloud-app-context"
        )
        context_thread.start()

        socket = None
        if self._standby is not None:
            try:
                socket = self._standby.take(self._token)
            except Exception:
                socket = None
        self._used_standby = socket is not None
        if socket is None:
            try:
                socket = _open_socket(connect, self._url, self._token, self._connect_timeout)
            except Exception:
                self._connect_failed()
                return
            # A connection opened just now is known to be good.
            self._retries_left = 0

        if self._complete.is_set():
            # The dictation was cancelled while the connection was opening.
            _close_quietly(socket)
            return
        self._connected_at = time.monotonic()
        context_thread.join(timeout=1.0)
        self._start_payload = json.dumps({
            "type": "start",
            "client_id": self._client_id,
            "sample_rate": self._sample_rate,
            "channels": 1,
            "encoding": self._encoding,
            "cleanup_level": self._cleanup_level,
            "context": dict(context),
        })
        if not self._begin_on(socket):
            return
        self._send_loop()

    def _begin_on(self, socket) -> bool:
        """Announce the session on ``socket`` and start reading its replies."""
        with self._state_lock:
            if self._complete.is_set():
                # Cancelled a moment ago: never leave a late socket open.
                _close_quietly(socket)
                return False
            self._socket = socket
        try:
            socket.send(self._start_payload)
        except Exception as exc:
            if self._retries_left > 0:
                return self._reconnect()
            self._fail(f"Could not start the cloud session: {exc}")
            return False
        self._start_sent_at = time.monotonic()
        self._receiver = threading.Thread(
            target=self._receive_loop,
            args=(socket,),
            daemon=True,
            name="cloud-transcript-receiver",
        )
        self._receiver.start()
        return True

    def _reconnect(self) -> bool:
        """Replace a dead standby connection and resend what was already sent."""
        with self._state_lock:
            self._retries_left = 0
            self._retry_requested.clear()
            old, self._socket = self._socket, None
        if old is not None:
            _close_quietly(old)
        if self._complete.is_set():
            return False
        print("[cloud] The standby connection had ended; opening a new one.")
        try:
            socket = _open_socket(self._connect, self._url, self._token, self._connect_timeout)
        except Exception:
            self._connect_failed()
            return False
        if not self._begin_on(socket):
            return False
        try:
            for item in list(self._backlog):
                self._send_item(socket, item)
        except Exception as exc:
            self._fail(f"Audio streaming failed: {exc}")
            return False
        self._backlog.clear()
        return True

    def send_audio(self, chunk: np.ndarray) -> None:
        """Queue one sounddevice callback block without blocking the audio thread."""
        if self._closed or self._complete.is_set():
            return
        if self._encoding == "s16le":
            payload = to_pcm16(chunk)
        else:
            mono = np.asarray(chunk, dtype="<f4")
            if mono.ndim > 1:
                mono = mono[:, 0]
            payload = np.ascontiguousarray(mono).tobytes()
        try:
            self._send_queue.put_nowait(payload)
        except queue.Full:
            self._fail("The cloud connection could not keep up with microphone audio.")

    def finish(self) -> dict:
        """Flush queued audio, signal completion, and return the final transcript event."""
        if self._finish_requested_at is None:
            self._finish_requested_at = time.monotonic()
        if not self._complete.is_set():
            try:
                self._send_queue.put(_END_OF_AUDIO, timeout=1)
            except queue.Full:
                self._fail("The cloud audio queue is full.")

        if not self._complete.wait(self._final_timeout):
            self._fail("Timed out waiting for the cloud transcription result.")

        self._close_socket()
        if self._error:
            raise CloudTranscriptionError(self._error)
        if not self._result:
            raise CloudTranscriptionError("The cloud session ended without a final transcript.")
        return self._result

    @property
    def last_partial_text(self) -> str:
        """The newest live transcript received, even if the session later failed."""
        return self._last_partial_text

    @property
    def connection_lost(self) -> bool:
        """True when the session failed because the connection ended, not for another reason."""
        return self._connection_lost

    @property
    def latency_metrics(self) -> dict[str, float | None]:
        """Return client-observed latency values in milliseconds."""
        first_partial_ms = None
        release_to_final_ms = None
        release_to_text_ready_ms = None
        connect_ms = None
        if self._started_at is not None and self._connected_at is not None:
            connect_ms = round((self._connected_at - self._started_at) * 1000, 1)
        if self._started_at is not None and self._first_partial_at is not None:
            first_partial_ms = round((self._first_partial_at - self._started_at) * 1000, 1)
        if self._finish_requested_at is not None and self._completed_at is not None:
            release_to_final_ms = round(
                (self._completed_at - self._finish_requested_at) * 1000,
                1,
            )
        if self._finish_requested_at is not None and self._text_ready_at is not None:
            release_to_text_ready_ms = round((self._text_ready_at - self._finish_requested_at) * 1000, 1)
        return {
            "warm_connection": self._used_standby,
            "connect_ms": connect_ms,
            "first_partial_ms": first_partial_ms,
            "release_to_final_ms": release_to_final_ms,
            "release_to_text_ready_ms": release_to_text_ready_ms,
        }

    def abort(self) -> None:
        self._fail("Cloud transcription was cancelled.")

    @staticmethod
    def _send_item(socket, item) -> None:
        if item is _END_OF_AUDIO:
            socket.send(json.dumps({"type": "end_of_audio"}))
        else:
            socket.send(item)

    def _can_retry(self) -> bool:
        """Only an unconfirmed standby connection may be replaced, and only once."""
        return self._retries_left > 0 and not self._session_started.is_set()

    def _start_is_overdue(self) -> bool:
        return (
            self._can_retry()
            and self._start_sent_at is not None
            and time.monotonic() - self._start_sent_at > SESSION_START_TIMEOUT_SECONDS
        )

    def _send_loop(self) -> None:
        end_sent = False
        try:
            while not self._complete.is_set():
                if self._retry_requested.is_set() or self._start_is_overdue():
                    if not self._reconnect():
                        return
                    continue
                if end_sent:
                    # All audio is sent. Stay only while a replacement
                    # connection could still be needed.
                    if not self._can_retry():
                        return
                    self._retry_requested.wait(0.05)
                    continue
                try:
                    item = self._send_queue.get(timeout=0.05 if self._can_retry() else 0.25)
                except queue.Empty:
                    continue
                socket = self._socket
                if socket is None:
                    return
                if self._can_retry():
                    self._backlog.append(item)
                elif self._backlog:
                    self._backlog.clear()
                try:
                    self._send_item(socket, item)
                except Exception:
                    if not self._can_retry():
                        raise
                    if not self._reconnect():
                        return
                if item is _END_OF_AUDIO:
                    end_sent = True
        except Exception as exc:
            if not self._complete.is_set():
                self._connection_lost = True
            self._fail(f"Audio streaming failed: {exc}")

    def _receive_loop(self, socket) -> None:
        def connection_lost(message: str) -> None:
            with self._state_lock:
                if self._complete.is_set() or socket is not self._socket:
                    return
                if self._can_retry():
                    self._retry_requested.set()
                    return
                self._connection_lost = True
            self._fail(message)

        try:
            for message in socket:
                if not isinstance(message, str):
                    continue
                if socket is not self._socket:
                    return  # This connection was replaced; its late replies do not count.
                event = json.loads(message)
                event_type = event.get("type")
                if event_type == "session_started":
                    self._session_started.set()
                elif event_type == "partial_transcript":
                    self._session_started.set()
                    text = str(event.get("text", "")).strip()
                    if self._first_partial_at is None:
                        self._first_partial_at = time.monotonic()
                    if text:
                        self._last_partial_text = text
                    if text and self._on_partial is not None:
                        self._on_partial(text)
                    if text and self._on_partial_event is not None:
                        self._on_partial_event(event)
                elif event_type == "transcript_ready":
                    self._text_ready_at = time.monotonic()
                    ready_text = str(event.get("text", "")).strip()
                    if ready_text:
                        # Better than any partial if the final event never arrives.
                        self._last_partial_text = ready_text
                    if self._on_partial_event is not None:
                        self._on_partial_event(event)
                elif event_type == "final_transcript":
                    self._result = event
                    self._completed_at = time.monotonic()
                    self._complete.set()
                    return
                elif event_type == "error":
                    self._fail(str(event.get("message") or "Cloud transcription failed."))
                    return
                # Anything else (standby_ready, history_saved, ...) is ignored.
        except Exception as exc:
            connection_lost(f"Cloud connection closed unexpectedly: {exc}")
            return
        connection_lost("Cloud connection closed before a final transcript was returned.")

    def _fail(self, message: str) -> None:
        if self._complete.is_set():
            return
        self._error = message
        self._complete.set()
        self._close_socket()

    def _close_socket(self) -> None:
        self._closed = True
        with self._state_lock:
            socket, self._socket = self._socket, None
        if socket is not None:
            _close_quietly(socket)
