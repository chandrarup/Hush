"""The recording pill's state machine, the tray's HUD contract, and the level plumbing."""

from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from voiceflow.app import main as app_main
from voiceflow.core.cloud_client import CloudTranscriptionError
from voiceflow.platform.backends.common.tray import TrayIcon
from voiceflow.platform.backends.macos import recording_hud
from voiceflow.platform.backends.macos.recording_hud import MacOSRecordingHUD, _LineModel


def _run(model, start, seconds, level=0.0, fps=60):
    now = start
    for _ in range(round(seconds * fps)):
        now += 1 / fps
        model.step(now, level)
    return now


# ── Pill model ────────────────────────────────────────────────────────── #

def test_arming_is_a_short_dim_line_visible_within_120_ms():
    model = _LineModel()
    model.request("arming", 10.0)
    assert model.on_screen
    model.step(10.0, 0.0)  # the HUD ticks once as soon as the state arrives
    now = _run(model, 10.0, 0.12)
    assert model.visibility > 0.95
    width, brightness = model.line()
    assert width == pytest.approx(recording_hud._LINE_MIN)
    assert 0.2 < brightness < 0.5
    assert model.sweep() is None

    now = _run(model, now, 0.2)
    model.request("idle", now)
    _run(model, now, 0.08)
    assert model.on_screen
    _run(model, now + 0.08, 0.07)  # exit takes about 120 ms
    assert not model.on_screen


def test_enter_scales_up_from_096():
    model = _LineModel()
    model.request("arming", 0.0)
    model.step(0.0, 0.0)
    assert model.scale == pytest.approx(0.96)
    _run(model, 0.0, 0.2)
    assert model.scale == pytest.approx(1.0)


def test_recording_line_follows_the_level_with_fast_attack_and_slow_release():
    model = _LineModel()
    model.request("arming", 0.0)
    now = _run(model, 0.0, 0.3, level=1.0)
    assert model.level < 0.01  # the level only counts while recording

    model.request("recording", now)
    now = _run(model, now, 0.3, level=0.0)
    quiet_width, quiet_brightness = model.line()
    assert quiet_width < 12.0

    now = _run(model, now, 0.25, level=1.0)
    loud_width, loud_brightness = model.line()
    assert model.level > 0.95
    assert loud_width > 0.9 * recording_hud._LINE_MAX
    assert loud_brightness > 0.9 > quiet_brightness

    _run(model, now, 0.1, level=0.0)
    assert model.level > 0.5  # release is slower than attack
    assert quiet_width < model.line()[0] < loud_width


def test_processing_sweeps_left_to_right_and_loops():
    model = _LineModel()
    model.request("processing", 0.0)
    centres = []
    now = 0.0
    for _ in range(40):
        now = _run(model, now, 0.05)
        centres.append(model.sweep()[0])
    steps = [b - a for a, b in zip(centres, centres[1:])]
    assert sum(step > 0 for step in steps) >= len(steps) - 3  # moves right...
    assert any(step < 0 for step in steps)  # ...and wraps around
    assert model.rail_alpha() > 0.0
    assert model.line()[1] < 0.01


def test_done_lights_the_full_line_fades_and_hides_by_itself():
    model = _LineModel()
    model.request("processing", 0.0)
    now = _run(model, 0.0, 0.3)
    model.request("done", now)
    model.request("idle", now)  # main.py returns to idle at once
    assert model.state == "done"
    model.step(now, 0.0)
    width, brightness = model.line()
    assert width == pytest.approx(recording_hud._LINE_MAX)
    assert brightness > 0.95
    _run(model, now, 0.45)
    assert model.on_screen and model.line()[1] < 0.3
    _run(model, now + 0.45, 0.25)
    assert not model.on_screen


def test_error_turns_red_and_hides_after_about_1_6_seconds():
    model = _LineModel()
    model.request("recording", 0.0)
    now = _run(model, 0.0, 0.3)
    assert model.colour == pytest.approx(recording_hud._VIOLET)
    model.request("error", now)
    model.request("idle", now)
    _run(model, now, 0.4)
    assert model.colour == pytest.approx(recording_hud._SOFT_RED, abs=0.01)
    _run(model, now + 0.4, 1.05)
    assert model.on_screen
    _run(model, now + 1.45, 0.25)
    assert not model.on_screen


def test_new_press_during_confirmation_wins_without_reappearing():
    model = _LineModel()
    model.request("done", 0.0)
    now = _run(model, 0.0, 0.3)
    model.request("recording", now)
    _run(model, now, 2.0)
    assert model.state == "recording"
    assert model.visibility > 0.99


