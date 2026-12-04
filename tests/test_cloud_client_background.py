"""The desktop session accepts audio before its connection is ready, and may
use a connection that was opened ahead of the key press."""
import json
import sys
import threading
import time
import types

import numpy as np
import pytest

from voiceflow.core import cloud_client
from voiceflow.core.audio import to_pcm16
from voiceflow.core.cloud_client import (
    CloudTranscriptionError,
    CloudTranscriptionSession,
    StandbyConnection,
)


class _FakeSocket:
    def __init__(self):
        self.sent = []
        self._final = threading.Event()

    def send(self, message):
        self.sent.append(message)
        if isinstance(message, str) and json.loads(message).get("type") == "end_of_audio":
            self._final.set()

    def __iter__(self):
        yield json.dumps({"type": "standby_ready"})  # A new server says this first.
        self._final.wait(5)
        yield json.dumps({"type": "history_saved"})  # Unknown types are ignored.
        yield json.dumps({"type": "final_transcript", "raw": "hi", "text": "Hi."})

    def close(self):
        self._final.set()


def _install_connect(monkeypatch, connect):
    module = types.ModuleType("websockets.sync.client")
    module.connect = connect
    monkeypatch.setitem(sys.modules, "websockets.sync.client", module)


def _session(**overrides):
    options = dict(
        base_url="https://hush.example", token="t", client_id="desktop-test",
        app_context=lambda: {"app": "Notes"}, final_timeout=5,
    )
    options.update(overrides)
    return CloudTranscriptionSession(**options)


