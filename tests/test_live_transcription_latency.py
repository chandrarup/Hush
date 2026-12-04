"""Streaming contract regressions: receive audio continuously and finish promptly."""
import threading
import time
import sqlite3
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from voiceflow.web import api_server


@pytest.fixture
def stream(monkeypatch):
    monkeypatch.setenv('HUSH_TEAM_TOKEN', 'latency-contract-token')
    monkeypatch.setattr(api_server, '_history_enabled', True)
    monkeypatch.setattr(api_server._history, 'init_db', lambda: None)
    monkeypatch.setattr(api_server._history, 'save_entry', lambda **kw: 7)
    monkeypatch.setattr(api_server._history, 'get_entry', lambda _id: {'id': 7, 'clean': 'Hello.'})
    monkeypatch.setattr(api_server, '_clean_cloud_transcript', lambda raw, *args: 'Hello.')
    return {'Authorization': 'Bearer latency-contract-token', 'Host': 'test'}


def start(websocket):
    websocket.send_json({'type': 'start', 'client_id': 'latency-test', 'sample_rate': 16000,
                         'channels': 1, 'encoding': 'float32le', 'cleanup_level': 'light'})
    assert websocket.receive_json()['type'] == 'standby_ready'
    assert websocket.receive_json()['type'] == 'session_started'


def test_audio_end_is_received_while_a_partial_decode_is_running(stream, monkeypatch):
    decoding = threading.Event()
    release = threading.Event()
    sizes = []

    def decode(audio):
        sizes.append(audio.size)
        if len(sizes) == 1:
            decoding.set()
            release.wait(4)
        return 'hello'

    monkeypatch.setattr(api_server, '_transcribe_web_audio', decode)
    with TestClient(api_server.app, base_url='http://test') as client:
        with client.websocket_connect('/ws/transcribe', headers=stream) as websocket:
            start(websocket)
            websocket.send_bytes(np.ones(16000, dtype='<f4').tobytes())
            try:
                assert decoding.wait(2)
                websocket.send_bytes(np.ones(8000, dtype='<f4').tobytes())
                websocket.send_json({'type': 'end_of_audio'})
                deadline = time.monotonic() + 0.7
                status = ''
                while time.monotonic() < deadline:
                    status = client.get('/status', headers=stream).json()['status']
                    if status == 'processing':
                        break
                    time.sleep(.01)
                assert status == 'processing', 'Audio intake must not wait for a partial decode'
            finally:
                release.set()
            while websocket.receive_json()['type'] != 'final_transcript':
                pass
    assert sizes[-1] == 24000, 'The final decode must include audio received during the preview'


def test_release_reuses_preview_when_it_covers_all_received_audio(stream, monkeypatch):
    sizes = []

    def decode(audio):
        sizes.append(audio.size)
        return 'hello'

    monkeypatch.setattr(api_server, '_transcribe_web_audio', decode)
    with TestClient(api_server.app, base_url='http://test') as client:
        with client.websocket_connect('/ws/transcribe', headers=stream) as websocket:
            start(websocket)
            websocket.send_bytes(np.ones(16000, dtype='<f4').tobytes())
            assert websocket.receive_json()['type'] == 'partial_transcript'
            websocket.send_json({'type': 'end_of_audio'})
            final = websocket.receive_json()
    assert final['text'] == 'Hello.'
    assert sizes == [16000], 'Releasing an unchanged recording should not decode it twice'


def test_opt_in_segment_metadata_survives_finalization(stream, monkeypatch):
    monkeypatch.setenv('HUSH_SEGMENT_PREVIEW', '1')
    monkeypatch.setenv('HUSH_LATENCY_METRICS', '1')
    monkeypatch.setattr(api_server, '_transcribe_web_audio', lambda _: 'Send this report to Alice tomorrow')
    with TestClient(api_server.app, base_url='http://test') as client:
        with client.websocket_connect('/ws/transcribe', headers=stream) as websocket:
            start(websocket)
            websocket.send_bytes(np.ones(16000, dtype='<f4').tobytes())
            preview = websocket.receive_json()
            assert preview['revision'] == 1
            assert preview['stable_text'] == ''
            assert preview['provisional_text'] == 'Send this report to Alice tomorrow'
            assert preview['is_final'] is False
            websocket.send_json({'type': 'end_of_audio'})
            final = websocket.receive_json()
            assert final['revision'] > preview['revision']
            assert final['is_final'] is True
            assert final['timings']['cleanup_ms'] >= 0
            assert final['history_id'] == 7


