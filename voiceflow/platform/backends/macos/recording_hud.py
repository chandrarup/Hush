"""A compact bottom-of-screen recording indicator for the macOS Hush app.

The "Midnight" look: a small near-black capsule holding one thin glowing
violet line. While recording, the lit width and the glow follow the live
microphone level.

The behaviour lives in ``_LineModel``, which is plain Python (no AppKit) so it
can be tested on any platform; the AppKit part only owns a click-through panel
and draws what the model says.

Threading: ``set_state`` and ``set_level`` may be called from any thread.
``set_level`` only stores a float. ``set_state`` hops to the main queue. All
animation, including the self-hide after "done" and "error", is driven by one
main-thread timer that runs only while the pill is on screen.
"""

from __future__ import annotations

import math
import time

try:
    import objc
    from AppKit import (
        NSAffineTransform,
        NSBackingStoreBuffered,
        NSBezierPath,
        NSColor,
        NSFloatingWindowLevel,
        NSGraphicsContext,
        NSMakePoint,
        NSMakeRect,
        NSOperationQueue,
        NSPanel,
        NSRunLoop,
        NSRunLoopCommonModes,
        NSScreen,
        NSShadow,
        NSTimer,
        NSView,
        NSWindowCollectionBehaviorCanJoinAllSpaces,
        NSWindowCollectionBehaviorFullScreenAuxiliary,
        NSWindowStyleMaskBorderless,
        NSWorkspace,
    )

    _APPKIT_AVAILABLE = True
except ImportError:
    _APPKIT_AVAILABLE = False


HUD_STATES = ("idle", "arming", "recording", "processing", "done", "error")

_PILL_WIDTH = 96.0
_PILL_HEIGHT = 30.0

_LINE_MAX = 64.0  # lit width at full level
_LINE_MIN = 10.0  # lit width at silence
_LINE_THICKNESS = 2.0
_SWEEP_WIDTH = 16.0
_SWEEP_PERIOD = 1.15

_BACKGROUND = (11 / 255, 11 / 255, 13 / 255)
_VIOLET = (182 / 255, 156 / 255, 1.0)
_SOFT_RED = (1.0, 0.43, 0.43)

_ENTER_SECONDS = 0.16
_EXIT_SECONDS = 0.12
_ENTER_SCALE = 0.96
# How long the self-hiding states stay up before the exit fade starts.
_HOLD_SECONDS = {"done": 0.50, "error": 1.50}

_TAU_ATTACK = 0.04
_TAU_RELEASE = 0.22
_TAU_CONTENT = 0.05  # cross-fade between the looks of two states
_DIM = 0.35  # brightness of the line at silence
_LEVEL_STALE_AFTER = 0.35  # seconds without set_level before the level counts as zero


def _approach(value: float, target: float, dt: float, tau: float) -> float:
    """Move ``value`` toward ``target``; frame-rate independent and interruptible."""
    return target + (value - target) * math.exp(-dt / tau)


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _clamp01(value: float) -> float:
    return min(max(value, 0.0), 1.0)


