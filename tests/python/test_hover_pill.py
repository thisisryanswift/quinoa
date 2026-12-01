"""Headless PyQt6 tests for HoverPill widget and Wayland layer-shell surface adapter."""

from __future__ import annotations

import os

# Set headless platform before importing PyQt6 so plugin selection is stable in CI.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QWidget

from quinoa.ui.layer_shell import (
    SurfaceAnchor,
    SurfaceConfig,
    SurfaceMode,
    ToolWindowSurfaceAdapter,
    WaylandLayerShellSurfaceAdapter,
    create_surface_adapter,
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """Create a headless QApplication for the test module."""
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


class _StubLayerShellBackend:
    """Test double for Wayland layer-shell backend."""

    def __init__(self, *, available: bool = True, apply_succeeds: bool = True) -> None:
        self._available = available
        self._apply_succeeds = apply_succeeds
        self.applied_configs: list[SurfaceConfig] = []

    def is_available(self) -> bool:
        return self._available

    def apply_surface(self, widget: QWidget, config: SurfaceConfig) -> bool:
        self.applied_configs.append(config)
        return self._apply_succeeds


def test_create_surface_adapter_falls_back_to_tool_window_in_headless_ci(
    qapp: QApplication,
) -> None:
    """Offscreen/non-Wayland environments automatically select the tool-window fallback."""
    adapter = create_surface_adapter(platform_name="offscreen")
    assert adapter.mode is SurfaceMode.TOOL_WINDOW_FALLBACK
    assert isinstance(adapter, ToolWindowSurfaceAdapter)


def test_tool_window_adapter_sets_non_focus_stealing_floating_flags(qapp: QApplication) -> None:
    """Fallback tool window is frameless, stays on top, and never steals focus."""
    widget = QWidget()
    adapter = ToolWindowSurfaceAdapter()
    adapter.configure(widget, SurfaceConfig(anchor=SurfaceAnchor.TOP_RIGHT))

    flags = widget.windowFlags()
    assert bool(flags & Qt.WindowType.Tool)
    assert bool(flags & Qt.WindowType.WindowStaysOnTopHint)
    assert bool(flags & Qt.WindowType.FramelessWindowHint)
    assert bool(flags & Qt.WindowType.WindowDoesNotAcceptFocus)
    assert widget.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)

    adapter.present(widget)
    assert widget.isVisible()
    adapter.hide(widget)
    assert not widget.isVisible()
    widget.close()


