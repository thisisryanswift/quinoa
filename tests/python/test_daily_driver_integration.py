"""Regression tests for daily-driver Follow System Default, Hover Pill, tray, and autostart."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

# Headless platform for PyQt6 widgets.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QApplication, QWidget

import quinoa_audio
from quinoa.autostart import (
    AUTOSTART_DESKTOP_FILENAME,
    build_desktop_entry,
    get_autostart_path,
    is_autostart_enabled,
    set_autostart_enabled,
)
from quinoa.ui.hover_pill import HoverPillState

# ---------------------------------------------------------------------------
# Slice 1: XDG autostart desktop entry management
# ---------------------------------------------------------------------------


def test_autostart_path_uses_xdg_config_home_or_default_home(tmp_path: Path) -> None:
    """Autostart path honors XDG_CONFIG_HOME and falls back to ~/.config/autostart."""
    xdg_dir = tmp_path / "xdg-config"
    path_with_xdg = get_autostart_path(env={"XDG_CONFIG_HOME": str(xdg_dir)}, home=tmp_path)
    assert path_with_xdg == xdg_dir / "autostart" / AUTOSTART_DESKTOP_FILENAME

    path_default = get_autostart_path(env={}, home=tmp_path)
    assert path_default == tmp_path / ".config" / "autostart" / AUTOSTART_DESKTOP_FILENAME


def test_autostart_enable_and_disable_manages_desktop_entry(tmp_path: Path) -> None:
    """Enabling autostart writes a valid --minimized desktop entry; disabling removes it."""
    env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    expected_path = tmp_path / "cfg" / "autostart" / AUTOSTART_DESKTOP_FILENAME

    assert is_autostart_enabled(env=env) is False

    written = set_autostart_enabled(True, env=env, exec_command="/usr/bin/quinoa")
    assert written == expected_path
    assert expected_path.exists()
    assert is_autostart_enabled(env=env) is True

    content = expected_path.read_text(encoding="utf-8")
    assert "[Desktop Entry]" in content
    assert "Type=Application" in content
    assert "Name=Quinoa" in content
    assert "Exec=/usr/bin/quinoa --minimized" in content
    assert "X-GNOME-Autostart-enabled=true" in content

    removed = set_autostart_enabled(False, env=env)
    assert removed == expected_path
    assert not expected_path.exists()
    assert is_autostart_enabled(env=env) is False

    # Disabling again when already absent is a no-op
    set_autostart_enabled(False, env=env)
    assert is_autostart_enabled(env=env) is False


def test_autostart_build_desktop_entry_preserves_minimized_flag() -> None:
    """build_desktop_entry does not duplicate --minimized if already present."""
    entry = build_desktop_entry(exec_command="quinoa --minimized")
    assert "Exec=quinoa --minimized\n" in entry
    assert "--minimized --minimized" not in entry


def test_autostart_respects_hidden_or_disabled_flags(tmp_path: Path) -> None:
    """An existing desktop file with Hidden=true or X-GNOME-Autostart-enabled=false is disabled."""
    desktop_path = tmp_path / AUTOSTART_DESKTOP_FILENAME
    desktop_path.write_text("[Desktop Entry]\nType=Application\nHidden=true\n", encoding="utf-8")
    assert is_autostart_enabled(path=desktop_path) is False

    desktop_path.write_text(
        "[Desktop Entry]\nType=Application\nX-GNOME-Autostart-enabled=false\n",
        encoding="utf-8",
    )
    assert is_autostart_enabled(path=desktop_path) is False


def test_autostart_prefers_stable_installed_quinoa_over_transient_venv_executable(
    tmp_path: Path,
) -> None:
    """Autostart Exec resolution prefers a stable installed quinoa binary over transient venv paths."""
    from quinoa.autostart import resolve_exec_command

    venv_bin = tmp_path / "worktrees" / "session" / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_quinoa = venv_bin / "quinoa"
    venv_quinoa.write_text("#!/bin/sh\n", encoding="utf-8")
    venv_quinoa.chmod(0o755)
    venv_python = venv_bin / "python"
    venv_python.write_text("#!/bin/sh\n", encoding="utf-8")
    venv_python.chmod(0o755)

    stable_bin = tmp_path / "home" / ".local" / "bin"
    stable_bin.mkdir(parents=True)
    stable_quinoa = stable_bin / "quinoa"
    stable_quinoa.write_text("#!/bin/sh\n", encoding="utf-8")
    stable_quinoa.chmod(0o755)

    # Even when .venv/bin appears first in PATH, prefer the stable ~/.local/bin/quinoa launcher
    env_with_both = {
        "PATH": f"{venv_bin}:{stable_bin}",
        "VIRTUAL_ENV": str(tmp_path / "worktrees" / "session" / ".venv"),
    }
    cmd = resolve_exec_command(
        env=env_with_both,
        home=tmp_path / "home",
        executable=str(venv_python),
    )
    assert cmd == str(stable_quinoa)

    # Even when PATH only contains the venv, still find stable ~/.local/bin/quinoa
    env_venv_only = {
        "PATH": str(venv_bin),
        "VIRTUAL_ENV": str(tmp_path / "worktrees" / "session" / ".venv"),
    }
    cmd_from_home = resolve_exec_command(
        env=env_venv_only,
        home=tmp_path / "home",
        executable=str(venv_python),
    )
    assert cmd_from_home == str(stable_quinoa)

    # When no stable binary exists anywhere, fall back to PATH quinoa, then python -m quinoa.main
    stable_quinoa.unlink()
    cmd_fallback_venv = resolve_exec_command(
        env=env_venv_only,
        home=tmp_path / "home",
        executable=str(venv_python),
        standard_bin_dirs=(),
    )
    assert cmd_fallback_venv == str(venv_quinoa)

    venv_quinoa.unlink()
    cmd_fallback_python = resolve_exec_command(
        env=env_venv_only,
        home=tmp_path / "home",
        executable=str(venv_python),
        standard_bin_dirs=(),
    )
    assert cmd_fallback_python == f"{venv_python} -m quinoa.main"


# ---------------------------------------------------------------------------
# Slice 2: Follow System Default, no A2DP false blocking, track-disconnected amber
# ---------------------------------------------------------------------------


@pytest.fixture
def qapp() -> QApplication:
    """Provide a headless QApplication for Qt widget tests."""
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication([])
    return app


class _InMemoryConfig:
    def __init__(self, initial: dict[str, object] | None = None) -> None:
        self._data: dict[str, object] = dict(initial or {})

    def get(self, key: str, default: object = None) -> object:
        return self._data.get(key, default)

    def set(self, key: str, value: object) -> None:
        self._data[key] = value


def _make_device(
    device_id: str,
    name: str,
    *,
    device_type: object = quinoa_audio.DeviceType.Microphone,
    is_bluetooth: bool = False,
    is_default: bool = False,
    bluetooth_profile: str | None = None,
) -> object:
    return quinoa_audio.Device(
        device_id,
        name,
        device_type,
        is_bluetooth,
        48000,
        1,
        is_default,
        bluetooth_profile,
    )


def _build_middle_panel(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    devices: list[object],
    *,
    cfg: _InMemoryConfig | None = None,
):
    from quinoa.ui import middle_panel as mp

    store = cfg or _InMemoryConfig(
        {
            "output_dir": str(tmp_path),
            "mic_device_id": None,
            "auto_transcribe": False,
        }
    )
    monkeypatch.setattr(mp, "config", store)
    monkeypatch.setattr(mp.quinoa_audio, "list_devices", lambda: devices)
    monitor = MagicMock()
    monitor.poll.return_value = []
    monitor.poll_stream_events.return_value = []
    monkeypatch.setattr(mp.quinoa_audio, "subscribe_device_changes", lambda: monitor)

    db = MagicMock()
    db.get_frequent_speakers.return_value = []
    db.get_notes.return_value = ""
    db.get_transcript.return_value = None
    db.get_enhanced_notes.return_value = ""
    db.get_current_meeting.return_value = None
    db.get_calendar_event.return_value = None
    db.get_calendar_event_notes.return_value = ""

    panel = mp.MiddlePanel(db=db)
    return panel, store, db, monitor


def test_middle_panel_defaults_to_follow_system_default_and_starts_with_none_mic_id(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """MiddlePanel selects Follow System Default (mic_device_id=None) by default."""
    from quinoa.ui import middle_panel as mp

    devices = [
        _make_device("usb_mic", "USB Desk Mic", is_default=True),
        _make_device("laptop_mic", "Built-in Mic", is_default=False),
    ]
    panel, _store, db, _monitor = _build_middle_panel(monkeypatch, tmp_path, devices)

    captured_configs: list[object] = []
    fake_session = MagicMock()
    fake_session.poll_events.return_value = []

    def fake_start_recording(rec_cfg: object) -> object:
        captured_configs.append(rec_cfg)
        return fake_session

    monkeypatch.setattr(mp.quinoa_audio, "start_recording", fake_start_recording)

    try:
        assert panel.mic_combo.currentData() is None
        assert "Follow System Default" in panel.mic_combo.currentText()
        assert panel.record_btn.isEnabled() is True

        panel.toggle_recording()

        assert panel.is_recording is True
        assert len(captured_configs) == 1
        assert captured_configs[0].mic_device_id is None  # type: ignore[attr-defined]
        assert db.add_recording.call_count == 1
        assert db.add_recording.call_args.kwargs["mic_device_id"] is None
    finally:
        panel.stop_recording_for_shutdown()
        panel.stop_device_monitor()


def test_middle_panel_manual_mic_override_and_switch_back_to_follow_default(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Manual device override is preserved and can switch back to Follow System Default live."""
    from quinoa.ui import middle_panel as mp

    devices = [
        _make_device("usb_mic", "USB Desk Mic", is_default=True),
        _make_device("laptop_mic", "Built-in Mic", is_default=False),
    ]
    cfg = _InMemoryConfig(
        {
            "output_dir": str(tmp_path),
            "mic_device_id": "usb_mic",
            "auto_transcribe": False,
        }
    )
    panel, store, _db, _monitor = _build_middle_panel(monkeypatch, tmp_path, devices, cfg=cfg)

    fake_session = MagicMock()
    fake_session.poll_events.return_value = []
    captured_configs: list[object] = []

    def _fake_start(rec_cfg: object) -> object:
        captured_configs.append(rec_cfg)
        return fake_session

    monkeypatch.setattr(mp.quinoa_audio, "start_recording", _fake_start)

    try:
        assert panel.mic_combo.currentData() == "usb_mic"
        panel.toggle_recording()
        assert captured_configs[0].mic_device_id == "usb_mic"  # type: ignore[attr-defined]

        # Switch mid-recording back to Follow System Default (index 0, data=None)
        panel.mic_combo.setCurrentIndex(0)
        assert panel.mic_combo.currentData() is None
        assert store.get("mic_device_id") is None
        fake_session.switch_mic.assert_called_once_with(None)
    finally:
        panel.stop_recording_for_shutdown()
        panel.stop_device_monitor()