def test_text_ready_arrives_while_history_write_is_blocked(stream, monkeypatch):
    saving = threading.Event()
    release = threading.Event()

    def save(**_):
        saving.set()
        if not release.wait(3):
            raise sqlite3.OperationalError('test did not release save')
        return 7

    monkeypatch.setenv('HUSH_EARLY_TRANSCRIPT', '1')
    monkeypatch.setenv('HUSH_LATENCY_METRICS', '1')
    monkeypatch.setattr(api_server, '_transcribe_web_audio', lambda _: 'hello')
    monkeypatch.setattr(api_server._history, 'save_entry', save)
    with TestClient(api_server.app, base_url='http://test') as client:
        with client.websocket_connect('/ws/transcribe', headers=stream) as websocket:
            start(websocket)
            websocket.send_bytes(np.ones(16000, dtype='<f4').tobytes())
            assert websocket.receive_json()['type'] == 'partial_transcript'
            websocket.send_json({'type': 'end_of_audio'})
            try:
                assert saving.wait(2)
                ready = websocket.receive_json()
                assert ready['type'] == 'transcript_ready'
                assert ready['text'] == 'Hello.'
                assert 'history_id' not in ready
            finally:
                release.set()
            final = websocket.receive_json()
    assert final['type'] == 'final_transcript'
    assert final['session_id'] == ready['session_id']
    assert final['history_id'] == 7
    assert final['history_status'] == 'saved'
    assert final['timings']['release_to_delivery_ms'] >= ready['timings']['release_to_text_ready_ms']


def test_save_failure_preserves_already_ready_transcript(stream, monkeypatch):
    def save(**_):
        raise sqlite3.OperationalError('test storage failure')

    monkeypatch.setenv('HUSH_EARLY_TRANSCRIPT', '1')
    monkeypatch.setattr(api_server, '_transcribe_web_audio', lambda _: 'hello')
    monkeypatch.setattr(api_server._history, 'save_entry', save)
    with TestClient(api_server.app, base_url='http://test') as client:
        with client.websocket_connect('/ws/transcribe', headers=stream) as websocket:
            start(websocket)
            websocket.send_bytes(np.ones(16000, dtype='<f4').tobytes())
            assert websocket.receive_json()['type'] == 'partial_transcript'
            websocket.send_json({'type': 'end_of_audio'})
            ready = websocket.receive_json()
            final = websocket.receive_json()
    assert ready['type'] == 'transcript_ready'
    assert final['type'] == 'final_transcript'
    assert final['text'] == ready['text']
    assert final['history_id'] is None
    assert final['history_status'] == 'failed'


def test_final_text_is_delivered_before_recording_archive_finishes(stream, monkeypatch):
    archive_finished = threading.Event()
    release_archive = threading.Event()

    def archive(*args):
        release_archive.wait(1.5)
        archive_finished.set()
        return {'id': '00000000-0000-0000-0000-000000000001'}

    async def resolve(*args, **kwargs):
        return ('latency-owner', int(time.time()) + 86400)

    managed = SimpleNamespace(get_settings=lambda: {'cleanup_level': 'light'},
                              verify_account_isolation=lambda: None,
                              publish_live_snapshot=lambda *args: None,
                              store_upload=archive, complete_upload=lambda *args: None)
    monkeypatch.setattr(api_server, '_account_mode', lambda: True)
    monkeypatch.setattr(api_server, '_account_preview_enabled', lambda: False)
    monkeypatch.setattr(api_server, '_resolve_account', resolve)
    monkeypatch.setattr(api_server, 'get_managed_state', lambda: managed)
    monkeypatch.setattr(api_server, '_transcribe_web_audio', lambda audio: 'hello')
    with TestClient(api_server.app, base_url='http://test') as client:
        with client.websocket_connect('/ws/transcribe', headers=stream) as websocket:
            try:
                start(websocket)
                websocket.send_bytes(np.ones(16000, dtype='<f4').tobytes())
                assert websocket.receive_json()['type'] == 'partial_transcript'
                websocket.send_json({'type': 'end_of_audio'})
                final = websocket.receive_json()
                assert final['text'] == 'Hello.'
                assert not archive_finished.is_set(), 'Archiving must not delay delivery of final text'
                assert client.get('/status', headers=stream).json()['status'] == 'idle'
            finally:
                release_archive.set()


