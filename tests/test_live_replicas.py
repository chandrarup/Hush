"""Opt-in API integration against disposable PostgreSQL, with two app instances.

HUSH_TEST_POSTGRES_URL=postgresql+pg8000://postgres@127.0.0.1:57409/postgres uv run pytest tests/test_live_replicas.py
The admin URL must point to a disposable local test database. No cloud access.
"""
import importlib.util
import json
import os
from pathlib import Path
import socket
import secrets
import threading
import time
import uuid

import numpy as np
import pytest
import requests
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
import uvicorn
from websockets.sync.client import connect

from voiceflow.cloud.account_sessions import desktop_challenge
from voiceflow.cloud.managed_state import ManagedState, account_owner


@pytest.fixture
def replicas(monkeypatch):
    configured = os.getenv('HUSH_TEST_POSTGRES_URL')
    if not configured:
        pytest.skip('Set HUSH_TEST_POSTGRES_URL to run the two-replica PostgreSQL API check')
    url = make_url(configured)
    if url.host not in {'127.0.0.1', 'localhost'}:
        pytest.fail('This integration fixture only accepts a disposable loopback database')
    name = 'hush_verify_' + uuid.uuid4().hex[:12]
    admin = create_engine(url)
    engine = None
    servers = []
    with admin.begin() as connection:
        connection.exec_driver_sql(f'CREATE ROLE {name} LOGIN NOSUPERUSER NOBYPASSRLS')
        connection.exec_driver_sql(f'CREATE SCHEMA {name} AUTHORIZATION {name}')
    try:
        engine = create_engine(url.set(username=name, password=None), pool_size=6)

        @event.listens_for(engine, 'connect')
        def use_schema(connection, _record):
            with connection.cursor() as cursor:
                cursor.execute(f'SET search_path TO {name}')
            connection.commit()

        for key, value in {'HUSH_SERVER_MODE':'cloud', 'HUSH_ACCOUNT_MODE':'1',
                           'GOOGLE_CLOUD_PROJECT':'local-verification', 'HUSH_CLOUD_SQL_INSTANCE':'unused',
                           'HUSH_UPLOAD_BUCKET':'unused', 'HUSH_IDENTITY_API_KEY':'unused-local-test'}.items():
            monkeypatch.setenv(key, value)
        store = ManagedState()
        store._engine = engine
        store._team_token = "unused-local-legacy-token"

        store.apply_migrations()
        store.verify_account_isolation()
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO hush_account_invites VALUES ('alice'), ('bob')"))
        tokens = {}
        sessions = store.account_sessions()
        for owner in ('alice', 'bob'):
            browser = sessions.issue(owner)
            verifier = secrets.token_urlsafe(32)
            code = sessions.authorize_desktop(browser, desktop_challenge(verifier))
            tokens[owner] = sessions.exchange_desktop(code, verifier)[0]
        # Storage is outside this API seam; the real RLS database and session resolver remain in use.
        monkeypatch.setattr(store, 'store_upload', lambda *args: {'id': str(uuid.uuid4())})
        monkeypatch.setattr(store, 'complete_upload', lambda *args: None)
        monkeypatch.setattr(store, 'close', lambda: None)
        from voiceflow.core import history
        monkeypatch.setattr(history, '_managed_store', lambda: store)

        for index in range(2):
            spec = importlib.util.spec_from_file_location(
                f'voiceflow.web.verification_replica_{index}', Path('voiceflow/web/api_server.py'))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            monkeypatch.setattr(module, 'get_managed_state', lambda: store)
            monkeypatch.setattr(module, 'initialize_managed_state', lambda: store)
            monkeypatch.setattr(module, '_transcribe_web_audio', lambda audio: 'hello from alice')
            monkeypatch.setattr(module, '_clean_cloud_transcript', lambda raw, *args: 'Hello from Alice.')
            sock = socket.socket()
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(module.app, log_level='error'))
            thread = threading.Thread(target=server.run, kwargs={'sockets':[sock]}, daemon=True)
            thread.start()
            servers.append((server, thread, sock, port))
            deadline = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(.01)
            assert server.started
        yield [f'http://127.0.0.1:{item[3]}' for item in servers], tokens, store
    finally:
        for server, thread, sock, _port in servers:
            server.should_exit = True
            thread.join(5)
            sock.close()
        if engine is not None:
            engine.dispose()
        with admin.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS {name} CASCADE')
            connection.exec_driver_sql(f'DROP ROLE IF EXISTS {name}')
        admin.dispose()


def next_event(response, kind):
    for line in response.iter_lines(chunk_size=1):
        if line.startswith(b'data: '):
            payload = json.loads(line[6:])
            if payload['type'] == kind:
                return payload
    pytest.fail('The event stream ended before the expected event')