def test_middle_panel_does_not_block_on_bluetooth_a2dp_when_default_mic_works(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Follow System Default skips A2DP warning when default mic works; manual A2DP override warns."""
    from PyQt6.QtWidgets import QMessageBox

    from quinoa.ui import middle_panel as mp

    devices = [
        _make_device("usb_mic", "USB Desk Mic", is_default=True),
        _make_device(
            "bt_headset",
            "Sony WH-1000XM5",
            is_bluetooth=True,
            is_default=False,
            bluetooth_profile="a2dp-sink",
        ),
    ]
    panel, _store, _db, _monitor = _build_middle_panel(monkeypatch, tmp_path, devices)

    fake_session = MagicMock()
    fake_session.poll_events.return_value = []
    monkeypatch.setattr(mp.quinoa_audio, "start_recording", lambda _cfg: fake_session)
    mock_qmb = MagicMock()
    mock_qmb.StandardButton = QMessageBox.StandardButton
    monkeypatch.setattr(mp, "QMessageBox", mock_qmb)

    try:
        # Follow System Default never blocks when a working default mic exists
        panel.toggle_recording()
        assert panel.is_recording is True
        assert mock_qmb.warning.call_count == 0
        panel.toggle_recording()

        # Explicitly selecting a manual Bluetooth A2DP mic MUST warn even if another mic exists
        bt_idx = panel.mic_combo.findData("bt_headset")
        assert bt_idx >= 0
        panel.mic_combo.setCurrentIndex(bt_idx)

        mock_qmb.warning.return_value = QMessageBox.StandardButton.No
        panel.toggle_recording()
        assert panel.is_recording is False
        assert mock_qmb.warning.call_count == 1

        mock_qmb.warning.return_value = QMessageBox.StandardButton.Yes
        panel.toggle_recording()
        assert panel.is_recording is True
        assert mock_qmb.warning.call_count == 2
    finally:
        panel.stop_recording_for_shutdown()
        panel.stop_device_monitor()


def test_middle_panel_track_disconnected_surfaces_amber_status_and_recovers(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """track_disconnected emits amber warning and clears on track_connected."""
    from quinoa.ui import middle_panel as mp

    devices = [_make_device("usb_mic", "USB Desk Mic", is_default=True)]
    panel, _store, _db, _monitor = _build_middle_panel(monkeypatch, tmp_path, devices)

    warnings: list[str | None] = []
    panel.track_warning_changed.connect(warnings.append)

    fake_session = MagicMock()
    fake_session.poll_events.return_value = []
    monkeypatch.setattr(mp.quinoa_audio, "start_recording", lambda _cfg: fake_session)

    try:
        panel.toggle_recording()
        assert panel.is_recording is True

        fake_session.poll_events.return_value = [
            SimpleNamespace(
                type_="track_disconnected",
                track="mic",
                connected=False,
                message="Bluetooth A2DP to HFP profile switch",
                device_id=None,
            )
        ]
        panel._poll_recording_events()

        assert warnings[-1] is not None
        assert "Bluetooth A2DP to HFP profile switch" in warnings[-1]
        assert "#f39c12" in panel.status_label.styleSheet()

        fake_session.poll_events.return_value = [
            SimpleNamespace(
                type_="track_connected",
                track="mic",
                connected=True,
                message=None,
                device_id="bt_headset_hfp",
            )
        ]
        panel._poll_recording_events()

        assert warnings[-1] is None
        assert panel.status_label.styleSheet() == ""
    finally:
        panel.stop_recording_for_shutdown()
        panel.stop_device_monitor()


# ---------------------------------------------------------------------------
# Slice 3: MainWindow + CallController + HoverPill + NotificationWorker + Tray
# ---------------------------------------------------------------------------


class _FakeCalendarPanel(QWidget):
    meeting_selected = pyqtSignal(str)
    recording_selected = pyqtSignal(str)
    search_result_selected = pyqtSignal(str, str)
    new_meeting_requested = pyqtSignal()
    settings_requested = pyqtSignal()
    meeting_renamed = pyqtSignal(str, str)

    def __init__(self, db: object | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.db = db
        self.selected_meetings: list[str] = []

    def refresh(self) -> None:
        pass

    def select_meeting(self, rec_id: str) -> bool:
        self.selected_meetings.append(rec_id)
        return True


class _FakeRightPanel(QWidget):
    citation_clicked = pyqtSignal(str)

    def __init__(self, db: object | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.db = db

    def set_file_search(self, manager: object) -> None:
        pass

    def set_enabled(self, enabled: bool) -> None:
        pass

    def set_viewing_context(self, ctx: object) -> None:
        pass

    def cleanup(self, timeout_ms: int = 2000) -> tuple[bool, None]:
        return True, None


class _FakeTrayManager(QObject):
    message_clicked = pyqtSignal()
    start_recording_requested = pyqtSignal(str)

    def __init__(self, parent_window: QWidget | None = None) -> None:
        super().__init__(parent_window)
        self._parent_window = parent_window
        self._visible = True
        self.recording_states: list[bool] = []
        self.messages: list[tuple[str, str]] = []

    def setup(self) -> bool:
        return True

    def is_visible(self) -> bool:
        return self._visible

    def set_recording_state(self, is_recording: bool) -> None:
        self.recording_states.append(is_recording)

    def show_message(self, title: str, message: str, *args: object, **kwargs: object) -> None:
        self.messages.append((title, message))

    def cleanup(self) -> None:
        pass


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeNotificationWorker(QObject):
    notify = pyqtSignal(str, str, int)
    recording_reminder = pyqtSignal(str, str)

    def __init__(
        self,
        db: object,
        parent: object | None = None,
    ) -> None:
        super().__init__()
        self.db = db
        self.call_detected_updates: list[bool] = []
        self.recording_state_updates: list[bool] = []

    def set_call_detected(self, detected: bool) -> None:
        self.call_detected_updates.append(detected)

    def set_recording_state(self, is_recording: bool) -> None:
        self.recording_state_updates.append(is_recording)

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def wait(self, _ms: int = 0) -> bool:
        return True


def _build_integrated_main_window(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    meetings: list[dict[str, object]] | None = None,
    wall_now: datetime | None = None,
    auto_transcribe: bool = True,
    api_key: str = "test-api-key",
):
    from quinoa.audio import call_controller as cc
    from quinoa.ui import main_window as mw
    from quinoa.ui import middle_panel as mp

    store = _InMemoryConfig(
        {
            "output_dir": str(tmp_path),
            "mic_device_id": None,
            "auto_transcribe": auto_transcribe,
            "api_key": api_key,
            "call_ignore_list": ["obs"],
        }
    )
    clock = _FakeClock()
    now_dt = wall_now or datetime(2026, 12, 1, 15, 0, tzinfo=UTC)

    monkeypatch.setattr(mw, "config", store)
    monkeypatch.setattr(mp, "config", store)
    monkeypatch.setattr(
        mw,
        "CallController",
        lambda **kwargs: cc.CallController(
            config_store=store,
            monotonic_clock=clock,
            wall_clock=lambda: now_dt,
            **kwargs,
        ),
    )

    devices = [_make_device("usb_mic", "USB Desk Mic", is_default=True)]
    monkeypatch.setattr(mp.quinoa_audio, "list_devices", lambda: devices)

    monitor = quinoa_audio.subscribe_device_changes()
    monkeypatch.setattr(mp.quinoa_audio, "subscribe_device_changes", lambda: monitor)

    fake_session = MagicMock()
    fake_session.poll_events.return_value = []
    started_configs: list[object] = []

    def _fake_start(rec_cfg: object) -> object:
        started_configs.append(rec_cfg)
        return fake_session

    monkeypatch.setattr(mp.quinoa_audio, "start_recording", _fake_start)

    db = MagicMock()
    db.get_frequent_speakers.return_value = []
    db.get_notes.return_value = ""
    db.get_transcript.return_value = None
    db.get_enhanced_notes.return_value = ""
    db.get_current_meeting.return_value = None
    db.get_calendar_event.return_value = None
    db.get_calendar_event_notes.return_value = ""
    db.get_recording.return_value = None
    db.get_event_for_recording.return_value = None
    db.get_todays_calendar_events.return_value = meetings or []

    monkeypatch.setattr(mw, "Database", lambda: db)
    monkeypatch.setattr(mw, "TranscriptionManager", lambda _db, _parent: MagicMock())
    monkeypatch.setattr(mw, "calendar_is_authenticated", lambda: True)
    monkeypatch.setattr(mw, "CalendarSyncWorker", lambda _db: MagicMock())
    monkeypatch.setattr(mw, "NotificationWorker", _FakeNotificationWorker)
    monkeypatch.setattr(mw, "CompressionWorker", lambda _db: MagicMock())
    monkeypatch.setattr(mw, "CalendarPanel", _FakeCalendarPanel)
    monkeypatch.setattr(mw, "RightPanel", _FakeRightPanel)
    monkeypatch.setattr(mw, "TrayIconManager", _FakeTrayManager)

    window = mw.MainWindow()
    return window, store, db, monitor, fake_session, started_configs, clock


def test_hover_pill_main_window_full_call_recording_sync_and_post_stop(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """End-to-end Call -> Hover Pill Record -> amber dropout -> Auto-Stop -> Post-Stop."""
    from quinoa.ui import middle_panel as mp

    wall_now = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
    meetings: list[dict[str, object]] = [
        {
            "event_id": "evt-weekly-sync",
            "title": "Weekly Sync",
            "start_time": (wall_now - timedelta(minutes=2)).isoformat(),
            "end_time": (wall_now + timedelta(minutes=28)).isoformat(),
            "hidden": 0,
            "recording_id": None,
        }
    ]
    window, _store, db, monitor, fake_session, started_configs, clock = (
        _build_integrated_main_window(monkeypatch, tmp_path, meetings=meetings, wall_now=wall_now)
    )
    modal_dialog = MagicMock()
    monkeypatch.setattr(mp, "MeetingSelectionDialog", modal_dialog)

    try:
        # 1. External app opens mic -> debounce -> Call detected
        monitor.inject_stream_started(101, application_name="Google Chrome")
        window._poll_call_lifecycle()
        assert window.hover_pill.state is HoverPillState.HIDDEN

        clock.advance(3.1)
        window._poll_call_lifecycle()
        assert window.hover_pill.state is HoverPillState.CALL_PROMPT
        assert window.hover_pill.prompt_title == "Weekly Sync"
        assert window._notification_worker is not None
        assert window._notification_worker.call_detected_updates[-1] is True

        # 2. Click Record on Hover Pill -> zero-friction auto-link, no modal dialog
        window.hover_pill.record_button.click()
        assert modal_dialog.call_count == 0
        assert window.middle_panel.is_recording is True
        assert window.hover_pill.state is HoverPillState.RECORDING
        assert started_configs[0].mic_device_id is None
        db.link_recording_to_event.assert_called_once()
        assert db.link_recording_to_event.call_args.args[0] == "evt-weekly-sync"

        # 3. Track disconnect -> MiddlePanel tracks warning; reconnect -> clears
        fake_session.poll_events.return_value = [
            SimpleNamespace(
                type_="track_disconnected",
                track="mic",
                connected=False,
                message="Bluetooth switch",
                device_id=None,
            )
        ]
        window.middle_panel._poll_recording_events()
        assert window.middle_panel.current_track_warning is not None

        fake_session.poll_events.return_value = [
            SimpleNamespace(
                type_="track_connected",
                track="mic",
                connected=True,
                message=None,
                device_id="bt_hfp",
            )
        ]
        window.middle_panel._poll_recording_events()
        assert window.middle_panel.current_track_warning is None

        # 4. Call ends -> Auto-Stop Countdown -> Keep Recording cancels it
        monitor.inject_stream_ended(101)
        window._poll_call_lifecycle()
        assert window.hover_pill.state is HoverPillState.AUTO_STOP_COUNTDOWN

        window.hover_pill.keep_recording_button.click()
        assert window.hover_pill.state is HoverPillState.RECORDING
        assert window.middle_panel.is_recording is True

        # 5. New Call stream ends -> Auto-Stop Countdown expires -> stops & shows Post-Stop
        monitor.inject_stream_started(102, application_name="Google Chrome")
        window._poll_call_lifecycle()
        monitor.inject_stream_ended(102)
        window._poll_call_lifecycle()
        assert window.hover_pill.state is HoverPillState.AUTO_STOP_COUNTDOWN

        clock.advance(15.5)
        window._poll_call_lifecycle()
        # Deferred via QTimer.singleShot(0, ...) — does not mutate CallController inside tick()
        assert window.middle_panel.is_recording is True
        qapp.processEvents()
        assert window.middle_panel.is_recording is False
        assert window.middle_panel._auto_transcribe_timer.isActive() is True
        assert window.hover_pill.state is HoverPillState.POST_STOP
        assert "Saved" in window.hover_pill.post_stop_text
        assert "Transcribing" in window.hover_pill.post_stop_text

        # 6. Click Open on Post-Stop confirmation -> shows MainWindow and hides Hover Pill
        window.hide()
        window.hover_pill.open_button.click()
        assert window.hover_pill.state is HoverPillState.HIDDEN
        assert window.isVisible() is True
    finally:
        window.request_quit()


def test_hover_pill_ignore_app_and_dismiss_flow(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Ignore app persists to call_ignore_list; Dismiss hides prompt for remainder of Call."""
    window, store, _db, monitor, _fake_session, _configs, clock = _build_integrated_main_window(
        monkeypatch, tmp_path
    )
    try:
        monitor.inject_stream_started(201, application_name="Zoom")
        window._poll_call_lifecycle()
        clock.advance(3.1)
        window._poll_call_lifecycle()
        assert window.hover_pill.state is HoverPillState.CALL_PROMPT

        window.hover_pill.ignore_app_button.click()
        assert window.hover_pill.state is HoverPillState.HIDDEN
        ignored = store.get("call_ignore_list", [])
        assert isinstance(ignored, list)
        assert "Zoom" in ignored

        monitor.inject_stream_started(202, application_name="Firefox")
        window._poll_call_lifecycle()
        clock.advance(3.1)
        window._poll_call_lifecycle()
        assert window.hover_pill.state is HoverPillState.CALL_PROMPT

        window.hover_pill.dismiss_button.click()
        assert window.hover_pill.state is HoverPillState.HIDDEN
    finally:
        window.request_quit()


def test_hover_pill_shows_error_on_stop_finalization_failure_instead_of_saved(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Failed stop_recording (e.g. disk full) shows ERROR on Hover Pill, never 'Saved · Transcribing…'."""
    window, _store, _db, monitor, fake_session, _configs, clock = _build_integrated_main_window(
        monkeypatch, tmp_path
    )
    try:
        window.hide()
        monitor.inject_stream_started(301, application_name="Google Chrome")
        window._poll_call_lifecycle()
        clock.advance(3.1)
        window._poll_call_lifecycle()
        window.hover_pill.record_button.click()
        assert window.middle_panel.is_recording is True
        assert window.hover_pill.state is HoverPillState.RECORDING

        fake_session.stop.side_effect = RuntimeError("No space left on device")
        window.hover_pill.stop_button.click()

        assert window.middle_panel.is_recording is False
        assert window.hover_pill.state is HoverPillState.ERROR
        assert "No space left on device" in window.hover_pill.error_text
        assert "Saved" not in window.hover_pill.error_text
        assert "Transcribing" not in window.hover_pill.error_text
    finally:
        window.request_quit()


def test_hover_pill_surfaces_quick_start_failure_error(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Failed start_recording_quick surfaces a clear error on the Hover Pill instead of failing silently."""
    from quinoa.ui import middle_panel as mp

    window, _store, _db, monitor, _fake_session, _configs, clock = _build_integrated_main_window(
        monkeypatch, tmp_path
    )
    try:
        window.hide()
        monitor.inject_stream_started(302, application_name="Google Chrome")
        window._poll_call_lifecycle()
        clock.advance(3.1)
        window._poll_call_lifecycle()
        assert window.hover_pill.state is HoverPillState.CALL_PROMPT

        def _failing_start(_cfg: object) -> object:
            raise RuntimeError("PipeWire stream refused")

        monkeypatch.setattr(mp.quinoa_audio, "start_recording", _failing_start)
        window.hover_pill.record_button.click()

        assert window.middle_panel.is_recording is False
        assert window.hover_pill.state is HoverPillState.ERROR
        assert "PipeWire stream refused" in window.hover_pill.error_text

        # Subsequent call lifecycle poll must not immediately clobber the error banner
        window._poll_call_lifecycle()
        assert window.hover_pill.state is HoverPillState.ERROR
    finally:
        window.request_quit()


def test_close_minimizes_to_tray_keeping_call_detection_alive_while_quit_stops_it(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Closing MainWindow minimizes to tray with Call polling active; Quit stops it."""
    window, _store, _db, _monitor, _fake_session, _configs, _clock = _build_integrated_main_window(
        monkeypatch, tmp_path
    )
    try:
        window.show()
        assert window._call_poll_timer.isActive() is True

        close_event = QCloseEvent()
        window.closeEvent(close_event)

        assert not close_event.isAccepted()
        assert window.isVisible() is False
        assert window._call_poll_timer.isActive() is True
        assert window._shutdown_started is False

        window.request_quit()
        assert window._shutdown_started is True
        assert window._call_poll_timer.isActive() is False
        assert window.hover_pill.state is HoverPillState.HIDDEN
    finally:
        if not window._shutdown_started:
            window.request_quit()


def test_cli_minimized_flag_and_start_minimized_helper() -> None:
    """--minimized CLI flag always starts minimized even if StatusNotifier tray is not ready yet."""
    from quinoa.main import parse_args, should_start_minimized

    args = parse_args(["--minimized"])
    assert args.minimized is True
    assert should_start_minimized(args.minimized, tray_visible=True) is True
    assert should_start_minimized(args.minimized, tray_visible=False) is True
    assert should_start_minimized(False, tray_visible=True) is False


def test_minimized_startup_handles_plasma_tray_race_with_bounded_retry(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """--minimized disables quitOnLastWindowClosed, keeps window hidden, and retries tray setup."""
    from PyQt6.QtCore import QEventLoop, QTimer

    from quinoa.main import configure_startup_window

    window, _store, _db, _monitor, _fake_session, _configs, _clock = _build_integrated_main_window(
        monkeypatch, tmp_path
    )
    original_quit_on_close = qapp.quitOnLastWindowClosed()
    qapp.setQuitOnLastWindowClosed(True)

    attempts = {"count": 0}
    window.tray_manager._visible = False

    def _delayed_setup() -> bool:
        attempts["count"] += 1
        if attempts["count"] >= 3:
            window.tray_manager._visible = True
            return True
        return False

    window.tray_manager.setup = _delayed_setup

    try:
        configure_startup_window(
            qapp,
            window,
            minimized=True,
            tray_retry_interval_ms=10,
            tray_max_retries=6,
        )
        assert qapp.quitOnLastWindowClosed() is False
        assert window.isVisible() is False
        assert window._tray_retry_timer.isActive() is True

        loop = QEventLoop()
        QTimer.singleShot(120, loop.quit)
        loop.exec()

        assert attempts["count"] == 3
        assert window.tray_manager.is_visible() is True
        assert window._tray_retry_timer.isActive() is False
        assert window.isVisible() is False
    finally:
        qapp.setQuitOnLastWindowClosed(original_quit_on_close)
        window.request_quit()


def test_tray_retry_timer_is_bounded_when_tray_never_becomes_available(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Tray readiness retry stops cleanly after max_retries if tray never appears."""
    from PyQt6.QtCore import QEventLoop, QTimer

    window, _store, _db, _monitor, _fake_session, _configs, _clock = _build_integrated_main_window(
        monkeypatch, tmp_path
    )
    attempts = {"count": 0}
    window.tray_manager._visible = False

    def _always_fail() -> bool:
        attempts["count"] += 1
        return False

    window.tray_manager.setup = _always_fail

    try:
        ready = window.ensure_tray_ready(retry_interval_ms=10, max_retries=3)
        assert ready is False
        assert window._tray_retry_timer.isActive() is True

        loop = QEventLoop()
        QTimer.singleShot(120, loop.quit)
        loop.exec()

        assert attempts["count"] == 3
        assert window._tray_retry_timer.isActive() is False
    finally:
        window.request_quit()


# ---------------------------------------------------------------------------
# Slice 4: Settings UI for 'Start minimized on login' and Call Ignore List
# ---------------------------------------------------------------------------


def _build_settings_dialog(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    autostart_path: Path,
    call_ignore_list: list[str] | None = None,
):
    from quinoa.ui import settings_dialog as sd

    out_dir = tmp_path / "recordings"
    out_dir.mkdir(exist_ok=True)
    store = _InMemoryConfig(
        {
            "api_key": "test-api-key",
            "output_dir": str(out_dir),
            "gemini_model": "gemini-2.5-flash",
            "cached_gemini_models": ["gemini-2.5-flash"],
            "file_search_enabled": False,
            "auto_transcribe": True,
            "notifications_enabled": True,
            "recording_reminder_enabled": True,
            "notify_video_only": True,
            "reminder_grace_period_minutes": 2,
            "call_ignore_list": (
                list(call_ignore_list) if call_ignore_list is not None else ["obs", "whisper"]
            ),
        }
    )
    monkeypatch.setattr(sd, "config", store)
    monkeypatch.setattr(sd, "is_authenticated", lambda: False)

    # Prevent background Gemini API fetch during unit tests
    class _NoopWorker:
        models_fetched = MagicMock()

        def __init__(self, _api_key: str) -> None:
            pass

        def start(self) -> None:
            pass

        def isRunning(self) -> bool:
            return False

    monkeypatch.setattr(sd, "_ModelFetchWorker", _NoopWorker)

    dialog = sd.SettingsDialog(autostart_path=autostart_path)
    return dialog, store


def test_settings_dialog_start_minimized_autostart_toggle(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SettingsDialog toggles the XDG autostart desktop entry on save."""
    autostart_file = tmp_path / "autostart" / AUTOSTART_DESKTOP_FILENAME

    dialog1, _store1 = _build_settings_dialog(monkeypatch, tmp_path, autostart_path=autostart_file)
    try:
        assert dialog1.start_minimized_checkbox.isChecked() is False
        dialog1.start_minimized_checkbox.setChecked(True)
        dialog1.save_settings()
    finally:
        dialog1.close()

    assert autostart_file.exists()
    assert is_autostart_enabled(path=autostart_file) is True
    assert "--minimized" in autostart_file.read_text(encoding="utf-8")

    dialog2, _store2 = _build_settings_dialog(monkeypatch, tmp_path, autostart_path=autostart_file)
    try:
        assert dialog2.start_minimized_checkbox.isChecked() is True
        dialog2.start_minimized_checkbox.setChecked(False)
        dialog2.save_settings()
    finally:
        dialog2.close()

    assert not autostart_file.exists()
    assert is_autostart_enabled(path=autostart_file) is False


def test_settings_dialog_call_ignore_list_add_dedupe_remove_and_persist(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SettingsDialog edits and persists the Call Ignore List with case-insensitive dedupe."""
    autostart_file = tmp_path / "autostart" / AUTOSTART_DESKTOP_FILENAME
    dialog, store = _build_settings_dialog(
        monkeypatch,
        tmp_path,
        autostart_path=autostart_file,
        call_ignore_list=["obs", "whisper"],
    )
    try:
        assert dialog.get_call_ignore_list() == ["obs", "whisper"]

        # Add a new app with surrounding whitespace
        dialog.ignore_app_input.setText("  Discord  ")
        dialog.add_ignore_app_btn.click()
        assert dialog.ignore_app_input.text() == ""
        assert dialog.get_call_ignore_list() == ["obs", "whisper", "Discord"]

        # Case-insensitive duplicate is ignored
        dialog.ignore_app_input.setText("OBS")
        dialog.add_ignore_app_btn.click()
        assert dialog.get_call_ignore_list() == ["obs", "whisper", "Discord"]

        # Remove 'whisper'
        dialog.call_ignore_list_widget.setCurrentRow(1)
        dialog.remove_ignore_app_btn.click()
        assert dialog.get_call_ignore_list() == ["obs", "Discord"]

        dialog.save_settings()
        assert store.get("call_ignore_list") == ["obs", "Discord"]
    finally:
        dialog.close()


def test_settings_save_reconciles_call_controller_ignore_list_immediately(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Saving Settings immediately syncs Call Ignore List to CallController and Hover Pill."""
    from quinoa.audio.call_controller import CallState
    from quinoa.ui import main_window as mw
    from quinoa.ui import settings_dialog as sd

    autostart_file = tmp_path / "autostart" / AUTOSTART_DESKTOP_FILENAME
    window, store, _db, monitor, _fake_session, _configs, clock = _build_integrated_main_window(
        monkeypatch, tmp_path
    )
    monkeypatch.setattr(sd, "config", store)
    monkeypatch.setattr(sd, "is_authenticated", lambda: False)

    class _NoopWorker:
        models_fetched = MagicMock()

        def __init__(self, _api_key: str) -> None:
            pass

        def start(self) -> None:
            pass

        def isRunning(self) -> bool:
            return False

    monkeypatch.setattr(sd, "_ModelFetchWorker", _NoopWorker)

    # Make MainWindow._open_settings() use our autostart_file and drive save_settings() via exec()
    actions: list[str] = []

    class _ScriptedSettingsDialog(sd.SettingsDialog):
        def __init__(self, parent=None) -> None:
            super().__init__(parent, autostart_path=autostart_file)

        def exec(self) -> int:
            action = actions.pop(0)
            if action == "add_chrome":
                self.ignore_app_input.setText("Google Chrome")
                self.add_ignore_app_btn.click()
            elif action == "remove_obs":
                for idx in range(self.call_ignore_list_widget.count()):
                    item = self.call_ignore_list_widget.item(idx)
                    if item is not None and item.text().lower() == "obs":
                        self.call_ignore_list_widget.setCurrentRow(idx)
                        self.remove_ignore_app_btn.click()
                        break
            self.save_settings()
            return 1

    monkeypatch.setattr(mw, "SettingsDialog", _ScriptedSettingsDialog)

    try:
        # Both an active Chrome Call and an ignored OBS stream are open
        monitor.inject_stream_started(401, application_name="Google Chrome")
        monitor.inject_stream_started(402, application_name="obs")
        window._poll_call_lifecycle()
        clock.advance(3.1)
        window._poll_call_lifecycle()
        assert window.call_controller.state is CallState.CALL_ACTIVE
        assert window.hover_pill.state is HoverPillState.CALL_PROMPT

        # Adding Google Chrome in Settings immediately clears the active Call prompt
        actions.append("add_chrome")
        window._open_settings()
        assert window.call_controller.state is CallState.IDLE
        assert window.hover_pill.state is HoverPillState.HIDDEN

        # Removing OBS in Settings immediately reconciles the observed OBS stream
        actions.append("remove_obs")
        window._open_settings()
        assert window.call_controller.state is CallState.DEBOUNCING
        clock.advance(3.1)
        window._poll_call_lifecycle()
        assert window.call_controller.state is CallState.CALL_ACTIVE
        assert window.hover_pill.state is HoverPillState.CALL_PROMPT
    finally:
        window.request_quit()


def test_minimized_tray_retry_exhaustion_shows_window_and_enables_quit_on_close(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """If StatusNotifier never appears under --minimized, show the window so it isn't invisible."""
    from quinoa.main import configure_startup_window

    window, _store, _db, _monitor, _fake_session, _configs, _clock = _build_integrated_main_window(
        monkeypatch, tmp_path
    )
    window.tray_manager._visible = False
    window.tray_manager.setup = MagicMock(return_value=False)
    shown_maximized: list[bool] = []
    monkeypatch.setattr(window, "showMaximized", lambda: shown_maximized.append(True))

    try:
        configure_startup_window(
            qapp,
            window,
            minimized=True,
            tray_retry_interval_ms=10,
            tray_max_retries=2,
        )
        assert qapp.quitOnLastWindowClosed() is False
        assert shown_maximized == []

        window._retry_tray_setup()
        assert shown_maximized == []
        assert qapp.quitOnLastWindowClosed() is False

        # Exhausting retries falls back to showing the window and enabling quit-on-close
        window._retry_tray_setup()
        assert shown_maximized == [True]
        assert qapp.quitOnLastWindowClosed() is True
        assert not window._tray_retry_timer.isActive()
    finally:
        qapp.setQuitOnLastWindowClosed(True)
        window.request_quit()