def test_reduce_motion_keeps_fades_and_level_but_drops_sweep_and_scale():
    model = _LineModel()
    model.reduce_motion = True
    model.request("recording", 0.0)
    model.step(0.0, 0.0)
    assert model.scale == 1.0
    assert model.visibility < 0.1  # still fades in
    now = _run(model, 0.0, 0.3, level=1.0)
    assert model.line()[0] > 0.9 * recording_hud._LINE_MAX
    model.request("processing", now)
    _run(model, now, 0.3)
    assert model.sweep() is None
    assert model.rail_alpha() > 0.2


def test_unknown_states_are_ignored():
    model = _LineModel()
    model.request("bogus", 0.0)
    assert not model.on_screen
    MacOSRecordingHUD().set_state("bogus")
    MacOSRecordingHUD().set_state(None)


def test_hud_set_level_only_stores_a_number():
    hud = MacOSRecordingHUD()
    hud.set_level(0.7)
    hud.set_level("not a number")
    hud.set_level(float("nan"))
    hud.set_level(None)
    assert hud._level == 0.7


# ── Tray contract ─────────────────────────────────────────────────────── #

def test_tray_forwards_hud_states_and_repeats_self_hiding_ones():
    received = []
    tray = TrayIcon(activity_hud=SimpleNamespace(set_state=received.append))
    tray._enabled = False
    for state in ("arming", "recording", "recording", "processing", "done", "done", "idle", "error"):
        tray.set_state(state)
    assert received == ["arming", "recording", "processing", "done", "done", "idle", "error"]


def test_tray_set_level_forwards_and_never_raises():
    TrayIcon().set_level(0.5)  # no HUD (other platforms)
    TrayIcon(activity_hud=SimpleNamespace(set_state=lambda _s: None)).set_level(0.5)  # HUD without levels

    levels = []
    tray = TrayIcon(activity_hud=SimpleNamespace(set_state=lambda _s: None, set_level=levels.append))
    tray.set_level(0.25)
    assert levels == [0.25]

    def broken(_level):
        raise RuntimeError("HUD went away")

    TrayIcon(activity_hud=SimpleNamespace(set_state=lambda _s: None, set_level=broken)).set_level(0.5)


# ── main.py plumbing ──────────────────────────────────────────────────── #

def _install_spies(monkeypatch, with_level=True):
    states, levels, events = [], [], []
    tray = SimpleNamespace(set_state=states.append)
    if with_level:
        tray.set_level = levels.append
    monkeypatch.setattr(
        app_main,
        "_platform",
        SimpleNamespace(name="macOS", tray=SimpleNamespace(get_tray=lambda: tray)),
    )
    monkeypatch.setattr(app_main._api, "push_event", events.append)
    monkeypatch.setattr(app_main, "_level_event_at", 0.0)
    return states, levels, events


def _tone(amplitude, frames=1024):
    return np.full((frames, 1), amplitude, dtype=np.float32)


def test_audio_level_maps_rms_decibels_onto_zero_to_one():
    assert app_main._audio_level(_tone(0.0)) == 0.0
    assert app_main._audio_level(_tone(10 ** (-55 / 20))) == pytest.approx(0.0, abs=1e-3)
    assert app_main._audio_level(_tone(10 ** (-32.5 / 20))) == pytest.approx(0.5, abs=1e-3)
    assert app_main._audio_level(_tone(10 ** (-10 / 20))) == pytest.approx(1.0, abs=1e-3)
    assert app_main._audio_level(_tone(1.0)) == 1.0
    assert app_main._audio_level(np.array([], dtype=np.float32)) is None
    assert app_main._audio_level(b"not audio") is None
    assert app_main._audio_level(_tone(float("nan"))) is None


def test_level_reaches_hud_every_block_but_dashboard_at_most_15_per_second(monkeypatch):
    _, levels, events = _install_spies(monkeypatch)
    monkeypatch.setattr(app_main, "_hotkey_pressed", True)
    clock = [100.0]
    monkeypatch.setattr(app_main.time, "monotonic", lambda: clock[0])

    for _ in range(100):  # one second of 10 ms blocks
        app_main._publish_audio_level(_tone(0.1))
        clock[0] += 0.01

    assert len(levels) == 100
    assert 12 <= len(events) <= 15
    assert all(e["type"] == "audio_level" and 0.0 < e["value"] <= 1.0 for e in events)
    assert all(e["value"] == round(e["value"], 3) for e in events)