class _LineModel:
    """State machine and animation values for the pill. No AppKit in here."""

    def __init__(self) -> None:
        self.state = "idle"
        self.reduce_motion = False
        self.now = 0.0
        self.level = 0.0  # smoothed microphone level, 0-1
        self.lit = 0.0  # lit share of the line, 0-1
        self.brightness = 0.0
        self.mix_processing = 0.0
        self.mix_error = 0.0
        self._shown = 0.0  # linear enter/exit progress, 0-1
        self._state_since = 0.0
        self._hold_until = 0.0
        self._last_step = None

    # ---- state ---------------------------------------------------------------

    @property
    def on_screen(self) -> bool:
        return self.state != "idle" or self._shown > 0.0

    @property
    def visibility(self) -> float:
        """Opacity of the whole pill, eased so it decelerates into place."""
        return 1.0 - (1.0 - self._shown) ** 3

    @property
    def scale(self) -> float:
        if self.reduce_motion:
            return 1.0
        return _ENTER_SCALE + (1.0 - _ENTER_SCALE) * self.visibility

    def request(self, state: str, now: float) -> None:
        if state not in HUD_STATES:
            return
        if state == "idle":
            # "done" and "error" hide themselves; an idle that arrives during
            # their hold must not cut the confirmation short.
            if self.state not in _HOLD_SECONDS:
                self.state = "idle"
            return
        was_hidden = not self.on_screen
        if state in _HOLD_SECONDS:
            self._hold_until = now + _HOLD_SECONDS[state]
            self._state_since = now
        elif state == self.state:
            return
        else:
            self._state_since = now
        self.state = state
        if was_hidden:
            # Nothing to cross-fade from: start with this state's look.
            self.level = 0.0
            self._last_step = None
            self.now = now
            self._snap_content()
        elif state == "done":
            # The full line lights at once; only its fade is animated.
            self._snap_content()

    def _content_targets(self) -> tuple[float, float, float, float]:
        """(lit, brightness, mix_processing, mix_error) the current state wants."""
        state = self.state
        if state == "recording":
            return self.level, _DIM + (1.0 - _DIM) * self.level, 0.0, 0.0
        if state == "processing":
            return 0.0, 0.0, 1.0, 0.0
        if state == "done":
            t = _clamp01((self.now - self._state_since) / _HOLD_SECONDS["done"])
            return 1.0, 1.0 - t * t, 0.0, 0.0
        if state == "error":
            return 0.55, 0.9, 0.0, 1.0
        return 0.0, _DIM, 0.0, 0.0  # arming

    def _snap_content(self) -> None:
        self.lit, self.brightness, self.mix_processing, self.mix_error = self._content_targets()

    def step(self, now: float, raw_level: float) -> bool:
        """Advance to ``now``. Returns False once the pill is fully hidden."""
        dt = 0.0 if self._last_step is None else min(max(now - self._last_step, 0.0), 0.1)
        self._last_step = now
        self.now = now

        if self.state in _HOLD_SECONDS and now >= self._hold_until:
            self.state = "idle"

        if self.state != "idle":
            self._shown = min(1.0, self._shown + dt / _ENTER_SECONDS)
        else:
            self._shown = max(0.0, self._shown - dt / _EXIT_SECONDS)

        target = _clamp01(raw_level) if self.state == "recording" else 0.0
        tau = _TAU_ATTACK if target > self.level else _TAU_RELEASE
        self.level = _approach(self.level, target, dt, tau)

        if self.state == "idle":
            # While fading out the content is left as it was.
            return self.on_screen
        lit, brightness, processing, error = self._content_targets()
        if self.state == "done":
            self.lit, self.brightness = lit, brightness
        else:
            self.lit = _approach(self.lit, lit, dt, _TAU_CONTENT)
            self.brightness = _approach(self.brightness, brightness, dt, _TAU_CONTENT)
        self.mix_processing = _approach(self.mix_processing, processing, dt, _TAU_CONTENT)
        self.mix_error = _approach(self.mix_error, error, dt, _TAU_CONTENT)
        return self.on_screen

    # ---- what to draw --------------------------------------------------------

    @property
    def colour(self) -> tuple[float, float, float]:
        return tuple(_lerp(_VIOLET[c], _SOFT_RED[c], self.mix_error) for c in range(3))

    def line(self) -> tuple[float, float]:
        """(width in points, brightness 0-1) of the centred glowing line."""
        width = _LINE_MIN + (_LINE_MAX - _LINE_MIN) * _clamp01(self.lit)
        return width, _clamp01(self.brightness) * (1.0 - self.mix_processing)

    def rail_alpha(self) -> float:
        """Opacity of the faint full-width rail shown while processing."""
        if self.mix_processing <= 0.0:
            return 0.0
        if self.reduce_motion:
            # No travelling segment: the whole rail breathes instead.
            pulse = 0.5 + 0.5 * math.sin(2 * math.pi * (self.now - self._state_since) / 1.6)
            return (0.30 + 0.45 * pulse) * self.mix_processing
        return 0.20 * self.mix_processing

    def sweep(self) -> tuple[float, float] | None:
        """(centre x relative to the line centre, brightness) of the travelling segment."""
        if self.reduce_motion or self.mix_processing <= 0.01:
            return None
        phase = ((self.now - self._state_since) % _SWEEP_PERIOD) / _SWEEP_PERIOD
        travel = _LINE_MAX + _SWEEP_WIDTH
        centre = -travel / 2 + travel * phase
        return centre, self.mix_processing


