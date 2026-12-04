from types import SimpleNamespace
from unittest.mock import Mock
import pytest
import sys

from voiceflow.app import main as app_main


class _DeferredThread:
    def __init__(self, *, target, args=(), **_kwargs):
        self.target = target
        self.args = args
        self.started = False

    def start(self):
        self.started = True


def _install_state_spies(monkeypatch):
    tray_states = []
    events = []
    tray = SimpleNamespace(set_state=tray_states.append)
    monkeypatch.setattr(
        app_main,
        "_platform",
        SimpleNamespace(name="macOS", tray=SimpleNamespace(get_tray=lambda: tray)),
    )
    monkeypatch.setattr(app_main._api, "push_event", events.append)
    return tray_states, events


def test_release_immediately_moves_native_hud_to_processing(monkeypatch):
    tray_states, events = _install_state_spies(monkeypatch)
    recorder = SimpleNamespace(stop=lambda: None)
    session = object()
    threads = []

    def make_thread(**kwargs):
        thread = _DeferredThread(**kwargs)
        threads.append(thread)
        return thread

    monkeypatch.setattr(app_main, "_hotkey_pressed", True)
    monkeypatch.setattr(app_main, "_cloud_session", session)
    monkeypatch.setattr(app_main, "_recorder", recorder)
    monkeypatch.setattr(app_main.threading, "Thread", make_thread)

    assert app_main._stop_recording() is True

    assert app_main._hotkey_pressed is False
    assert tray_states == ["processing"]
    assert [(e['type'], e['value']) for e in events] == [('audio_level', 0.0), ('status', 'processing')]
    assert len(threads) == 1
    assert threads[0].target is app_main._finish_cloud_session
    assert threads[0].args == (session,)
    assert threads[0].started is True


def test_cloud_final_is_available_in_desktop_dashboard(monkeypatch):
    _, events = _install_state_spies(monkeypatch)
    app_main._platform.text = SimpleNamespace(inject_text=Mock())
    app_main._platform.notifications = SimpleNamespace(show_result=Mock())
    monkeypatch.setattr(app_main, "_config", {})
    monkeypatch.setattr(app_main._api, "_state", {})
    session = SimpleNamespace(
        finish=lambda: {"raw": "hi hello", "text": "Hi hello."},
        latency_metrics={"first_partial_ms": 100, "release_to_final_ms": 200},
    )
    monkeypatch.setattr(app_main, "_cloud_session", session)

    app_main._finish_cloud_session(session)

    assert {"type": "final_transcript", "text": "Hi hello."} in events
    assert app_main._api._state["last_desktop_transcript"] == "Hi hello."
    app_main._platform.text.inject_text.assert_called_once_with("Hi hello.", preferred_method="auto")


def test_stop_failure_aborts_session_and_clears_stuck_hud(monkeypatch):
    tray_states, events = _install_state_spies(monkeypatch)
    aborted = []

    def fail_to_stop():
        raise RuntimeError("input stream would not close")

    recorder = SimpleNamespace(stop=fail_to_stop)
    session = SimpleNamespace(abort=lambda: aborted.append(True))
    monkeypatch.setattr(app_main, "_hotkey_pressed", True)
    monkeypatch.setattr(app_main, "_cloud_session", session)
    monkeypatch.setattr(app_main, "_recorder", recorder)

    assert app_main._stop_recording() is True

    assert aborted == [True]
    assert app_main._cloud_session is None
    # The native HUD shows the failure briefly; the dashboard status is plain idle.
    assert tray_states == ["processing", "error"]
    assert events[-1]['type'] == 'status' and events[-1]['value'] == 'idle'
    assert events[-2]["type"] == "session_error"


