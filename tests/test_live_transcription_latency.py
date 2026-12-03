"""Streaming contract regressions: receive audio continuously and finish promptly."""
import threading
import time
import sqlite3
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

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