if _APPKIT_AVAILABLE:

    def _color(rgb, alpha):
        return NSColor.colorWithCalibratedRed_green_blue_alpha_(rgb[0], rgb[1], rgb[2], alpha)

    def _fill_bar(x, width, alpha, rgb, glow=0.0) -> None:
        """Fill a rounded horizontal bar centred on y=0, optionally with a bloom."""
        if width <= 0.0 or alpha <= 0.003:
            return
        rect = NSMakeRect(x, -_LINE_THICKNESS / 2, width, _LINE_THICKNESS)
        path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            rect, _LINE_THICKNESS / 2, _LINE_THICKNESS / 2
        )
        if glow > 0.01:
            NSGraphicsContext.saveGraphicsState()
            shadow = NSShadow.alloc().init()
            shadow.setShadowColor_(_color(rgb, min(1.0, 0.95 * glow)))
            shadow.setShadowBlurRadius_(2.5 + 6.5 * glow)
            shadow.setShadowOffset_((0.0, 0.0))
            shadow.set()
            _color(rgb, alpha).set()
            path.fill()
            NSGraphicsContext.restoreGraphicsState()
        _color(rgb, alpha).set()
        path.fill()

    def _draw_pill(view, model) -> None:
        bounds = view.bounds()

        transform = NSAffineTransform.transform()
        transform.translateXBy_yBy_(bounds.size.width / 2, bounds.size.height / 2)
        transform.scaleBy_(model.scale)
        transform.concat()

        rect = NSMakeRect(-_PILL_WIDTH / 2, -_PILL_HEIGHT / 2, _PILL_WIDTH, _PILL_HEIGHT)
        radius = _PILL_HEIGHT / 2
        capsule = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(rect, radius, radius)

        NSGraphicsContext.saveGraphicsState()
        shadow = NSShadow.alloc().init()
        shadow.setShadowColor_(NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.36))
        shadow.setShadowBlurRadius_(10.0)
        shadow.setShadowOffset_((0.0, -3.0))
        shadow.set()
        _color(_BACKGROUND, 1.0 if view._solid else 0.96).set()
        capsule.fill()
        NSGraphicsContext.restoreGraphicsState()

        edge = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            NSMakeRect(
                rect.origin.x + 0.5, rect.origin.y + 0.5, _PILL_WIDTH - 1.0, _PILL_HEIGHT - 1.0
            ),
            radius - 0.5,
            radius - 0.5,
        )
        edge.setLineWidth_(1.0)
        NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.14).set()
        edge.stroke()

        # Everything luminous stays inside the capsule.
        NSGraphicsContext.saveGraphicsState()
        capsule.addClip()
        rgb = model.colour

        rail = model.rail_alpha()
        if rail > 0.0:
            _fill_bar(-_LINE_MAX / 2, _LINE_MAX, rail, rgb, glow=rail if model.reduce_motion else 0.0)

        sweep = model.sweep()
        if sweep is not None:
            centre, strength = sweep
            left = max(centre - _SWEEP_WIDTH / 2, -_LINE_MAX / 2)
            right = min(centre + _SWEEP_WIDTH / 2, _LINE_MAX / 2)
            share = max(right - left, 0.0) / _SWEEP_WIDTH
            _fill_bar(left, right - left, strength * share, rgb, glow=0.8 * strength * share)

        width, brightness = model.line()
        _fill_bar(-width / 2, width, brightness, rgb, glow=brightness * brightness)
        NSGraphicsContext.restoreGraphicsState()

    class _PillView(NSView):
        """Draws the capsule from a ``_LineModel``; holds no behaviour itself."""

        def initWithFrame_(self, frame):
            self = objc.super(_PillView, self).initWithFrame_(frame)
            if self is None:
                return None
            self._model = None
            self._owner = None
            self._solid = False
            return self

        def isOpaque(self):
            return False

        def tick_(self, _timer) -> None:
            owner = self._owner
            if owner is not None:
                owner._tick()

        def drawRect_(self, _dirty_rect) -> None:
            model = self._model
            if model is None:
                return
            try:
                _draw_pill(self, model)
            except Exception:
                # Drawing must never take the app down.
                pass