def test_native_watchdog_recovers_a_missed_release(monkeypatch):
    recovered = []
    readings = iter((False, False))
    monkeypatch.setattr(app_main, "_hotkey_pressed", True)
    monkeypatch.setattr(app_main, "_recording_generation", 12)
    monkeypatch.setattr(app_main.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(app_main, "_macos_key_is_pressed", lambda _vk: next(readings))

    def stop_recording(*, expected_generation):
        recovered.append(expected_generation)
        app_main._hotkey_pressed = False

    monkeypatch.setattr(app_main, "_stop_recording", stop_recording)

    app_main._watch_for_hotkey_release(59, generation=12)

    assert recovered == [12]


def _install_press_spies(monkeypatch):
    if not app_main._PYNPUT:
        pytest.skip('Requires an available pynput keyboard backend')
    states, events = _install_state_spies(monkeypatch)
    app_main._platform.context = SimpleNamespace(get_active_context=lambda: {})
    session = Mock()
    session.start.return_value = session
    recorder = Mock(is_recording=False)
    monkeypatch.setattr(app_main, '_hotkey_pressed', False)
    monkeypatch.setattr(app_main, '_recording_starting', False)
    monkeypatch.setattr(app_main, '_cloud_session', None)
    monkeypatch.setattr(app_main, '_hotkey_target', app_main._kb.Key.ctrl_l)
    monkeypatch.setattr(app_main, '_recorder', recorder)
    monkeypatch.setattr(app_main, '_create_cloud_session', Mock(return_value=session))
    monkeypatch.setattr(app_main, '_macos_key_is_pressed', lambda _: True)
    monkeypatch.setattr(app_main, '_start_release_watchdog', lambda *_: None)
    return session, recorder, states, events


def test_sidebar_snapshot_and_live_events_match_native_hud(monkeypatch):
    states, events = _install_state_spies(monkeypatch)
    monkeypatch.setitem(app_main._api._state, 'status', 'idle')
    for state in ('recording', 'processing', 'idle'):
        app_main._set_activity_state(state)
        assert app_main._api._state['status'] == state
        assert states[-1] == state
        assert events[-1]['type'] == 'status' and events[-1]['value'] == state
        assert events[-1]['updated_at'] == app_main._api._state['status_updated_at']


def test_right_control_does_not_activate_left_control(monkeypatch):
    session, recorder, states, _ = _install_press_spies(monkeypatch)
    app_main._on_press(app_main._kb.Key.ctrl_r)
    session.start.assert_not_called()
    recorder.start.assert_not_called()
    assert states == []


def test_generated_press_and_unheld_press_never_open_microphone(monkeypatch):
    session, recorder, states, _ = _install_press_spies(monkeypatch)
    app_main._on_press(app_main._kb.Key.ctrl_l, injected=True)
    monkeypatch.setattr(app_main, '_macos_key_is_pressed', lambda _: False)
    app_main._on_press(app_main._kb.Key.ctrl_l)
    session.start.assert_not_called()
    recorder.start.assert_not_called()
    assert states == []


def test_release_while_microphone_opens_cancels_before_connecting(monkeypatch):
    # The microphone now opens before the network, so a release during start-up
    # stops the microphone and never begins a connection.
    session, recorder, states, _ = _install_press_spies(monkeypatch)
    readings = iter((True, False))
    monkeypatch.setattr(app_main, '_macos_key_is_pressed', lambda _: next(readings))
    app_main._on_press(app_main._kb.Key.ctrl_l)
    recorder.start.assert_called_once()
    recorder.stop.assert_called_once()
    session.start.assert_not_called()
    session.abort.assert_called_once()
    assert app_main._recording_starting is False
    assert app_main._hotkey_pressed is False
    assert app_main._cloud_session is None
    assert states == ['arming', 'idle']


def test_press_shows_indicator_then_opens_microphone_before_connecting(monkeypatch):
    session, recorder, states, events = _install_press_spies(monkeypatch)
    order = []
    recorder.start.side_effect = lambda **_: order.append(('microphone', list(states)))
    session.start.side_effect = lambda: order.append(('connect', list(states))) or session
    app_main._on_press(app_main._kb.Key.ctrl_l)
    assert order == [('microphone', ['arming']), ('connect', ['arming'])]
    assert states == ['arming', 'recording']
    # The dashboard only ever hears "recording"; "arming" is a HUD-only state.
    assert {e['value'] for e in events if e['type'] == 'status'} == {'recording'}
    assert app_main._hotkey_pressed is True
    assert app_main._cloud_session is session


def test_audio_captured_before_the_session_starts_is_queued_in_it(monkeypatch):
    session, recorder, _, _ = _install_press_spies(monkeypatch)
    recorder.start.side_effect = lambda *, on_chunk, **_: on_chunk(b'first words')
    session.start.side_effect = lambda: (
        session.send_audio.assert_called_once_with(b'first words') or session
    )
    app_main._on_press(app_main._kb.Key.ctrl_l)
    session.start.assert_called_once()


def test_missing_cloud_settings_never_open_the_microphone(monkeypatch):
    _, recorder, states, events = _install_press_spies(monkeypatch)
    app_main._create_cloud_session.side_effect = app_main.CloudTranscriptionError('Set cloud.token')
    app_main._on_press(app_main._kb.Key.ctrl_l)
    recorder.start.assert_not_called()
    assert app_main._hotkey_pressed is False
    assert app_main._cloud_session is None
    assert states == ['idle']
    assert any(event['type'] == 'session_error' for event in events)


def test_microphone_failure_stops_cleanly_and_shows_the_error(monkeypatch):
    session, recorder, states, events = _install_press_spies(monkeypatch)
    recorder.start.side_effect = RuntimeError('No audio input device available.')
    app_main._on_press(app_main._kb.Key.ctrl_l)
    session.start.assert_not_called()
    session.abort.assert_called_once()
    assert app_main._hotkey_pressed is False and app_main._recording_starting is False
    assert states == ['arming', 'error']
    assert events[-1]['type'] == 'status' and events[-1]['value'] == 'idle'


def test_autorepeat_starts_only_one_session_and_injected_release_is_ignored(monkeypatch):
    session, recorder, states, _ = _install_press_spies(monkeypatch)
    session.start.side_effect = lambda: (app_main._on_press(app_main._kb.Key.ctrl_l) or session)
    app_main._on_press(app_main._kb.Key.ctrl_l)
    app_main._on_press(app_main._kb.Key.ctrl_l)
    app_main._on_release(app_main._kb.Key.ctrl_l, injected=True)
    session.start.assert_called_once()
    recorder.start.assert_called_once()
    assert states == ['arming', 'recording']
    assert app_main._hotkey_pressed is True


def test_audio_forwarding_stops_at_physical_release(monkeypatch):
    session, _, _, _ = _install_press_spies(monkeypatch)
    monkeypatch.setattr(app_main, '_cloud_session', session)
    monkeypatch.setattr(app_main, '_hotkey_pressed', True)
    app_main._forward_recording_audio(b'held audio', session, 59)
    monkeypatch.setattr(app_main, '_macos_key_is_pressed', lambda _: False)
    app_main._forward_recording_audio(b'after release', session, 59)
    session.send_audio.assert_called_once_with(b'held audio')


def test_release_event_cannot_stop_a_physically_held_key(monkeypatch):
    _, recorder, _, _ = _install_press_spies(monkeypatch)
    monkeypatch.setattr(app_main, '_hotkey_pressed', True)
    app_main._on_release(app_main._kb.Key.ctrl_l)
    recorder.stop.assert_not_called()
    assert app_main._hotkey_pressed is True


def test_macos_physical_key_check_fails_closed_when_quartz_unavailable(monkeypatch):
    _install_state_spies(monkeypatch)
    monkeypatch.setitem(sys.modules, 'Quartz', None)
    assert app_main._macos_key_is_pressed(59) is False


# ── Live typing at the cursor ─────────────────────────────────────── #

class _FakeTypist:
    """Records edits; nothing is ever posted to the real keyboard."""

    def __init__(self):
        self.text = ''
        self.focus = 1
        self.inject_text = Mock()

    def type_text(self, text):
        self.text += text
        return True

    def delete_backward(self, count):
        self.text = self.text[:len(self.text) - count]
        return True

    def focus_token(self):
        return self.focus


def _live_session(monkeypatch, result, config=None):
    _, events = _install_state_spies(monkeypatch)
    typist = _FakeTypist()
    app_main._platform.text = typist
    app_main._platform.notifications = SimpleNamespace(show_result=Mock())
    monkeypatch.setattr(app_main, '_config', config or {})
    monkeypatch.setattr(app_main._api, '_state', {})
    monkeypatch.delenv('HUSH_LIVE_INSERT', raising=False)
    writer = app_main._create_live_writer()
    session = SimpleNamespace(
        finish=result if callable(result) else (lambda: result),
        live_writer=writer,
        latency_metrics={'first_partial_ms': 100, 'release_to_final_ms': 200,
                         'warm_connection': True, 'connect_ms': 0.1},
    )
    monkeypatch.setattr(app_main, '_cloud_session', session)
    return session, typist, writer, events


def _typed(writer, expected, timeout=2.0):
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and writer.typed_text != expected:
        time.sleep(0.005)
    return writer.typed_text == expected


def test_partial_events_are_typed_live_and_still_reach_the_dashboard(monkeypatch):
    session, typist, writer, events = _live_session(monkeypatch, {'raw': 'x', 'text': 'X.'})
    event = {'type': 'partial_transcript', 'text': 'hello wor', 'stable_text': 'hello',
             'provisional_text': 'wor'}
    app_main._handle_session_event(event, writer)
    assert _typed(writer, 'hello wor')  # The whole current text, not only the stable part.
    ready = {'type': 'transcript_ready', 'text': 'Hello world.'}
    app_main._handle_session_event(ready, writer)
    assert events == [event, ready]
    assert typist.text == 'hello wor'  # transcript_ready is not typed; the final replaces.
    writer.cancel()


def test_final_text_replaces_live_text_without_a_second_insert(monkeypatch, capsys):
    session, typist, writer, _ = _live_session(monkeypatch, {'raw': 'um hello world', 'text': 'Hello world.'})
    app_main._handle_session_event({'type': 'partial_transcript', 'text': 'um hello world'}, writer)
    assert _typed(writer, 'um hello world')
    app_main._finish_cloud_session(session)
    assert typist.text == 'Hello world.'
    typist.inject_text.assert_not_called()
    line = next(l for l in capsys.readouterr().out.splitlines() if 'LATENCY' in l)
    assert line.startswith('[main] LATENCY first_partial_ms=100 release_to_final_ms=200')
    assert 'warm_connection=True' in line and 'connect_ms=0.1' in line and 'live_insert=True' in line


def test_focus_change_falls_back_to_normal_insertion(monkeypatch):
    session, typist, writer, _ = _live_session(monkeypatch, {'raw': 'hello', 'text': 'Hello.'})
    app_main._handle_session_event({'type': 'partial_transcript', 'text': 'hello'}, writer)
    assert _typed(writer, 'hello')
    typist.focus = 2  # The user moved to another application.
    app_main._finish_cloud_session(session)
    assert typist.text == 'hello'  # Nothing is deleted in the wrong place.
    typist.inject_text.assert_called_once_with('Hello.', preferred_method='auto')


def test_no_partials_means_the_normal_insert_is_used(monkeypatch):
    session, typist, _, _ = _live_session(monkeypatch, {'raw': 'hello', 'text': 'Hello.'})
    app_main._finish_cloud_session(session)
    assert typist.text == ''
    typist.inject_text.assert_called_once_with('Hello.', preferred_method='auto')


def test_no_speech_removes_the_live_text_it_typed(monkeypatch):
    session, typist, writer, _ = _live_session(monkeypatch, {'raw': '', 'text': ''})
    typist.text = 'KEEP '
    app_main._handle_session_event({'type': 'partial_transcript', 'text': 'thank you'}, writer)
    assert _typed(writer, 'thank you')
    app_main._finish_cloud_session(session)
    assert typist.text == 'KEEP '
    typist.inject_text.assert_not_called()


def test_cloud_error_keeps_the_live_text_and_stops_editing(monkeypatch):
    def fail():
        raise app_main.CloudTranscriptionError('connection lost')

    session, typist, writer, events = _live_session(monkeypatch, fail)
    app_main._handle_session_event({'type': 'partial_transcript', 'text': 'half a sentence'}, writer)
    assert _typed(writer, 'half a sentence')
    app_main._finish_cloud_session(session)
    assert typist.text == 'half a sentence'
    typist.inject_text.assert_not_called()
    assert any(e['type'] == 'session_error' for e in events)


def test_live_insert_can_be_switched_off(monkeypatch):
    _install_state_spies(monkeypatch)
    app_main._platform.text = _FakeTypist()
    monkeypatch.setattr(app_main, '_config', {})
    monkeypatch.delenv('HUSH_LIVE_INSERT', raising=False)
    assert app_main._live_insert_enabled() is True
    monkeypatch.setattr(app_main, '_config', {'injection': {'live': False}})
    assert app_main._create_live_writer() is None
    monkeypatch.setenv('HUSH_LIVE_INSERT', '1')
    assert app_main._live_insert_enabled() is True
    monkeypatch.setenv('HUSH_LIVE_INSERT', '0')
    monkeypatch.setattr(app_main, '_config', {'injection': {'live': True}})
    assert app_main._create_live_writer() is None


def test_platform_without_typing_primitives_gets_no_live_writer(monkeypatch):
    _install_state_spies(monkeypatch)
    app_main._platform.text = SimpleNamespace(inject_text=Mock())
    monkeypatch.setattr(app_main, '_config', {})
    monkeypatch.delenv('HUSH_LIVE_INSERT', raising=False)
    assert app_main._create_live_writer() is None


# ── Warm standby wiring ───────────────────────────────────────────── #

def test_warm_connection_switch_and_account_token_provider(monkeypatch):
    created = []

    class _Standby:
        def __init__(self, **kwargs):
            created.append(kwargs)

        def start(self):
            return self

    monkeypatch.setattr(app_main, 'StandbyConnection', _Standby)
    monkeypatch.setattr(app_main, '_standby', None)
    monkeypatch.setattr(app_main, 'persist_cloud_client_id', lambda _id: None)
    monkeypatch.setattr(app_main, '_config', {'cloud': {'base_url': 'https://hush.example', 'token': 'team', 'client_id': 'c'}})
    monkeypatch.delenv('HUSH_CLOUD_URL', raising=False)
    monkeypatch.delenv('HUSH_TEAM_TOKEN', raising=False)
    monkeypatch.delenv('HUSH_ACCOUNT_MODE', raising=False)

    monkeypatch.setenv('HUSH_WARM_CONNECTION', '0')
    app_main._start_standby_connection()
    assert created == [] and app_main._standby is None

    monkeypatch.delenv('HUSH_WARM_CONNECTION')
    app_main._start_standby_connection()
    assert created[-1]['token'] == 'team' and created[-1]['base_url'] == 'https://hush.example'

    # Account mode: the standby asks for the recording token each time it connects.
    monkeypatch.setenv('HUSH_ACCOUNT_MODE', '1')
    asked = []
    account = SimpleNamespace(recording_token=lambda seconds: asked.append(seconds) or 'account-token')
    monkeypatch.setattr(app_main, '_desktop_account', account)
    app_main._start_standby_connection()
    provider = created[-1]['token']
    assert provider() == 'account-token' and asked == [690.0]
    monkeypatch.setattr(app_main, '_desktop_account', None)
    with pytest.raises(app_main.CloudTranscriptionError):
        provider()


# ── Response speed and interrupted dictations ─────────────────────── #

def test_final_event_carries_the_measured_speed(monkeypatch):
    session, _, _, events = _live_session(monkeypatch, {'raw': 'hello', 'text': 'Hello.'})
    app_main._finish_cloud_session(session)
    speed = next(e for e in events if e['type'] == 'dictation_speed')
    assert speed == {'type': 'dictation_speed', 'first_words_ms': 100.0, 'final_ms': 200.0,
                     'warm_connection': True}
    assert app_main._api._state['last_speed']['final_ms'] == 200.0


def test_speed_leaves_out_figures_that_were_not_measured():
    assert app_main._speed_summary({'first_partial_ms': None, 'release_to_final_ms': 312.44}) == {'final_ms': 312.4}
    assert app_main._speed_summary({'first_partial_ms': None, 'release_to_final_ms': None,
                                    'warm_connection': True}) == {}


def test_no_speech_publishes_no_speed(monkeypatch):
    session, _, _, events = _live_session(monkeypatch, {'raw': '', 'text': ''})
    app_main._finish_cloud_session(session)
    assert not any(e['type'] == 'dictation_speed' for e in events)


def _failing(message='Cloud connection closed unexpectedly: gone'):
    def fail():
        raise app_main.CloudTranscriptionError(message)
    return fail


def test_lost_connection_keeps_live_text_and_marks_it_incomplete(monkeypatch):
    monkeypatch.setattr(app_main, '_incomplete_dictations', [])
    session, typist, writer, events = _live_session(monkeypatch, _failing())
    session.last_partial_text = 'half a sentence and more'
    session.connection_lost = True
    pill_states = []
    app_main._platform.tray = SimpleNamespace(get_tray=lambda: SimpleNamespace(set_state=pill_states.append))
    app_main._handle_session_event({'type': 'partial_transcript', 'text': 'half a sentence'}, writer)
    assert _typed(writer, 'half a sentence')
    app_main._finish_cloud_session(session)
    # The cursor text is brought up to the newest words, never typed twice.
    assert typist.text == 'half a sentence and more'
    typist.inject_text.assert_not_called()
    error = next(e for e in events if e['type'] == 'session_error')
    assert error['text'] == 'half a sentence and more'
    assert error['incomplete']['label'] == 'Incomplete: connection lost'
    assert app_main._incomplete_dictations[0]['text'] == 'half a sentence and more'
    assert pill_states[-1] == 'error'
    assert app_main._api._state['incomplete_dictations'][0]['label'] == 'Incomplete: connection lost'


def test_lost_connection_inserts_the_partial_text_when_live_typing_is_off(monkeypatch):
    monkeypatch.setattr(app_main, '_incomplete_dictations', [])
    session, typist, _, events = _live_session(monkeypatch, _failing())
    session.live_writer = None
    session.last_partial_text = 'half a sentence'
    session.connection_lost = True
    app_main._finish_cloud_session(session)
    typist.inject_text.assert_called_once_with('half a sentence', preferred_method='auto')
    assert next(e for e in events if e['type'] == 'session_error')['incomplete']['reason'] == 'connection lost'


def test_lost_connection_after_focus_moved_does_not_insert_twice(monkeypatch):
    monkeypatch.setattr(app_main, '_incomplete_dictations', [])
    session, typist, writer, _ = _live_session(monkeypatch, _failing())
    session.last_partial_text = 'half a sentence and more'
    session.connection_lost = True
    app_main._handle_session_event({'type': 'partial_transcript', 'text': 'half a sentence'}, writer)
    assert _typed(writer, 'half a sentence')
    typist.focus = 2
    app_main._finish_cloud_session(session)
    assert typist.text == 'half a sentence'
    typist.inject_text.assert_not_called()


def test_error_without_any_text_is_not_listed_as_incomplete(monkeypatch):
    monkeypatch.setattr(app_main, '_incomplete_dictations', [])
    session, typist, _, events = _live_session(monkeypatch, _failing('Could not connect to Hush Cloud.'))
    app_main._finish_cloud_session(session)
    typist.inject_text.assert_not_called()
    assert 'incomplete' not in next(e for e in events if e['type'] == 'session_error')
    assert app_main._incomplete_dictations == []


def test_other_failures_are_not_called_a_lost_connection(monkeypatch):
    monkeypatch.setattr(app_main, '_incomplete_dictations', [])
    session, _, _, events = _live_session(monkeypatch, _failing('Timed out waiting for the cloud transcription result.'))
    session.live_writer = None
    session.last_partial_text = 'some words'
    app_main._finish_cloud_session(session)
    assert next(e for e in events if e['type'] == 'session_error')['incomplete']['label'] == 'Incomplete: no final transcript'