def _wait_until(condition, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return condition()


# ── Microphone first, connection in the background ────────────────── #

def test_audio_sent_before_the_connection_opens_is_delivered_in_order(monkeypatch):
    socket = _FakeSocket()
    gate = threading.Event()

    def slow_connect(*_args, **_kwargs):
        gate.wait(5)
        return socket

    _install_connect(monkeypatch, slow_connect)
    session = _session().start()
    first = np.full(4, 0.25, dtype="<f4")
    second = np.full(4, 0.5, dtype="<f4")
    session.send_audio(first)
    session.send_audio(second)
    assert socket.sent == []
    gate.set()

    result = session.finish()

    assert result["text"] == "Hi."
    start = json.loads(socket.sent[0])
    assert start["type"] == "start" and start["context"] == {"app": "Notes"}
    assert start["encoding"] == "s16le"
    assert socket.sent[1:3] == [to_pcm16(first), to_pcm16(second)]
    assert json.loads(socket.sent[3]) == {"type": "end_of_audio"}
    metrics = session.latency_metrics
    assert metrics["connect_ms"] is not None and metrics["warm_connection"] is False


def test_start_returns_at_once_and_reports_a_failed_connection_on_finish(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError("refused")

    _install_connect(monkeypatch, refuse)
    session = _session().start()
    session.send_audio(np.zeros(4, dtype="<f4"))
    with pytest.raises(CloudTranscriptionError, match="Could not connect to Hush Cloud"):
        session.finish()


def test_abort_while_connecting_closes_the_late_socket(monkeypatch):
    socket = _FakeSocket()
    closed = threading.Event()
    socket.close = closed.set
    gate = threading.Event()

    def slow_connect(*_args, **_kwargs):
        gate.wait(5)
        return socket

    _install_connect(monkeypatch, slow_connect)
    session = _session().start()
    session.abort()
    gate.set()
    assert closed.wait(5)
    assert socket.sent == []


def test_ten_seconds_of_microphone_blocks_fit_while_the_connection_opens(monkeypatch):
    """A slow connect (5 s) plus one reconnect (5 s) must not overflow the queue."""
    gate = threading.Event()
    socket = _FakeSocket()

    def slow_connect(*_args, **_kwargs):
        gate.wait(5)
        return socket

    _install_connect(monkeypatch, slow_connect)
    session = _session().start()
    block = np.zeros((1024, 1), dtype=np.float32)  # One 64 ms sounddevice block.
    blocks = int(20 / 0.064)
    for _ in range(blocks):
        session.send_audio(block)
    assert session._error is None
    gate.set()
    assert session.finish()["text"] == "Hi."
    assert sum(len(item) for item in socket.sent if isinstance(item, bytes)) == blocks * 2048


def test_app_context_lookup_never_blocks_start(monkeypatch):
    socket = _FakeSocket()
    release = threading.Event()

    def slow_context():
        release.wait(5)
        return {"app": "Slow"}

    _install_connect(monkeypatch, lambda *a, **k: socket)
    started = time.monotonic()
    session = _session(app_context=slow_context).start()
    assert time.monotonic() - started < 0.5
    release.set()
    session.send_audio(np.zeros(4, dtype="<f4"))
    assert session.finish()["text"] == "Hi."
    assert json.loads(socket.sent[0])["context"] == {"app": "Slow"}


# ── Warm standby connection ───────────────────────────────────────── #

class _ScriptedSocket:
    """A socket double.

    ``ready`` chooses whether it behaves like a new server (announces
    ``standby_ready``) or an old one (stays silent). ``dead`` sockets accept
    sends, then close with no reply; ``silent`` ones accept sends and never reply.
    """

    def __init__(self, dead=False, ready=True, silent=False, first_message=None):
        self.dead = dead
        self.silent = silent
        self.closed = False
        self.sent = []
        self.recv_calls = 0
        self._replies = []
        self._greeting = first_message or (json.dumps({"type": "standby_ready"}) if ready else None)
        self._ready = threading.Condition()

    def recv(self, timeout=None):
        self.recv_calls += 1
        if self._greeting is None:
            time.sleep(min(timeout or 0, 0.05))
            raise TimeoutError
        greeting, self._greeting = self._greeting, None
        return greeting

    def send(self, item):
        if self.closed:
            raise RuntimeError("closed")
        self.sent.append(item)
        if self.dead or self.silent:
            return
        with self._ready:
            if isinstance(item, str) and json.loads(item)["type"] == "start":
                self._replies.append(json.dumps({"type": "session_started"}))
            elif isinstance(item, str) and json.loads(item)["type"] == "end_of_audio":
                audio = sum(len(part) for part in self.sent if isinstance(part, bytes))
                self._replies.append(json.dumps({
                    "type": "final_transcript", "raw": "r", "text": f"bytes={audio}",
                }))
            self._ready.notify_all()

    def __iter__(self):
        if self.dead:
            time.sleep(0.05)
            raise RuntimeError("connection reset")
        while True:
            with self._ready:
                while not self._replies and not self.closed:
                    self._ready.wait(0.05)
                if self.closed and not self._replies:
                    return
                reply = self._replies.pop(0)
            yield reply

    def close(self):
        self.closed = True


def _warm_session(standby, token="t"):
    return CloudTranscriptionSession(
        base_url="http://example.test", token=token, client_id="c",
        app_context={}, final_timeout=3, standby=standby,
    )


def _standby_with(sockets, token="t", **options):
    opened = []
    tokens = []

    def connect(*_args, **kwargs):
        tokens.append(kwargs["additional_headers"]["Authorization"])
        socket = sockets.pop(0) if sockets else _ScriptedSocket()
        opened.append(socket)
        return socket

    options.setdefault("ready_timeout", 0.2)
    standby = StandbyConnection(
        base_url="http://example.test", token=token, connect=connect, **options
    ).start()
    _wait_until(lambda: opened and (standby._socket is not None or standby.disabled))
    standby.tokens = tokens
    return standby, opened, connect


def test_session_uses_the_standby_connection_without_connecting_again(monkeypatch):
    first = _ScriptedSocket()
    standby, opened, _ = _standby_with([first])
    try:
        def no_new_connection(*_a, **_k):
            raise AssertionError("the session must not open its own connection")

        _install_connect(monkeypatch, no_new_connection)
        session = _warm_session(standby)
        session.start()
        session.send_audio(np.zeros(160, dtype="float32"))
        result = session.finish()
        assert result["text"] == "bytes=320"  # 160 samples as s16le
        assert session.latency_metrics["warm_connection"] is True
        assert json.loads(first.sent[0])["type"] == "start"
    finally:
        standby.stop()


def test_dead_standby_is_replaced_and_early_audio_is_sent_again(monkeypatch):
    dead, fresh = _ScriptedSocket(dead=True), _ScriptedSocket()
    standby, _, _ = _standby_with([dead])
    standby.stop()  # Keep the maintainer from opening more sockets in this test.
    standby._socket = dead
    standby._opened_at, standby._opened_wall = time.monotonic(), time.time()
    replacements = [fresh]
    _install_connect(monkeypatch, lambda *a, **k: replacements.pop(0))
    session = _warm_session(standby)
    session.start()
    for _ in range(3):
        session.send_audio(np.zeros(160, dtype="float32"))
    result = session.finish()
    assert result["text"] == "bytes=960"
    assert dead.closed is True
    assert replacements == []  # Exactly one replacement was opened.


def test_standby_that_never_confirms_the_session_is_replaced_once(monkeypatch):
    """A half-open connection takes sends but never answers: replace it, keep the audio."""
    monkeypatch.setattr(cloud_client, "SESSION_START_TIMEOUT_SECONDS", 0.15)
    mute, fresh = _ScriptedSocket(silent=True), _ScriptedSocket()
    standby, _, _ = _standby_with([mute])
    standby.stop()
    standby._socket = mute
    standby._opened_at, standby._opened_wall = time.monotonic(), time.time()
    replacements = [fresh]
    _install_connect(monkeypatch, lambda *a, **k: replacements.pop(0))
    session = _warm_session(standby)
    session.start()
    for _ in range(4):
        session.send_audio(np.zeros(160, dtype="float32"))
    result = session.finish()
    assert result["text"] == "bytes=1280"
    assert mute.closed is True


def test_standby_opens_a_new_connection_after_one_is_taken():
    standby, opened, _ = _standby_with([])
    try:
        taken = standby.take()
        assert taken is opened[0]
        assert _wait_until(lambda: len(opened) == 2)
    finally:
        standby.stop()


def test_old_server_without_standby_ready_disables_standby_until_restart(monkeypatch):
    """An old server reserves a work slot for every open connection. The probe
    connection is closed and no connection is ever held against it."""
    old = _ScriptedSocket(ready=False)
    standby, opened, _ = _standby_with([old])
    assert _wait_until(lambda: standby.disabled)
    assert old.closed is True
    assert standby.take() is None
    time.sleep(0.3)
    assert len(opened) == 1  # No further standby connections are attempted.

    # Dictation still works: it connects at key press (the Feature 1 path).
    fresh = _ScriptedSocket(ready=False)
    _install_connect(monkeypatch, lambda *a, **k: fresh)
    session = _warm_session(standby)
    session.start()
    session.send_audio(np.zeros(160, dtype="float32"))
    assert session.finish()["text"] == "bytes=320"
    assert session.latency_metrics["warm_connection"] is False


def test_any_other_first_message_also_disables_standby():
    busy = _ScriptedSocket(first_message=json.dumps({"type": "error", "message": "busy"}))
    standby, _, _ = _standby_with([busy])
    assert _wait_until(lambda: standby.disabled)
    assert busy.closed is True and standby.take() is None


def test_offline_standby_backs_off_and_recovers():
    attempts = []
    good = _ScriptedSocket()

    def connect(*_a, **_k):
        attempts.append(time.monotonic())
        if len(attempts) < 3:
            raise OSError("offline")
        return good

    standby = StandbyConnection(base_url="http://example.test", token="t", connect=connect)
    standby._wake.wait = lambda delay=None: time.sleep(min(delay or 0, 0.02))  # Shorten the waits.
    standby.start()
    try:
        assert _wait_until(lambda: standby._socket is good)
        assert standby.disabled is False
    finally:
        standby.stop()


def test_standby_token_is_asked_for_each_connection_and_must_match_at_use():
    """Account mode: the token comes from a provider and can change (sign-out, sign-in)."""
    current = {"token": "first"}
    standby, opened, _ = _standby_with([], token=lambda: current["token"])
    try:
        assert standby.tokens == ["Bearer first"]
        current["token"] = "second"
        # The connection opened with the old token is replaced, not kept.
        assert _wait_until(lambda: standby._socket_token == "second")
        assert opened[0].closed is True and standby.tokens[-1] == "Bearer second"
        # A session holding yet another token must not be given this connection.
        held = standby._socket
        assert standby.take("third") is None
        assert held.closed is True
    finally:
        standby.stop()


def test_standby_waits_while_no_token_is_available():
    def signed_out():
        raise RuntimeError("Sign in from the Hush dashboard before recording.")

    opened = []
    standby = StandbyConnection(
        base_url="http://example.test", token=signed_out,
        connect=lambda *a, **k: opened.append(1),
    ).start()
    try:
        time.sleep(0.15)
        assert opened == [] and standby.take("anything") is None
        assert standby.disabled is False
    finally:
        standby.stop()


def test_standby_older_than_the_limit_is_not_used_even_after_sleep():
    """The monotonic clock stops during sleep; the wall clock still shows the age."""
    standby, opened, _ = _standby_with([])
    standby.stop()
    standby._socket = opened[0]
    opened[0].closed = False
    standby._opened_at = time.monotonic()      # Looks fresh to the monotonic clock,
    standby._opened_wall = time.time() - 600   # but ten minutes passed asleep.
    assert standby.take("t") is None
    assert opened[0].closed is True


def test_empty_token_is_rejected_like_the_session_does():
    with pytest.raises(CloudTranscriptionError):
        StandbyConnection(base_url="http://example.test", token=" ")


# ── A connection that ends half way through a dictation ───────────── #

class _DyingSocket:
    """Sends two partial transcripts, then the connection ends (a killed pod)."""

    def __init__(self, error=None):
        self.sent = []
        self._error = error

    def send(self, message):
        self.sent.append(message)

    def __iter__(self):
        yield json.dumps({"type": "session_started"})
        yield json.dumps({"type": "partial_transcript", "text": "schedule a"})
        yield json.dumps({"type": "partial_transcript", "text": "schedule a meeting at ten"})
        if self._error is not None:
            raise self._error

    def close(self):
        pass


@pytest.mark.parametrize("error", [None, RuntimeError("connection reset")])
def test_lost_connection_keeps_the_last_partial_text(monkeypatch, error):
    _install_connect(monkeypatch, lambda *args, **kwargs: _DyingSocket(error))
    session = _session().start()
    assert _wait_until(lambda: session._complete.is_set())
    with pytest.raises(CloudTranscriptionError):
        session.finish()
    assert session.last_partial_text == "schedule a meeting at ten"
    assert session.connection_lost is True


def test_a_normal_dictation_is_not_marked_as_a_lost_connection(monkeypatch):
    _install_connect(monkeypatch, lambda *args, **kwargs: _FakeSocket())
    session = _session().start()
    assert session.finish()["text"] == "Hi."
    assert session.connection_lost is False
    assert session.last_partial_text == ""


def test_server_error_message_is_not_a_lost_connection(monkeypatch):
    class _ErrorSocket(_DyingSocket):
        def __iter__(self):
            yield json.dumps({"type": "partial_transcript", "text": "hello"})
            yield json.dumps({"type": "error", "message": "Quota exceeded."})

    _install_connect(monkeypatch, lambda *args, **kwargs: _ErrorSocket())
    session = _session().start()
    with pytest.raises(CloudTranscriptionError):
        session.finish()
    assert session.connection_lost is False
    assert session.last_partial_text == "hello"
