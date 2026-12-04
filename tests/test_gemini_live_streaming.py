"""Gemini Live streaming backend: wire format, silence guard, sessions, cleanup tiers."""

import asyncio
import json
import time
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from voiceflow.config.cloud_asr import cloud_asr_settings, normalize_cleanup_level
from voiceflow.core import cleaner, cloud_client
from voiceflow.core.audio import to_pcm16
from voiceflow.core.text_rules import rule_cleanup
from voiceflow.core.transcriber import GeminiLiveTranscriber, pcm16_to_float32
from voiceflow.web import api_server


# ── Fake Live API ─────────────────────────────────────────────────────── #

def _message(*, interim=None, final=None, complete=False, activity=None):
    content = None
    if interim is not None or final is not None or complete:
        content = SimpleNamespace(
            interim_input_transcription=SimpleNamespace(text=interim) if interim else None,
            input_transcription=SimpleNamespace(text=final) if final else None,
            generation_complete=complete, turn_complete=False,
        )
    voice = SimpleNamespace(voice_activity_type=f"VoiceActivityType.{activity}") if activity else None
    return SimpleNamespace(server_content=content, voice_activity=voice)


class FakeLiveSession:
    def __init__(self, transcript, log):
        self.transcript = transcript
        self.log = log
        self.audio_bytes = 0
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.calls = []

    async def send_realtime_input(self, **kwargs):
        kind = next(iter(kwargs))
        self.calls.append(kind)
        if kind == "audio":
            self.audio_bytes += len(kwargs["audio"].data)
            if self.transcript and self.audio_bytes >= 3200:
                self.inbox.put_nowait(_message(interim=self.transcript.split()[0]))
        elif kind == "activity_end":
            if self.transcript:
                self.inbox.put_nowait(_message(final=self.transcript))
                self.inbox.put_nowait(_message(complete=True))
            self.inbox.put_nowait(_message(activity="ACTIVITY_END"))

    async def receive(self):
        while True:
            yield await self.inbox.get()


class FakeLiveClient:
    """Each connection transcribes to the next scripted text."""

    def __init__(self, transcripts, connect_delay=0.0):
        self.transcripts = list(transcripts)
        self.connect_delay = connect_delay
        self.sessions: list[FakeLiveSession] = []
        self.configs = []
        self.aio = SimpleNamespace(live=SimpleNamespace(connect=self._connect))

    def _connect(self, model, config):
        client = self

        class Manager:
            async def __aenter__(self):
                await asyncio.sleep(client.connect_delay)
                session = FakeLiveSession(client.transcripts.pop(0) if client.transcripts else "", client)
                client.sessions.append(session)
                client.configs.append(config)
                return session

            async def __aexit__(self, *args):
                return False

        return Manager()


def _transcriber(client, prewarm=False):
    transcriber = GeminiLiveTranscriber("gemini-3.5-transcribe-live", "test-project", prewarm=prewarm)
    transcriber._client = client
    return transcriber