def test_level_is_not_published_unless_recording(monkeypatch):
    _, levels, events = _install_spies(monkeypatch)
    monkeypatch.setattr(app_main, "_hotkey_pressed", False)
    app_main._publish_audio_level(_tone(0.1))
    assert levels == [] and events == []


def test_level_publishing_never_raises(monkeypatch):
    _, _, events = _install_spies(monkeypatch, with_level=False)  # tray without set_level
    monkeypatch.setattr(app_main, "_hotkey_pressed", True)
    app_main._publish_audio_level(_tone(0.1))
    assert len(events) == 1

    def explode(*_args):
        raise RuntimeError("event loop is closed")

    monkeypatch.setattr(app_main, "_level_event_at", 0.0)
    monkeypatch.setattr(app_main._api, "push_event", explode)
    app_main._platform.tray.get_tray().set_level = explode
    app_main._publish_audio_level(_tone(0.1))
    app_main._publish_audio_level(b"not audio")
    app_main._publish_audio_silence()

    monkeypatch.setattr(app_main._platform.tray, "get_tray", explode)
    app_main._publish_audio_level(_tone(0.1))


def test_forwarded_audio_publishes_its_level(monkeypatch):
    _, levels, events = _install_spies(monkeypatch)
    session = Mock()
    monkeypatch.setattr(app_main, "_cloud_session", session)
    monkeypatch.setattr(app_main, "_hotkey_pressed", True)
    monkeypatch.setattr(app_main, "_macos_key_is_pressed", lambda _vk: True)
    chunk = _tone(0.1)
    app_main._forward_recording_audio(chunk, session, 59)
    session.send_audio.assert_called_once_with(chunk)
    assert len(levels) == 1 and events[0]["type"] == "audio_level"


def test_stopping_sends_one_final_zero_level(monkeypatch):
    states, levels, events = _install_spies(monkeypatch)
    monkeypatch.setattr(app_main, "_hotkey_pressed", True)
    monkeypatch.setattr(app_main, "_cloud_session", None)
    monkeypatch.setattr(app_main, "_recorder", SimpleNamespace(stop=lambda: None))
    app_main._publish_audio_level(_tone(0.1))

    assert app_main._stop_recording() is True
    app_main._publish_audio_level(_tone(0.1))  # a late block from the audio thread

    level_events = [e for e in events if e["type"] == "audio_level"]
    assert len(level_events) == 2 and level_events[-1] == {"type": "audio_level", "value": 0.0}
    assert levels[-1] == 0.0 and len(levels) == 2
    assert states == ["processing", "idle"]


def _finish(monkeypatch, finish):
    states, _, events = _install_spies(monkeypatch)
    app_main._platform.text = SimpleNamespace(inject_text=Mock())
    app_main._platform.notifications = SimpleNamespace(show_result=Mock())
    monkeypatch.setattr(app_main, "_config", {})
    monkeypatch.setattr(app_main._api, "_state", {})
    session = SimpleNamespace(
        finish=finish,
        latency_metrics={"first_partial_ms": 100, "release_to_final_ms": 200},
    )
    monkeypatch.setattr(app_main, "_cloud_session", session)
    app_main._finish_cloud_session(session)
    statuses = [e["value"] for e in events if e["type"] == "status"]
    return states, statuses


def test_hud_shows_done_after_insert_while_dashboard_status_is_idle(monkeypatch):
    states, statuses = _finish(monkeypatch, lambda: {"raw": "hi", "text": "Hi."})
    assert states == ["processing", "done"]
    assert statuses == ["processing", "idle"]
    assert app_main._api._state["status"] == "idle"
    app_main._platform.text.inject_text.assert_called_once()


def test_hud_shows_error_after_failure_while_dashboard_status_is_idle(monkeypatch):
    def fail():
        raise CloudTranscriptionError("connection lost")

    states, statuses = _finish(monkeypatch, fail)
    assert states == ["processing", "error"]
    assert statuses == ["processing", "idle"]


def test_hud_just_hides_when_there_was_nothing_to_insert(monkeypatch):
    states, statuses = _finish(monkeypatch, lambda: {"raw": "", "text": ""})
    assert states == ["processing", "idle"]
    assert statuses == ["processing", "idle"]
    app_main._platform.text.inject_text.assert_not_called()


def test_activity_state_without_outcome_is_unchanged(monkeypatch):
    states, _, events = _install_spies(monkeypatch)
    app_main._set_activity_state("recording")
    app_main._set_activity_state("idle", hud_state="done")
    assert states == ["recording", "done"]
    assert [e["value"] for e in events] == ["recording", "idle"]