def test_other_replica_shows_partial_before_release_and_preserves_account_isolation(replicas):
    urls, tokens, store = replicas
    with connect(urls[0].replace('http:', 'ws:') + '/ws/transcribe',
                 additional_headers={'Authorization': 'Bearer ' + tokens['alice']}, open_timeout=3) as websocket:
        websocket.send(json.dumps({'type':'start', 'client_id':'alice-mac', 'sample_rate':16000,
                                   'channels':1, 'encoding':'float32le', 'cleanup_level':'light'}))
        assert json.loads(websocket.recv(timeout=3))['type'] == 'standby_ready'
        assert json.loads(websocket.recv(timeout=3))['type'] == 'session_started'
        websocket.send(np.ones(16000, dtype='<f4').tobytes())
        assert json.loads(websocket.recv(timeout=3))['type'] == 'partial_transcript'
        with requests.get(urls[1]+'/events', headers={'Authorization':'Bearer '+tokens['alice']},
                          stream=True, timeout=(2,3)) as response:
            assert response.status_code == 200
            assert next_event(response, 'partial_transcript')['text'] == 'hello from alice'
        scope = account_owner.set('bob')
        try:
            store.publish_live_snapshot('bob-session', {'type':'partial_transcript', 'text':'Only Bob can see this'})
        finally:
            account_owner.reset(scope)
        with requests.get(urls[1]+'/events', headers={'Authorization':'Bearer '+tokens['bob']},
                          stream=True, timeout=(2,3)) as response:
            assert next_event(response, 'partial_transcript')['text'] == 'Only Bob can see this'
        websocket.send(json.dumps({'type':'end_of_audio'}))
        assert json.loads(websocket.recv(timeout=3))['text'] == 'Hello from Alice.'
        with requests.get(urls[1]+'/events', headers={'Authorization':'Bearer '+tokens['alice']},
                          stream=True, timeout=(2,3)) as response:
            assert next_event(response, 'final_transcript')['text'] == 'Hello from Alice.'
    assert requests.get(urls[1]+'/events', timeout=2).status_code == 401


def test_revoked_session_stops_receiving_shared_previews(replicas):
    urls, tokens, store = replicas
    scope = account_owner.set('alice')
    try:
        store.publish_live_snapshot('session', {'type':'partial_transcript','text':'Before sign-out'})
        with requests.get(urls[1]+'/events', headers={'Authorization':'Bearer '+tokens['alice']},
                          stream=True, timeout=(2,3)) as response:
            lines = response.iter_lines(chunk_size=1)
            assert json.loads(next(line[6:] for line in lines if line.startswith(b'data: ')))['text'] == 'Before sign-out'
            store.account_sessions().revoke(tokens['alice'], kind='desktop')
            store.publish_live_snapshot('session', {'type':'partial_transcript','text':'After sign-out'})
            assert not any(line.startswith(b'data: ') for line in lines)
    finally:
        account_owner.reset(scope)


def test_archive_database_failure_does_not_send_a_transcription_error(replicas, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError
    from websockets.exceptions import ConnectionClosed
    urls, tokens, store = replicas

    def unavailable(*args):
        raise SQLAlchemyError('Simulated archive outage')

    monkeypatch.setattr(store, 'complete_upload', unavailable)
    with connect(urls[0].replace('http:', 'ws:') + '/ws/transcribe',
                 additional_headers={'Authorization':'Bearer '+tokens['alice']}, open_timeout=3) as websocket:
        websocket.send(json.dumps({'type':'start','client_id':'alice-mac','sample_rate':16000,
                                   'channels':1,'encoding':'float32le','cleanup_level':'light'}))
        assert json.loads(websocket.recv(timeout=3))['type'] == 'standby_ready'
        assert json.loads(websocket.recv(timeout=3))['type'] == 'session_started'
        websocket.send(np.ones(4000,dtype='<f4').tobytes())
        websocket.send(json.dumps({'type':'end_of_audio'}))
        while True:
            message = json.loads(websocket.recv(timeout=3))
            assert message['type'] != 'error'
            if message['type'] == 'final_transcript':
                assert message['text'] == 'Hello from Alice.'
                break
        try:
            extra = json.loads(websocket.recv(timeout=.25))
        except (TimeoutError, ConnectionClosed):
            extra = None
        assert extra is None, 'An archive outage cannot turn a successful final into a transcription error'


def test_relay_database_outage_preserves_same_replica_live_events(replicas):
    urls, tokens, store = replicas
    # Fault injection affects only the optional relay, not history or accounts.
    with store._engine.begin() as connection:
        connection.exec_driver_sql('ALTER TABLE hush_live_snapshots RENAME TO temporarily_unavailable_snapshots')
    try:
        with requests.get(urls[0]+'/events', headers={'Authorization':'Bearer '+tokens['alice']},
                          stream=True, timeout=(2,3)) as response:
            assert response.status_code == 200
            with connect(urls[0].replace('http:', 'ws:') + '/ws/transcribe',
                         additional_headers={'Authorization':'Bearer '+tokens['alice']}, open_timeout=3) as websocket:
                websocket.send(json.dumps({'type':'start','client_id':'alice-mac','sample_rate':16000,
                                           'channels':1,'encoding':'float32le','cleanup_level':'light'}))
                assert json.loads(websocket.recv(timeout=3))['type'] == 'standby_ready'
                assert json.loads(websocket.recv(timeout=3))['type'] == 'session_started'
                websocket.send(np.ones(16000,dtype='<f4').tobytes())
                assert json.loads(websocket.recv(timeout=3))['type'] == 'partial_transcript'
                assert next_event(response,'partial_transcript')['text'] == 'hello from alice'
                websocket.send(json.dumps({'type':'end_of_audio'}))
                assert json.loads(websocket.recv(timeout=3))['type'] == 'final_transcript'
    finally:
        with store._engine.begin() as connection:
            connection.exec_driver_sql('ALTER TABLE temporarily_unavailable_snapshots RENAME TO hush_live_snapshots')