def test_cancelling_preview_sessions_does_not_exhaust_recording_capacity(stream, monkeypatch):
    decoding = threading.Event()
    release = threading.Event()

    def decode(audio):
        decoding.set()
        release.wait(2)
        return 'hello'

    monkeypatch.setattr(api_server, '_transcribe_web_audio', decode)
    with TestClient(api_server.app, base_url='http://test') as client:
        for _ in range(2):
            decoding.clear()
            release.clear()
            try:
                with client.websocket_connect('/ws/transcribe', headers=stream) as websocket:
                    start(websocket)
                    websocket.send_bytes(np.ones(16000, dtype='<f4').tobytes())
                    assert decoding.wait(1)
            finally:
                release.set()
        with client.websocket_connect('/ws/transcribe', headers=stream) as websocket:
            start(websocket)
            websocket.send_bytes(np.ones(4000, dtype='<f4').tobytes())
            websocket.send_json({'type': 'end_of_audio'})
            while websocket.receive_json()['type'] != 'final_transcript':
                pass


def test_long_pause_does_not_end_recording_at_sixty_seconds(stream, monkeypatch):
    monkeypatch.setattr(api_server, '_transcribe_web_audio', lambda _: 'long context')
    monkeypatch.setattr(api_server, '_clean_cloud_transcript', lambda raw, *args: raw)
    with TestClient(api_server.app, base_url='http://test') as client:
        with client.websocket_connect('/ws/transcribe', headers=stream) as socket:
            start(socket)
            socket.send_bytes(np.ones(16000, dtype='<f4').tobytes())
            assert socket.receive_json()['type'] == 'partial_transcript'
            for _ in range(65):
                socket.send_bytes(np.zeros(16000, dtype='<f4').tobytes())
            socket.send_json({'type': 'end_of_audio'})
            while True:
                event = socket.receive_json()
                assert event['type'] != 'error', event
                if event['type'] == 'final_transcript':
                    break
    assert event['text'] == 'long context'


@pytest.mark.parametrize('failure', ['final_decode', 'empty_decode', 'cleanup', 'history'])
def test_processing_failure_returns_recognized_words(stream, monkeypatch, failure):
    def decode(audio):
        if audio.size > 16000 and failure in {'final_decode', 'empty_decode'}:
            if failure == 'empty_decode':
                return ''
            raise RuntimeError('decoder stopped')
        return 'long context'

    def clean(raw, *args):
        if failure == 'cleanup':
            raise RuntimeError('cleanup stopped')
        return raw

    def save(**kwargs):
        if failure == 'history':
            raise sqlite3.OperationalError('storage unavailable')
        return 7

    monkeypatch.setattr(api_server, '_transcribe_web_audio', decode)
    monkeypatch.setattr(api_server, '_clean_cloud_transcript', clean)
    monkeypatch.setattr(api_server._history, 'save_entry', save)
    with TestClient(api_server.app, base_url='http://test') as client:
        with client.websocket_connect('/ws/transcribe', headers=stream) as socket:
            start(socket)
            socket.send_bytes(np.ones(16000, dtype='<f4').tobytes())
            assert socket.receive_json()['text'] == 'long context'
            socket.send_bytes(np.zeros(8000, dtype='<f4').tobytes())
            socket.send_json({'type': 'end_of_audio'})
            while True:
                event = socket.receive_json()
                assert event['type'] != 'error', event
                if event['type'] == 'final_transcript':
                    break
    assert event['text'] == 'long context'
    if failure == 'history':
        assert event['history_status'] == 'failed'


def test_live_duration_boundary_finishes_with_text_instead_of_error(stream, monkeypatch):
    monkeypatch.setattr(api_server, '_CLOUD_MAX_AUDIO_SAMPLES', 20000)
    decoded = []
    monkeypatch.setattr(api_server, '_transcribe_web_audio', lambda audio: decoded.append(audio.size) or 'long context')
    monkeypatch.setattr(api_server, '_clean_cloud_transcript', lambda raw, *args: raw)
    with TestClient(api_server.app, base_url='http://test') as client:
        with client.websocket_connect('/ws/transcribe', headers=stream) as socket:
            start(socket)
            socket.send_bytes(np.ones(16000, dtype='<f4').tobytes())
            assert socket.receive_json()['type'] == 'partial_transcript'
            socket.send_bytes(np.zeros(8000, dtype='<f4').tobytes())
            final = socket.receive_json()
    assert final['type'] == 'final_transcript' and final['text'] == 'long context'
    assert decoded[-1] == 20000