def test_wayland_adapter_uses_layer_shell_when_backend_available(qapp: QApplication) -> None:
    """Wayland adapter pins via layer-shell backend when available and apply succeeds."""
    backend = _StubLayerShellBackend(available=True, apply_succeeds=True)
    adapter = WaylandLayerShellSurfaceAdapter(backend=backend)
    widget = QWidget()
    config = SurfaceConfig(anchor=SurfaceAnchor.TOP_RIGHT, margin_top=12, margin_right=20)

    adapter.configure(widget, config)

    assert adapter.mode is SurfaceMode.LAYER_SHELL
    assert backend.applied_configs == [config]
    assert bool(widget.windowFlags() & Qt.WindowType.FramelessWindowHint)
    assert bool(widget.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
    assert widget.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    widget.close()


def test_wayland_adapter_falls_back_when_layer_shell_apply_fails(qapp: QApplication) -> None:
    """If layer-shell surface setup fails at runtime, adapter degrades cleanly to tool window."""
    backend = _StubLayerShellBackend(available=True, apply_succeeds=False)
    adapter = WaylandLayerShellSurfaceAdapter(backend=backend)
    widget = QWidget()

    adapter.configure(widget, SurfaceConfig())

    assert adapter.mode is SurfaceMode.TOOL_WINDOW_FALLBACK
    flags = widget.windowFlags()
    assert bool(flags & Qt.WindowType.Tool)
    assert bool(flags & Qt.WindowType.WindowStaysOnTopHint)
    assert bool(flags & Qt.WindowType.WindowDoesNotAcceptFocus)
    assert widget.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    widget.close()


def test_hover_pill_call_prompt_displays_meeting_title_and_emits_signals(
    qapp: QApplication,
) -> None:
    """Call prompt shows matched Meeting title and wires Record, Dismiss, and Ignore app."""
    from quinoa.ui.hover_pill import HoverPill, HoverPillState

    pill = HoverPill()
    assert pill.state is HoverPillState.HIDDEN
    assert pill.surface_mode is SurfaceMode.TOOL_WINDOW_FALLBACK
    assert not pill.isVisible()

    record_clicks: list[bool] = []
    dismiss_clicks: list[bool] = []
    ignored_apps: list[str] = []
    pill.record_requested.connect(lambda: record_clicks.append(True))
    pill.dismiss_requested.connect(lambda: dismiss_clicks.append(True))
    pill.ignore_app_requested.connect(ignored_apps.append)

    pill.show_call_prompt(meeting_title="Weekly Product Sync", app_name="Firefox")

    assert pill.state is HoverPillState.CALL_PROMPT
    assert pill.isVisible()
    assert pill.prompt_title == "Weekly Product Sync"

    pill.record_button.click()
    pill.dismiss_button.click()
    pill.ignore_app_button.click()

    assert record_clicks == [True]
    assert dismiss_clicks == [True]
    assert ignored_apps == ["Firefox"]
    pill.close()


def test_hover_pill_call_prompt_falls_back_to_call_detected_when_no_meeting(
    qapp: QApplication,
) -> None:
    """Impromptu Calls display 'Call detected' and disable Ignore app if app name is unknown."""
    from quinoa.ui.hover_pill import HoverPill, HoverPillState

    pill = HoverPill()
    pill.show_call_prompt(meeting_title=None, app_name=None)

    assert pill.state is HoverPillState.CALL_PROMPT
    assert pill.prompt_title == "Call detected"
    assert not pill.ignore_app_button.isEnabled()

    pill.show_call_prompt(meeting_title="   ", app_name="Zoom")
    assert pill.prompt_title == "Call detected"
    assert pill.ignore_app_button.isEnabled()
    pill.close()


def test_hover_pill_recording_state_renders_timer_vu_amber_indicator_and_signals(
    qapp: QApplication,
) -> None:
    """Active Recording state shows elapsed timer, mini VU meter, amber warning, Stop, and Notes."""
    from quinoa.ui.hover_pill import HoverPill, HoverPillState, format_elapsed_time

    assert format_elapsed_time(-5) == "00:00"
    assert format_elapsed_time(0) == "00:00"
    assert format_elapsed_time(65.9) == "01:05"
    assert format_elapsed_time(3725) == "1:02:05"

    pill = HoverPill()
    stop_clicks: list[bool] = []
    notes_clicks: list[bool] = []
    pill.stop_requested.connect(lambda: stop_clicks.append(True))
    pill.notes_requested.connect(lambda: notes_clicks.append(True))

    pill.show_recording(elapsed_seconds=12, mic_level=0.65, system_level=0.35)

    assert pill.state is HoverPillState.RECORDING
    assert pill.isVisible()
    assert pill.elapsed_text == "00:12"
    assert pill.vu_meter.mic_level == pytest.approx(0.65)
    assert pill.vu_meter.system_level == pytest.approx(0.35)
    assert not pill.track_warning_dot.isVisible()

    # Live updates while recording
    pill.update_recording(
        elapsed_seconds=125.4,
        mic_level=1.5,
        system_level=-0.2,
        track_warning="Microphone disconnected — recording system audio only",
    )
    assert pill.elapsed_text == "02:05"
    assert pill.vu_meter.mic_level == pytest.approx(1.0)
    assert pill.vu_meter.system_level == pytest.approx(0.0)
    assert pill.track_warning_dot.isVisible()
    assert (
        pill.track_warning_dot.toolTip() == "Microphone disconnected — recording system audio only"
    )

    # Clearing the warning hides the amber dot
    pill.set_track_warning(None)
    assert not pill.track_warning_dot.isVisible()
    assert pill.track_warning_dot.toolTip() == ""

    # Buttons emit signals without automatically closing/opening the main window
    pill.notes_button.click()
    pill.stop_button.click()
    assert notes_clicks == [True]
    assert stop_clicks == [True]
    pill.close()


def test_hover_pill_auto_stop_countdown_renders_seconds_and_emits_signals(
    qapp: QApplication,
) -> None:
    """Auto-Stop Countdown shows 'Call ended — stopping in Ns' with Keep Recording and Stop Now."""
    from quinoa.ui.hover_pill import HoverPill, HoverPillState

    pill = HoverPill()
    keep_clicks: list[bool] = []
    stop_now_clicks: list[bool] = []
    pill.keep_recording_requested.connect(lambda: keep_clicks.append(True))
    pill.stop_now_requested.connect(lambda: stop_now_clicks.append(True))

    pill.show_auto_stop_countdown(15.0)
    assert pill.state is HoverPillState.AUTO_STOP_COUNTDOWN
    assert pill.isVisible()
    assert pill.countdown_text == "Call ended — stopping in 15s"

    pill.update_auto_stop_countdown(4.2)
    assert pill.countdown_text == "Call ended — stopping in 5s"

    pill.update_auto_stop_countdown(0.0)
    assert pill.countdown_text == "Call ended — stopping in 0s"

    pill.keep_recording_button.click()
    pill.stop_now_button.click()
    assert keep_clicks == [True]
    assert stop_now_clicks == [True]
    pill.close()


def test_hover_pill_post_stop_shows_confirmation_and_auto_hides_after_5s(
    qapp: QApplication,
) -> None:
    """Post-stop confirmation shows 'Saved · Transcribing… [Open]' and auto-hides after 5s."""
    from PyQt6.QtCore import QEventLoop, QTimer

    from quinoa.constants import HOVER_PILL_POST_STOP_MS
    from quinoa.ui.hover_pill import HoverPill, HoverPillState

    assert HOVER_PILL_POST_STOP_MS == 5000

    # Verify default duration is 5000 ms
    default_pill = HoverPill()
    assert default_pill.post_stop_duration_ms == 5000
    default_pill.close()

    # Use a short duration in test to verify real QTimer auto-hide behavior
    pill = HoverPill(post_stop_duration_ms=25)
    open_clicks: list[bool] = []
    states: list[HoverPillState] = []
    pill.open_requested.connect(lambda: open_clicks.append(True))
    pill.state_changed.connect(states.append)

    pill.show_post_stop()
    assert pill.state is HoverPillState.POST_STOP
    assert pill.isVisible()
    assert pill.post_stop_text == "Saved · Transcribing…"

    # Wait for auto-hide timer to fire
    loop = QEventLoop()
    QTimer.singleShot(120, loop.quit)
    loop.exec()

    assert pill.state is HoverPillState.HIDDEN
    assert not pill.isVisible()
    assert states == [HoverPillState.POST_STOP, HoverPillState.HIDDEN]

    # Clicking [Open] emits open_requested and hides immediately
    pill.show_post_stop()
    pill.open_button.click()
    assert open_clicks == [True]
    assert pill.state is HoverPillState.HIDDEN
    assert not pill.isVisible()
    pill.close()


def test_hover_pill_transitioning_out_of_post_stop_cancels_auto_hide_timer(
    qapp: QApplication,
) -> None:
    """Entering a new Call prompt cancels a pending Post-stop auto-hide timer."""
    from PyQt6.QtCore import QEventLoop, QTimer

    from quinoa.ui.hover_pill import HoverPill, HoverPillState

    pill = HoverPill(post_stop_duration_ms=25)
    pill.show_post_stop()
    pill.show_call_prompt(meeting_title="Next Standup", app_name="Meet")

    loop = QEventLoop()
    QTimer.singleShot(100, loop.quit)
    loop.exec()

    assert pill.state is HoverPillState.CALL_PROMPT
    assert pill.isVisible()
    pill.close()


def test_hover_pill_apply_call_status_maps_all_lifecycle_transitions(
    qapp: QApplication,
) -> None:
    """apply_call_status drives Call prompt, Recording, Auto-Stop Countdown, and hiding."""
    from quinoa.audio.call_controller import CallState, CallStatus, CallStream, MeetingLink
    from quinoa.ui.hover_pill import HoverPill, HoverPillState

    pill = HoverPill()
    stream = CallStream(stream_id=1, application_name="Firefox")

    # 1. CALL_ACTIVE with should_prompt -> Call prompt with matched Meeting title
    pill.apply_call_status(
        CallStatus(
            state=CallState.CALL_ACTIVE,
            call_active=True,
            should_prompt=True,
            prompt_dismissed=False,
            call_streams=(stream,),
            primary_app_name="Firefox",
        ),
        meeting_link=MeetingLink(event_id="evt-1", title="Design Review", is_impromptu=False),
    )
    assert pill.state is HoverPillState.CALL_PROMPT
    assert pill.prompt_title == "Design Review"

    # 2. RECORDING -> Active Recording state
    pill.apply_call_status(
        CallStatus(
            state=CallState.RECORDING,
            call_active=True,
            should_prompt=False,
            prompt_dismissed=False,
            call_streams=(stream,),
            primary_app_name="Firefox",
        )
    )
    assert pill.state is HoverPillState.RECORDING

    # 3. AUTO_STOP_COUNTDOWN -> Countdown state
    pill.apply_call_status(
        CallStatus(
            state=CallState.AUTO_STOP_COUNTDOWN,
            call_active=False,
            should_prompt=False,
            prompt_dismissed=False,
            call_streams=(),
            primary_app_name=None,
            auto_stop_remaining_seconds=12.3,
        )
    )
    assert pill.state is HoverPillState.AUTO_STOP_COUNTDOWN
    assert pill.countdown_text == "Call ended — stopping in 13s"

    # 4. POST_STOP is preserved when controller transitions to IDLE right after stopping
    pill.show_post_stop()
    pill.apply_call_status(
        CallStatus(
            state=CallState.IDLE,
            call_active=False,
            should_prompt=False,
            prompt_dismissed=False,
            call_streams=(),
            primary_app_name=None,
        )
    )
    assert pill.state is HoverPillState.POST_STOP

    # 5. Dismissed CALL_ACTIVE hides an active Call prompt
    pill.show_call_prompt(meeting_title="Design Review", app_name="Firefox")
    pill.apply_call_status(
        CallStatus(
            state=CallState.CALL_ACTIVE,
            call_active=True,
            should_prompt=False,
            prompt_dismissed=True,
            call_streams=(stream,),
            primary_app_name="Firefox",
        )
    )
    assert pill.state is HoverPillState.HIDDEN
    assert not pill.isVisible()
    pill.close()


def test_create_surface_adapter_selects_layer_shell_on_wayland_and_falls_back_otherwise(
    qapp: QApplication,
) -> None:
    """Factory selects Wayland layer-shell only when on Wayland with an available backend."""
    available_backend = _StubLayerShellBackend(available=True, apply_succeeds=True)
    wl_adapter = create_surface_adapter(platform_name="wayland", backend=available_backend)
    assert wl_adapter.mode is SurfaceMode.LAYER_SHELL
    assert isinstance(wl_adapter, WaylandLayerShellSurfaceAdapter)

    unavailable_backend = _StubLayerShellBackend(available=False)
    wl_fallback = create_surface_adapter(platform_name="wayland", backend=unavailable_backend)
    assert wl_fallback.mode is SurfaceMode.TOOL_WINDOW_FALLBACK
    assert isinstance(wl_fallback, ToolWindowSurfaceAdapter)

    x11_fallback = create_surface_adapter(platform_name="xcb", backend=available_backend)
    assert x11_fallback.mode is SurfaceMode.TOOL_WINDOW_FALLBACK


def test_hover_pill_uses_injected_layer_shell_adapter_and_paints_vu_meter(
    qapp: QApplication,
) -> None:
    """HoverPill delegates surface pinning to injected adapter and renders MiniVuMeter cleanly."""
    from quinoa.ui.hover_pill import HoverPill

    backend = _StubLayerShellBackend(available=True, apply_succeeds=True)
    adapter = WaylandLayerShellSurfaceAdapter(backend=backend)
    config = SurfaceConfig(anchor=SurfaceAnchor.BOTTOM_RIGHT, margin_bottom=24, margin_right=24)

    pill = HoverPill(surface_adapter=adapter, surface_config=config)
    assert pill.surface_mode is SurfaceMode.LAYER_SHELL
    assert backend.applied_configs == [config]

    pill.show_recording(elapsed_seconds=5, mic_level=0.8, system_level=0.4)
    pixmap = pill.vu_meter.grab()
    assert not pixmap.isNull()
    assert pixmap.width() > 0
    assert pixmap.height() > 0
    pill.close()


def test_layer_shell_backend_activates_via_python_bindings_without_global_env_var(
    qapp: QApplication,
) -> None:
    """LayerShellQtBackend works on Wayland without QT_WAYLAND_SHELL_INTEGRATION and wires setScope."""
    from types import SimpleNamespace

    from PyQt6.QtCore import QMargins

    from quinoa.ui.layer_shell import LayerShellQtBackend

    calls: list[tuple[str, object]] = []

    class _FakeLayerWindow:
        def setLayer(self, layer: int) -> None:
            calls.append(("setLayer", layer))

        def setAnchors(self, anchors: int) -> None:
            calls.append(("setAnchors", anchors))

        def setExclusiveZone(self, zone: int) -> None:
            calls.append(("setExclusiveZone", zone))

        def setKeyboardInteractivity(self, mode: int) -> None:
            calls.append(("setKeyboardInteractivity", mode))

        def setMargins(self, margins: QMargins) -> None:
            calls.append(
                ("setMargins", (margins.left(), margins.top(), margins.right(), margins.bottom()))
            )

        def setScope(self, scope: str) -> None:
            calls.append(("setScope", scope))

    fake_bindings = SimpleNamespace(
        Window=SimpleNamespace(get=lambda _qwin: _FakeLayerWindow()),
    )

    backend = LayerShellQtBackend(
        platform_name="wayland",
        env={},  # Notably NO QT_WAYLAND_SHELL_INTEGRATION=layer-shell!
        python_bindings=fake_bindings,
    )
    assert backend.is_available() is True

    widget = QWidget()
    cfg = SurfaceConfig(
        anchor=SurfaceAnchor.TOP_RIGHT,
        margin_top=10,
        margin_right=14,
        margin_bottom=12,
        margin_left=8,
        namespace="quinoa-hover-pill",
    )
    assert backend.apply_surface(widget, cfg) is True
    assert ("setExclusiveZone", 0) in calls
    assert ("setMargins", (8, 10, 14, 12)) in calls
    assert ("setScope", "quinoa-hover-pill") in calls
    widget.close()


def test_layer_shell_backend_ctypes_blocks_bundled_pyqt6_qt_abi_mismatch(
    qapp: QApplication,
) -> None:
    """Guarded ctypes skips system libLayerShellQtInterface when PyQt6 uses bundled Qt6."""
    from quinoa.ui.layer_shell import LayerShellQtBackend

    loader_called: list[str] = []

    def _loader(name: str) -> object:
        loader_called.append(name)
        raise AssertionError("Should not load system library against bundled PyQt6 Qt6")

    backend = LayerShellQtBackend(
        platform_name="wayland",
        env={},
        python_bindings=None,
        probe_python_bindings=False,
        qt_lib_dir="/tmp/venv/lib/python3.13/site-packages/PyQt6/Qt6/lib",
        library_loader=_loader,
    )
    assert backend.is_available() is False
    assert loader_called == []


def test_layer_shell_backend_ctypes_activates_with_system_qt_and_wires_scope(
    qapp: QApplication,
) -> None:
    """Guarded ctypes activates on system Qt6, verifies symbols, and wires SurfaceConfig.namespace."""
    from quinoa.ui.layer_shell import (
        _SYMBOL_SET_ANCHORS,
        _SYMBOL_SET_EXCLUSIVE_ZONE,
        _SYMBOL_SET_KEYBOARD_INTERACTIVITY,
        _SYMBOL_SET_LAYER,
        _SYMBOL_SET_MARGINS,
        _SYMBOL_WINDOW_GET,
        LayerShellQtBackend,
    )

    calls: list[tuple[str, tuple[object, ...]]] = []

    def _make_fn(name: str, return_val: object = None):
        def _fn(*args: object) -> object:
            calls.append((name, args))
            return return_val

        return _fn

    fake_lib = type("FakeCDLL", (), {})()
    setattr(fake_lib, _SYMBOL_WINDOW_GET, _make_fn("get", 0xCAFE))
    setattr(fake_lib, _SYMBOL_SET_LAYER, _make_fn("setLayer"))
    setattr(fake_lib, _SYMBOL_SET_ANCHORS, _make_fn("setAnchors"))
    setattr(fake_lib, _SYMBOL_SET_EXCLUSIVE_ZONE, _make_fn("setExclusiveZone"))
    setattr(fake_lib, _SYMBOL_SET_KEYBOARD_INTERACTIVITY, _make_fn("setKeyboardInteractivity"))
    setattr(fake_lib, _SYMBOL_SET_MARGINS, _make_fn("setMargins"))

    scopes: list[tuple[object, str]] = []

    backend = LayerShellQtBackend(
        platform_name="wayland",
        env={},
        probe_python_bindings=False,
        qt_lib_dir="/usr/lib64",
        library_loader=lambda _name: fake_lib,
        scope_setter=lambda lw, ns: scopes.append((lw, ns)),
    )
    assert backend.is_available() is True

    widget = QWidget()
    cfg = SurfaceConfig(anchor=SurfaceAnchor.BOTTOM_LEFT, namespace="quinoa-custom-scope")
    assert backend.apply_surface(widget, cfg) is True
    assert any(name == "get" for name, _ in calls)
    assert any(name == "setLayer" for name, _ in calls)
    assert any(name == "setAnchors" for name, _ in calls)
    assert any(name == "setExclusiveZone" for name, _ in calls)
    assert any(name == "setKeyboardInteractivity" for name, _ in calls)
    assert any(name == "setMargins" for name, _ in calls)
    assert scopes == [(0xCAFE, "quinoa-custom-scope")]
    widget.close()


def test_create_surface_adapter_real_backend_falls_back_cleanly_on_bundled_pyqt6(
    qapp: QApplication,
) -> None:
    """Real create_surface_adapter(platform_name='wayland') never crashes on bundled PyQt6."""
    adapter = create_surface_adapter(platform_name="wayland", env={})
    # In this venv, PyQt6 bundles Qt6 and no LayerShellQt Python bindings are installed,
    # so the real backend must safely degrade to ToolWindowSurfaceAdapter.
    assert adapter.mode is SurfaceMode.TOOL_WINDOW_FALLBACK
    assert isinstance(adapter, ToolWindowSurfaceAdapter)


def test_hover_pill_preserves_amber_warning_and_elapsed_timer_from_countdown_to_recording(
    qapp: QApplication,
) -> None:
    """Returning from Auto-Stop Countdown to Recording preserves track warning and elapsed time."""
    from quinoa.audio.call_controller import CallState, CallStatus, CallStream
    from quinoa.ui.hover_pill import HoverPill, HoverPillState

    pill = HoverPill()
    warning = "Microphone disconnected — reconnecting"
    pill.show_recording(
        elapsed_seconds=95.0,
        mic_level=0.7,
        system_level=0.3,
        track_warning=warning,
    )
    assert pill.elapsed_text == "01:35"
    assert pill.current_track_warning == warning
    assert not pill.track_warning_dot.isHidden()

    # Transition to Auto-Stop Countdown
    pill.apply_call_status(
        CallStatus(
            state=CallState.AUTO_STOP_COUNTDOWN,
            call_active=False,
            should_prompt=False,
            prompt_dismissed=False,
            call_streams=(),
            primary_app_name=None,
            auto_stop_remaining_seconds=10.0,
        )
    )
    assert pill.state is HoverPillState.AUTO_STOP_COUNTDOWN

    # Return to Recording (e.g. Keep Recording or Call reconnect)
    stream = CallStream(stream_id=7, application_name="Google Chrome")
    pill.apply_call_status(
        CallStatus(
            state=CallState.RECORDING,
            call_active=True,
            should_prompt=False,
            prompt_dismissed=False,
            call_streams=(stream,),
            primary_app_name="Google Chrome",
        )
    )
    assert pill.state is HoverPillState.RECORDING
    assert pill.elapsed_text == "01:35"
    assert pill.current_track_warning == warning
    assert not pill.track_warning_dot.isHidden()
    assert pill.track_warning_dot.toolTip() == warning
    pill.close()


def test_hover_pill_error_state_displays_message_survives_poll_and_dismisses(
    qapp: QApplication,
) -> None:
    """Error state shows failure message, survives IDLE/CALL_ACTIVE polls, and dismisses cleanly."""
    from PyQt6.QtCore import QEventLoop, QTimer

    from quinoa.audio.call_controller import CallState, CallStatus, CallStream
    from quinoa.ui.hover_pill import HoverPill, HoverPillState

    pill = HoverPill(post_stop_duration_ms=40)
    pill.show_error("Save failed: No space left on device")

    assert pill.state is HoverPillState.ERROR
    assert pill.isVisible()
    assert pill.error_text == "Save failed: No space left on device"

    # Survives IDLE transition right after failed stop
    pill.apply_call_status(
        CallStatus(
            state=CallState.IDLE,
            call_active=False,
            should_prompt=False,
            prompt_dismissed=False,
            call_streams=(),
            primary_app_name=None,
        )
    )
    assert pill.state is HoverPillState.ERROR

    # Survives CALL_ACTIVE poll right after failed quick-start
    stream = CallStream(stream_id=9, application_name="Firefox")
    pill.apply_call_status(
        CallStatus(
            state=CallState.CALL_ACTIVE,
            call_active=True,
            should_prompt=True,
            prompt_dismissed=False,
            call_streams=(stream,),
            primary_app_name="Firefox",
        )
    )
    assert pill.state is HoverPillState.ERROR

    # Dismiss button hides immediately
    pill.error_dismiss_button.click()
    assert pill.state is HoverPillState.HIDDEN
    assert not pill.isVisible()

    # Auto-hides when timer elapses
    pill.show_error("No microphone available")
    loop = QEventLoop()
    QTimer.singleShot(120, loop.quit)
    loop.exec()
    assert pill.state is HoverPillState.HIDDEN
    pill.close()


def test_hover_pill_is_compact_draggable_and_preserves_custom_position(
    qapp: QApplication,
) -> None:
    """HoverPill stays compact, supports dragging, and ToolWindowSurfaceAdapter preserves custom_position."""
    from PyQt6.QtCore import QEvent, QPoint, QPointF
    from PyQt6.QtGui import QMouseEvent

    from quinoa.ui.hover_pill import HoverPill

    adapter = ToolWindowSurfaceAdapter()
    pill = HoverPill(surface_adapter=adapter)
    pill.show_call_prompt(meeting_title="Standup", app_name="Chrome")

    # Compact pill height (no chunky empty padding around single row)
    assert pill.sizeHint().height() <= 46

    emitted: list[tuple[int, int]] = []
    pill.position_changed.connect(lambda x, y: emitted.append((x, y)))

    pill.move(100, 100)
    press = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        QPointF(4, 4),
        QPointF(4, 4),
        QPointF(104, 104),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    pill.mousePressEvent(press)

    move = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(4, 4),
        QPointF(4, 4),
        QPointF(244, 184),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    pill.mouseMoveEvent(move)

    release = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        QPointF(4, 4),
        QPointF(4, 4),
        QPointF(244, 184),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    pill.mouseReleaseEvent(release)

    assert pill.custom_position == QPoint(240, 180)
    assert emitted == [(240, 180)]

    # Switching states / repositioning honors custom_position instead of snapping back to edge
    pill.show_recording(elapsed_seconds=5)
    assert pill.custom_position == QPoint(240, 180)
    pill.close()