def _speech(seconds=1.0):
    t = np.arange(int(16000 * seconds)) / 16000
    return (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


async def _run_turn(transcriber, audio, mode="SMART"):
    interims = []
    session = transcriber.start(mode, interims.append)
    pcm = to_pcm16(audio)
    for offset in range(0, len(pcm), 2048):
        session.accept_chunk(pcm[offset:offset + 2048])
        await asyncio.sleep(0)
    return await session.finalize(), interims


# ── int16 framing ─────────────────────────────────────────────────────── #

def test_pcm16_halves_payload_and_round_trips_within_one_lsb():
    audio = np.array([0.0, 0.5, -0.5, 1.0, -1.0, 1.7], dtype=np.float32)
    pcm = to_pcm16(audio)
    assert len(pcm) == audio.size * 2
    restored = pcm16_to_float32(pcm)
    assert np.allclose(restored, np.clip(audio, -1, 1), atol=1 / 32767)


def test_cloud_client_streams_s16le_by_default(monkeypatch):
    sent = []
    socket = SimpleNamespace(send=sent.append, close=lambda: None, __iter__=lambda self: iter(()))
    monkeypatch.setattr("websockets.sync.client.connect", lambda *a, **k: socket)
    session = cloud_client.CloudTranscriptionSession(
        base_url="https://hush.example", token="t", client_id="c", app_context={})
    session._socket = socket
    session.send_audio(np.full((1024, 1), 0.25, dtype=np.float32))
    payload = session._send_queue.get_nowait()
    assert len(payload) == 2048
    assert np.frombuffer(payload, dtype="<i2")[0] == int(0.25 * 32767)
    assert session._encoding == "s16le"


@pytest.fixture
def stream(monkeypatch):
    monkeypatch.setenv("HUSH_TEAM_TOKEN", "gemini-contract-token")
    monkeypatch.setattr(api_server, "_history_enabled", True)
    monkeypatch.setattr(api_server._history, "init_db", lambda: None)
    saved = []
    monkeypatch.setattr(api_server._history, "save_entry", lambda **kw: saved.append(kw) or 11)
    monkeypatch.setattr(api_server._history, "get_entry", lambda _id: {"id": _id})
    return {"headers": {"Authorization": "Bearer gemini-contract-token", "Host": "test"}, "saved": saved}


def _start(websocket, encoding="s16le", level="light"):
    websocket.send_json({"type": "start", "client_id": "gemini-test", "sample_rate": 16000,
                         "channels": 1, "encoding": encoding, "cleanup_level": level})
    assert websocket.receive_json()["type"] == "standby_ready"
    assert websocket.receive_json()["type"] == "session_started"


def _until(websocket, kind):
    events = []
    while True:
        event = websocket.receive_json()
        events.append(event)
        if event["type"] in {kind, "error"}:
            return event, events


def test_whisper_backend_accepts_s16le_and_decodes_float32(stream, monkeypatch):
    monkeypatch.delenv("HUSH_ASR_BACKEND", raising=False)
    decoded = []
    monkeypatch.setattr(api_server, "_transcribe_web_audio", lambda audio: decoded.append(audio) or "hello")
    monkeypatch.setattr(api_server, "_clean_cloud_transcript", lambda raw, *args: "Hello.")
    audio = np.full(4000, 0.5, dtype=np.float32)
    with TestClient(api_server.app, base_url="http://test") as client:
        with client.websocket_connect("/ws/transcribe", headers=stream["headers"]) as websocket:
            _start(websocket)
            websocket.send_bytes(to_pcm16(audio))
            websocket.send_json({"type": "end_of_audio"})
            final, _ = _until(websocket, "final_transcript")
    assert final["text"] == "Hello."
    assert decoded[-1].dtype == np.float32 and decoded[-1].size == 4000
    assert np.allclose(decoded[-1], 0.5, atol=1e-4)


def test_s16le_rejects_odd_byte_chunks(stream, monkeypatch):
    monkeypatch.delenv("HUSH_ASR_BACKEND", raising=False)
    with TestClient(api_server.app, base_url="http://test") as client:
        with client.websocket_connect("/ws/transcribe", headers=stream["headers"]) as websocket:
            _start(websocket)
            websocket.send_bytes(b"\x00\x01\x02")
            error = websocket.receive_json()
    assert error["type"] == "error" and "s16le" in error["message"]


# ── cleaner timeout ───────────────────────────────────────────────────── #

def test_cleaner_hard_timeout_returns_stage_one_text(monkeypatch):
    raw = "so we should move the launch to tuesday and tell the design partners today"
    monkeypatch.setattr(cleaner, "_call_gemini", lambda *a, **k: time.sleep(2) or "late")
    started = time.monotonic()
    text, status = cleaner.clean_transcript_with_status(raw, level="high", provider="gemini", timeout_s=0.1)
    assert (text, status) == (raw, "timeout")
    assert time.monotonic() - started < 0.5


def test_cleaner_async_timeout_and_gemini_success(monkeypatch):
    raw = "um so we should move the launch to tuesday please"
    monkeypatch.setattr(cleaner, "_call_gemini", lambda *a, **k: "Move the launch to Tuesday.")
    assert asyncio.run(cleaner.clean_transcript_async(raw, level="high", provider="gemini")) == (
        "Move the launch to Tuesday.", "cleaned")
    monkeypatch.setattr(cleaner, "_call_gemini", lambda *a, **k: time.sleep(1) or "late")
    started = time.monotonic()
    assert asyncio.run(cleaner.clean_transcript_async(raw, timeout_s=0.1, level="high", provider="gemini")) == (
        raw, "timeout")
    assert time.monotonic() - started < 0.6


def test_cleaner_provider_failure_falls_back_without_waiting(monkeypatch):
    raw = "please move the launch to tuesday and notify everyone"

    def boom(*args, **kwargs):
        raise RuntimeError("quota")

    monkeypatch.setattr(cleaner, "_call_gemini", boom)
    assert cleaner.clean_transcript_with_status(raw, level="high", provider="gemini") == (raw, "failed")


def test_cleanup_timeout_is_configurable(monkeypatch):
    assert cloud_asr_settings().cleanup_timeout_seconds == 2.5
    monkeypatch.setenv("HUSH_CLEANUP_TIMEOUT_SECONDS", "0.8")
    assert cloud_asr_settings().cleanup_timeout_seconds == 0.8


# ── Gemini session: silence guard and back-to-back turns ──────────────── #

def test_tap_under_300ms_returns_empty_without_activity_end():
    client = FakeLiveClient(["should not appear"])

    async def scenario():
        transcriber = _transcriber(client)
        result, _ = await _run_turn(transcriber, _speech(0.2))
        await asyncio.sleep(0.01)
        return result

    result = asyncio.run(scenario())
    assert (result.text, result.status) == ("", "too_short")
    assert all("activity_end" not in s.calls for s in client.sessions)


def test_silence_finishes_on_activity_end_ack():
    client = FakeLiveClient([""])

    async def scenario():
        transcriber = _transcriber(client)
        noise = (np.random.default_rng(1).standard_normal(32000) * 0.01).astype(np.float32)
        started = time.monotonic()
        result, interims = await _run_turn(transcriber, noise)
        return result, interims, time.monotonic() - started

    result, interims, elapsed = asyncio.run(scenario())
    assert (result.text, result.status, interims) == ("", "ok", [])
    assert elapsed < 1.0, "silence must not wait for the final-result timeout"


def test_digital_silence_skips_gemini():
    client = FakeLiveClient(["ghost"])
    result, _ = asyncio.run(_run_turn(_transcriber(client), np.zeros(32000, dtype=np.float32)))
    assert (result.text, result.status) == ("", "silent")


def test_back_to_back_sessions_use_separate_connections():
    client = FakeLiveClient(["Open the terminal.", "Save the file.", "Run the build."], connect_delay=0.02)

    async def scenario():
        transcriber = _transcriber(client, prewarm=True)
        await transcriber.prewarm("SMART")
        first = await _run_turn(transcriber, _speech(0.8))
        second, third = await asyncio.gather(_run_turn(transcriber, _speech(0.8)), _run_turn(transcriber, _speech(0.8)))
        await transcriber.close()
        return first, second, third

    first, second, third = asyncio.run(scenario())
    texts = [first[0].text, second[0].text, third[0].text]
    assert sorted(texts) == sorted(["Open the terminal.", "Save the file.", "Run the build."])
    assert first[0].timings["prewarmed"] is True
    assert first[1][-1] == "Open the terminal."
    assert len({id(s) for s in client.sessions}) == len(client.sessions) >= 3


def test_idle_closed_pooled_connection_is_replaced_and_turn_replayed():
    client = FakeLiveClient(["", "Send the report."])

    async def scenario():
        transcriber = _transcriber(client)
        transcriber._pool["SMART"] = asyncio.create_task(transcriber._connect("SMART"))
        await asyncio.sleep(0.01)
        dead = client.sessions[0]

        async def closed(**kwargs):
            raise ConnectionError("1008 session idle timeout reached")

        dead.send_realtime_input = closed
        result, _ = await _run_turn(transcriber, _speech(1.0))
        await transcriber.close()
        return result

    result = asyncio.run(scenario())
    assert (result.text, result.status) == ("Send the report.", "ok")
    assert result.timings["reconnected"] == "ConnectionError"
    assert client.sessions[1].audio_bytes == 32000, "the whole turn is replayed on the new connection"


def test_audio_sent_before_connection_is_flushed_in_order():
    client = FakeLiveClient(["Send it now."], connect_delay=0.1)
    result, _ = asyncio.run(_run_turn(_transcriber(client), _speech(1.0)))
    session = client.sessions[0]
    assert result.text == "Send it now."
    assert session.calls[0] == "activity_start" and session.calls[-1] == "activity_end"
    assert session.audio_bytes == 32000


# ── cleanup tiers ─────────────────────────────────────────────────────── #

def test_tier_aliases_and_defaults():
    assert normalize_cleanup_level("off") == "none"
    assert normalize_cleanup_level("LOW") == "light"
    assert cloud_asr_settings().backend == "whisper", "Whisper stays the default for rollback"


def test_tiers_off_low_bypass_and_medium_uses_rules(monkeypatch):
    monkeypatch.setattr(api_server, "load_snippets", lambda: {})
    monkeypatch.setattr(api_server, "clean_transcript_with_status", lambda *a, **k: pytest.fail("LLM called"))
    raw = "Um, the the report is ready."
    assert api_server._tiered_cloud_cleanup(raw, "none", None) == (raw, "bypass")
    assert api_server._tiered_cloud_cleanup(raw, "light", None) == (raw, "bypass")
    started = time.perf_counter()
    text, status = api_server._tiered_cloud_cleanup(
        "My priorities. First, finish the docs. Second, review the PR.", "medium", None)
    assert (time.perf_counter() - started) < 0.005
    assert status == "rules" and text == "My priorities:\n1. Finish the docs.\n2. Review the PR."
    assert rule_cleanup(raw) == "The report is ready."


def test_medium_rules_keep_lists_gemini_already_structured():
    smart = "My priorities for today:\n1. Finish the API docs\n2. Um, review the the PR\n- ship it"
    assert rule_cleanup(smart) == "My priorities for today:\n1. Finish the API docs\n2. Review the PR\n- Ship it"


def test_tier_high_uses_gemini_with_timeout_fallback(monkeypatch):
    monkeypatch.setattr(api_server, "load_snippets", lambda: {})
    monkeypatch.setenv("HUSH_CLEANUP_PROVIDER", "gemini")
    monkeypatch.setenv("HUSH_CLEANUP_TIMEOUT_SECONDS", "0.1")
    calls = []
    monkeypatch.setattr(cleaner, "_call_gemini", lambda raw, prompt, model, *a: calls.append(model) or time.sleep(1))
    raw = "We should move the launch to Tuesday because of the review."
    assert api_server._tiered_cloud_cleanup(raw, "high", None) == (raw, "timeout")
    assert calls == ["gemini-3.5-flash-lite"]
    assert api_server._tiered_cloud_cleanup("Send it now.", "high", None)[1] == "short_bypass"


@pytest.mark.parametrize("level,mode,expected", [
    ("off", "VERBATIM", "Um, send the report."),
    ("low", "SMART", "Um, send the report."),
    ("medium", "SMART", "Send the report."),
    ("high", "SMART", "Report sent."),
])
def test_gemini_backend_end_to_end_per_tier(stream, monkeypatch, level, mode, expected):
    monkeypatch.setenv("HUSH_ASR_BACKEND", "gemini-live")
    monkeypatch.setenv("HUSH_LATENCY_METRICS", "1")
    monkeypatch.setattr(api_server, "load_snippets", lambda: {})
    monkeypatch.setattr(api_server, "_transcribe_web_audio", lambda audio: pytest.fail("Whisper must not run"))
    monkeypatch.setattr(api_server, "clean_transcript_with_status", lambda raw, **k: ("Report sent.", "cleaned"))
    client = FakeLiveClient(["Um, send the report."])
    monkeypatch.setattr(api_server, "_gemini_transcriber", _transcriber(client))
    with TestClient(api_server.app, base_url="http://test") as http:
        with http.websocket_connect("/ws/transcribe", headers=stream["headers"]) as websocket:
            _start(websocket, level=level)
            for offset in range(0, 16000, 1024):
                websocket.send_bytes(to_pcm16(_speech(1.0)[offset:offset + 1024]))
            websocket.send_json({"type": "end_of_audio"})
            final, events = _until(websocket, "final_transcript")
            saved = websocket.receive_json()
    assert final["text"] == expected and final["raw"] == "Um, send the report."
    assert final["history_status"] == "pending" and final["history_id"] is None
    assert final["timings"]["asr_backend"] == "gemini-live"
    assert [e["text"] for e in events if e["type"] == "partial_transcript"][0] == "Um,"
    assert saved == {**saved, "type": "history_saved", "history_id": 11, "history_status": "saved"}
    assert client.configs[0].input_audio_transcription.mode.value == mode
    assert stream["saved"][0]["clean"] == expected


def test_gemini_error_falls_back_to_whisper(stream, monkeypatch):
    monkeypatch.setenv("HUSH_ASR_BACKEND", "gemini-live")
    monkeypatch.setattr(api_server, "load_snippets", lambda: {})
    whisper = []
    monkeypatch.setattr(api_server, "_transcribe_web_audio", lambda audio: whisper.append(audio) or "fallback text")

    class Broken(FakeLiveClient):
        def _connect(self, model, config):
            raise ConnectionError("Live API unavailable")

    monkeypatch.setattr(api_server, "_gemini_transcriber", _transcriber(Broken([])))
    with TestClient(api_server.app, base_url="http://test") as http:
        with http.websocket_connect("/ws/transcribe", headers=stream["headers"]) as websocket:
            _start(websocket, encoding="float32le")
            websocket.send_bytes(_speech(1.0).tobytes())
            websocket.send_json({"type": "end_of_audio"})
            final, _ = _until(websocket, "final_transcript")
    assert final["raw"] == "fallback text"
    assert whisper[0].dtype == np.float32 and whisper[0].size == 16000


def test_pause_closed_connection_replays_audio_after_interim_without_duplicate_words():
    client = FakeLiveClient(['long context', 'Long context, then continue speaking.'])

    async def scenario():
        transcriber = _transcriber(client)
        previews = []
        turn = transcriber.start('VERBATIM', previews.append)
        turn.accept_chunk(to_pcm16(_speech(1)))
        for _ in range(100):
            if previews:
                break
            await asyncio.sleep(0.001)
        assert previews, 'Speech before the pause must be recognized first'
        dead = client.sessions[0]

        async def closed(**kwargs):
            raise ConnectionError('session closed during a pause')

        dead.send_realtime_input = closed
        turn.accept_chunk(to_pcm16(np.zeros(16000, dtype=np.float32)))
        turn.accept_chunk(to_pcm16(_speech(1)))
        result = await turn.finalize()
        await transcriber.close()
        return result

    result = asyncio.run(scenario())
    assert result.status == 'ok'
    assert result.text == 'Long context, then continue speaking.'
    assert client.sessions[1].audio_bytes == 96000


def test_gemini_partial_failure_redecodes_whole_recording(stream, monkeypatch):
    from voiceflow.core.transcriber import GeminiLiveResult
    monkeypatch.setenv('HUSH_ASR_BACKEND', 'gemini-live')
    monkeypatch.setattr(api_server, 'load_snippets', lambda: {})

    class Interrupted:
        def accept_chunk(self, chunk):
            pass

        async def finalize(self):
            return GeminiLiveResult('long context', 'error', {}, 'connection closed')

        async def close(self):
            pass

    fake = SimpleNamespace(start=lambda *args: Interrupted(), maintain=lambda *args: asyncio.sleep(1000),
                           close=lambda: asyncio.sleep(0))
    monkeypatch.setattr(api_server, '_gemini_transcriber', fake)
    monkeypatch.setattr(api_server, '_transcribe_web_audio', lambda _: 'long context then more words')
    with TestClient(api_server.app, base_url='http://test') as http:
        with http.websocket_connect('/ws/transcribe', headers=stream['headers']) as socket:
            _start(socket)
            socket.send_bytes(to_pcm16(_speech(1)))
            socket.send_json({'type': 'end_of_audio'})
            final, _ = _until(socket, 'final_transcript')
    assert final['text'] == 'long context then more words'


class ScriptedLiveClient(FakeLiveClient):
    """Plays a fixed interim while audio streams, then the scripted finals on release."""

    def __init__(self, interim, finals):
        super().__init__([])
        self.interim, self.finals = interim, finals

    def _connect(self, model, config):
        client = self

        class Session(FakeLiveSession):
            async def send_realtime_input(self, **kwargs):
                kind = next(iter(kwargs))
                if kind == "audio" and not self.audio_bytes:
                    self.inbox.put_nowait(_message(interim=client.interim))
                if kind == "audio":
                    self.audio_bytes += len(kwargs["audio"].data)
                elif kind == "activity_end":
                    for text in client.finals:
                        self.inbox.put_nowait(_message(final=text))
                    self.inbox.put_nowait(_message(complete=True))
                    self.inbox.put_nowait(_message(activity="ACTIVITY_END"))

        class Manager:
            async def __aenter__(self):
                session = Session("", client)
                client.sessions.append(session)
                return session

            async def __aexit__(self, *args):
                return False

        return Manager()


PAUSE_INTERIM = "This is long context." + " " * 80 + "After that pause, keep the words I already said"


def _scripted_turn(finals, mode="SMART"):
    client = ScriptedLiveClient(PAUSE_INTERIM, finals)
    transcriber = _transcriber(client)
    transcriber.LATE_FINAL_GRACE_S = 0.05

    async def scenario():
        previews = []
        turn = transcriber.start(mode, previews.append)
        turn.accept_chunk(to_pcm16(_speech(1)))
        for _ in range(100):
            if previews:
                break
            await asyncio.sleep(0.001)
        result = await turn.finalize()
        await transcriber.close()
        return result, previews

    return asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["SMART", "VERBATIM"])