class MacOSRecordingHUD:
    """Own an AppKit panel while leaving all other platforms unchanged."""

    # The panel is larger than the pill so the shadow has room; only drawing
    # animates, the window never moves or resizes.
    _WIDTH = 160
    _HEIGHT = 80
    _BOTTOM_MARGIN = 34  # gap between the Dock/visible frame and the pill
    _FRAME_INTERVAL = 1.0 / 60.0

    def __init__(self) -> None:
        self._panel = None
        self._view = None
        self._timer = None
        self._model = _LineModel()
        # Written by the audio thread, read by the main-thread timer.
        self._level = 0.0
        self._level_at = 0.0

    # ---- public, any thread -------------------------------------------------

    def set_state(self, state: str) -> None:
        if not _APPKIT_AVAILABLE or state not in HUD_STATES:
            return
        try:
            NSOperationQueue.mainQueue().addOperationWithBlock_(
                lambda: self._set_state_on_main_thread(state)
            )
        except Exception:
            pass

    def set_level(self, level: float) -> None:
        """Store the live microphone level (0.0-1.0). Cheap; no AppKit work."""
        try:
            value = float(level)
        except (TypeError, ValueError):
            return
        if value != value:  # NaN
            return
        self._level = value
        self._level_at = time.monotonic()

    # ---- main thread only ---------------------------------------------------

    def prepare(self) -> None:
        """Create the panel on the AppKit main thread before pystray starts."""
        if not _APPKIT_AVAILABLE or self._panel is not None:
            return

        frame = NSMakeRect(0, 0, self._WIDTH, self._HEIGHT)
        panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            frame,
            NSWindowStyleMaskBorderless,
            NSBackingStoreBuffered,
            False,
        )
        panel.setOpaque_(False)
        panel.setBackgroundColor_(NSColor.clearColor())
        panel.setHasShadow_(False)  # the view draws its own, so it fades with the pill
        panel.setLevel_(NSFloatingWindowLevel)
        panel.setHidesOnDeactivate_(False)
        panel.setIgnoresMouseEvents_(True)
        panel.setReleasedWhenClosed_(False)
        panel.setAlphaValue_(0.0)
        panel.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorFullScreenAuxiliary
        )

        view = _PillView.alloc().initWithFrame_(frame)
        view._model = self._model
        view._owner = self
        panel.setContentView_(view)
        self._panel = panel
        self._view = view
        self._position_panel()

    def _set_state_on_main_thread(self, state: str) -> None:
        try:
            self.prepare()
            if self._panel is None or self._view is None:
                return
            model = self._model
            was_on_screen = model.on_screen
            if state != "recording":
                # A level left over from the previous dictation must not flash.
                self._level = 0.0
            model.request(state, time.monotonic())
            if model.on_screen and not was_on_screen:
                self._read_accessibility()
                self._position_panel()
                self._panel.setAlphaValue_(0.0)
                self._panel.orderFrontRegardless()
            if model.on_screen:
                self._start_timer()
                self._tick()
        except Exception as exc:
            print(f"[hud] state change failed: {exc}")

    def _read_accessibility(self) -> None:
        workspace = NSWorkspace.sharedWorkspace()
        try:
            self._model.reduce_motion = bool(workspace.accessibilityDisplayShouldReduceMotion())
        except Exception:
            self._model.reduce_motion = False
        try:
            self._view._solid = bool(workspace.accessibilityDisplayShouldReduceTransparency())
        except Exception:
            self._view._solid = False

    def _start_timer(self) -> None:
        if self._timer is not None:
            return
        timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(
            self._FRAME_INTERVAL, self._view, "tick:", None, True
        )
        # Common modes, so the pill keeps animating while a menu is open.
        NSRunLoop.mainRunLoop().addTimer_forMode_(timer, NSRunLoopCommonModes)
        self._timer = timer

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.invalidate()
            self._timer = None

    def _tick(self) -> None:
        try:
            now = time.monotonic()
            level = self._level if now - self._level_at < _LEVEL_STALE_AFTER else 0.0
            still_on_screen = self._model.step(now, level)
            if not still_on_screen:
                self._stop_timer()
                self._panel.orderOut_(None)
                self._panel.setAlphaValue_(0.0)
                return
            self._panel.setAlphaValue_(self._model.visibility)
            self._view.setNeedsDisplay_(True)
        except Exception as exc:
            self._stop_timer()
            print(f"[hud] animation stopped: {exc}")

    def _position_panel(self) -> None:
        if self._panel is None:
            return
        screen = NSScreen.mainScreen()
        if screen is None:
            return
        visible = screen.visibleFrame()
        x = visible.origin.x + (visible.size.width - self._WIDTH) / 2
        y = visible.origin.y + self._BOTTOM_MARGIN - (self._HEIGHT - _PILL_HEIGHT) / 2
        self._panel.setFrameOrigin_(NSMakePoint(x, y))