def test_disconnected_socket_still_delivers_transcript_to_account_dashboard(stream, monkeypatch):
    snapshots = []
    finished = threading.Event()

    async def resolve(*args, **kwargs):
        return ('pause-owner', int(time.time()) + 86400)

    def publish(session_id, event):
        snapshots.append(event)
        if event['type'] == 'final_transcript':
            finished.set()

    managed = SimpleNamespace(get_settings=lambda: {'cleanup_level': 'light'},
                              verify_account_isolation=lambda: None,
                              publish_live_snapshot=publish,
                              store_upload=lambda *args: {'id': '00000000-0000-0000-0000-000000000001'},
                              complete_upload=lambda *args: None)
    monkeypatch.setattr(api_server, '_account_mode', lambda: True)
    monkeypatch.setattr(api_server, '_account_preview_enabled', lambda: False)
    monkeypatch.setattr(api_server, '_resolve_account', resolve)
    monkeypatch.setattr(api_server, 'get_managed_state', lambda: managed)
    monkeypatch.setattr(api_server, '_transcribe_web_audio', lambda _: 'long context')
    monkeypatch.setattr(api_server, '_clean_cloud_transcript', lambda raw, *args: raw)
    with TestClient(api_server.app, base_url='http://test') as client:
        with client.websocket_connect('/ws/transcribe', headers=stream) as socket:
            start(socket)
            socket.send_bytes(np.ones(16000, dtype='<f4').tobytes())
            assert socket.receive_json()['type'] == 'partial_transcript'
            socket.send({'type': 'websocket.disconnect', 'code': 1006})
            assert finished.wait(2), 'Dashboard must receive a final result after socket interruption'
    final = next(event for event in snapshots if event['type'] == 'final_transcript')
    assert final['text'] == 'long context' and final['history_id'] == 7
    assert not any(event['type'] == 'session_error' for event in snapshots)


def test_account_standby_is_checked_again_when_it_starts_after_waiting(stream, monkeypatch):
    """A connection opened ahead of the key press must still satisfy the sign-in
    rule (valid session, same owner, 150 s left) when the recording starts."""
    session = {'identity': ('standby-owner', int(time.time()) + 86400)}

    async def resolve(*args, **kwargs):
        return session['identity']

    managed = SimpleNamespace(get_settings=lambda: {'cleanup_level': 'light'},
                              verify_account_isolation=lambda: None,
                              publish_live_snapshot=lambda *args: None)
    monkeypatch.setattr(api_server, '_account_mode', lambda: True)
    monkeypatch.setattr(api_server, '_account_preview_enabled', lambda: False)
    monkeypatch.setattr(api_server, '_resolve_account', resolve)
    monkeypatch.setattr(api_server, 'get_managed_state', lambda: managed)
    message = {'type': 'start', 'client_id': 'latency-test', 'sample_rate': 16000,
               'channels': 1, 'encoding': 'float32le', 'cleanup_level': 'light'}

    def slots_free():
        taken = [api_server._cloud_work_slots.acquire(blocking=False) for _ in range(2)]
        for held in taken:
            if held:
                api_server._cloud_work_slots.release()
        return all(taken)

    with TestClient(api_server.app, base_url='http://test') as client:
        with client.websocket_connect('/ws/transcribe', headers=stream) as valid, \
                client.websocket_connect('/ws/transcribe', headers=stream) as expiring, \
                client.websocket_connect('/ws/transcribe', headers=stream) as other_owner:
            for socket in (valid, expiring, other_owner):
                assert socket.receive_json()['type'] == 'standby_ready'
            time.sleep(2.1)  # Longer than the 2 s the server trusts the first check for.
            assert slots_free()

            valid.send_json(message)
            assert valid.receive_json()['type'] == 'session_started'

            session['identity'] = ('standby-owner', int(time.time()) + 100)
            expiring.send_json(message)
            with pytest.raises(WebSocketDisconnect) as closed:
                expiring.receive_json()
            assert closed.value.code == 1008

            session['identity'] = ('someone-else', int(time.time()) + 86400)
            other_owner.send_json(message)
            with pytest.raises(WebSocketDisconnect) as closed:
                other_owner.receive_json()
            assert closed.value.code == 1008
    assert slots_free()