def test_first_segment_final_after_pause_keeps_later_words(mode):
    result, previews = _scripted_turn(["This is long context."], mode)
    assert result.text == "This is long context. After that pause, keep the words I already said"
    assert result.status == "incomplete"
    assert all("  " not in preview for preview in previews)


def test_segment_finals_after_pause_are_joined_in_smart_mode():
    result, _ = _scripted_turn(["This is long context.", "After that pause, keep the words I already said."])
    assert result.text == "This is long context. After that pause, keep the words I already said."
    assert result.status == "ok"


def test_smart_full_turn_rewrite_replaces_earlier_segment():
    result, _ = _scripted_turn(["This is long context.", "This is long context, after that pause keep the words I already said."])
    assert result.text == "This is long context, after that pause keep the words I already said."
    assert result.status == "ok"


def test_incomplete_gemini_turn_uses_longer_full_recording_decode(stream, monkeypatch):
    from voiceflow.core.transcriber import GeminiLiveResult
    monkeypatch.setenv("HUSH_ASR_BACKEND", "gemini-live")
    monkeypatch.setenv("HUSH_LATENCY_METRICS", "1")
    monkeypatch.setattr(api_server, "load_snippets", lambda: {})

    class Incomplete:
        def accept_chunk(self, chunk):
            pass

        async def finalize(self):
            return GeminiLiveResult("long context after that", "incomplete", {})

        async def close(self):
            pass

    fake = SimpleNamespace(start=lambda *args: Incomplete(), maintain=lambda *args: asyncio.sleep(1000),
                           close=lambda: asyncio.sleep(0))
    monkeypatch.setattr(api_server, "_gemini_transcriber", fake)
    monkeypatch.setattr(api_server, "_transcribe_web_audio", lambda _: "long context after that pause continue recording")
    with TestClient(api_server.app, base_url="http://test") as http:
        with http.websocket_connect("/ws/transcribe", headers=stream["headers"]) as socket:
            _start(socket, level="off")
            socket.send_bytes(to_pcm16(_speech(1)))
            socket.send_json({"type": "end_of_audio"})
            final, _ = _until(socket, "final_transcript")
    assert final["raw"] == "long context after that pause continue recording"
    assert final["timings"]["asr_status"] == "incomplete"
