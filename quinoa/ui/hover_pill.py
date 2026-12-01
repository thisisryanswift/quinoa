"""Compact, non-focus-stealing Hover Pill widget (ADR 0003, GLOSSARY.md).

Supports the four visible Hover Pill states:
1. Call prompt: matched Meeting title (or 'Call detected'), [Record], [Dismiss], [Ignore app].
2. Active Recording: live elapsed timer, mini VU indicator, amber track-disconnected dot, [Stop], [Notes].
3. Auto-Stop Countdown: 'Call ended — stopping in Ns', [Keep Recording], [Stop Now].
4. Post-stop confirmation: 5-second 'Saved · Transcribing… [Open]' state before hiding.
"""

from __future__ import annotations

import logging
import math
from enum import Enum

from PyQt6.QtCore import QPoint, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QMouseEvent, QPainter, QPaintEvent
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QWidget,
)

from quinoa.audio.call_controller import CallState, CallStatus, MeetingLink
from quinoa.constants import HOVER_PILL_POST_STOP_MS
from quinoa.ui.layer_shell import (
    HoverPillSurfaceAdapter,
    SurfaceConfig,
    SurfaceMode,
    create_surface_adapter,
)
from quinoa.ui.styles import (
    HOVER_PILL_ACCENT_BUTTON,
    HOVER_PILL_AMBER_DOT,
    HOVER_PILL_CONTAINER,
    HOVER_PILL_PRIMARY_BUTTON,
    HOVER_PILL_RECORDING_DOT,
    HOVER_PILL_SECONDARY_BUTTON,
)

logger = logging.getLogger("quinoa")

_UNSET = object()


def format_elapsed_time(seconds: float | int) -> str:
    """Format elapsed Recording duration as ``MM:SS`` or ``H:MM:SS``."""
    total_seconds = max(0, int(seconds))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _clamp_level(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


class MiniVuMeter(QWidget):
    """Compact dual-track mini VU level indicator (mic=green, system=blue)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._mic_level = 0.0
        self._system_level = 0.0
        self.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Minimum)
        self.setToolTip("Live microphone and system audio levels")

    @property
    def mic_level(self) -> float:
        return self._mic_level

    @property
    def system_level(self) -> float:
        return self._system_level

    def set_levels(self, mic_level: float, system_level: float = 0.0) -> None:
        """Update clamped [0.0, 1.0] microphone and system audio VU levels."""
        clamped_mic = _clamp_level(mic_level)
        clamped_sys = _clamp_level(system_level)
        if clamped_mic != self._mic_level or clamped_sys != self._system_level:
            self._mic_level = clamped_mic
            self._system_level = clamped_sys
            self.update()

    def sizeHint(self) -> QSize:
        return QSize(38, 12)

    def minimumSizeHint(self) -> QSize:
        return QSize(32, 10)

    def paintEvent(self, event: QPaintEvent | None) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        w = float(self.width())
        h = float(self.height())
        gap = 2.0
        bar_h = max(2.0, (h - gap) / 2.0)

        track_bg = QColor(255, 255, 255, 36)
        mic_color = QColor("#2ecc71")
        sys_color = QColor("#3498db")

        # Top bar: microphone
        top_rect = QRectF(0.0, 0.0, w, bar_h)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(track_bg)
        painter.drawRoundedRect(top_rect, 2.0, 2.0)
        if self._mic_level > 0.0:
            painter.setBrush(mic_color)
            painter.drawRoundedRect(QRectF(0.0, 0.0, w * self._mic_level, bar_h), 2.0, 2.0)

        # Bottom bar: system audio
        bottom_y = bar_h + gap
        bottom_rect = QRectF(0.0, bottom_y, w, bar_h)
        painter.setBrush(track_bg)
        painter.drawRoundedRect(bottom_rect, 2.0, 2.0)
        if self._system_level > 0.0:
            painter.setBrush(sys_color)
            painter.drawRoundedRect(QRectF(0.0, bottom_y, w * self._system_level, bar_h), 2.0, 2.0)

        painter.end()


class HoverPillState(Enum):
    """Lifecycle states of the Hover Pill UI."""

    HIDDEN = "hidden"
    CALL_PROMPT = "call_prompt"
    RECORDING = "recording"
    AUTO_STOP_COUNTDOWN = "auto_stop_countdown"
    POST_STOP = "post_stop"
    ERROR = "error"


class HoverPill(QWidget):
    """Decoupled compact floating overlay widget for Call prompts and active Recordings."""

    record_requested = pyqtSignal()
    dismiss_requested = pyqtSignal()
    ignore_app_requested = pyqtSignal(str)
    stop_requested = pyqtSignal()
    notes_requested = pyqtSignal()
    keep_recording_requested = pyqtSignal()
    stop_now_requested = pyqtSignal()
    open_requested = pyqtSignal()
    state_changed = pyqtSignal(object)  # HoverPillState
    position_changed = pyqtSignal(int, int)

    def __init__(
        self,
        *,
        surface_adapter: HoverPillSurfaceAdapter | None = None,
        surface_config: SurfaceConfig | None = None,
        post_stop_duration_ms: int = HOVER_PILL_POST_STOP_MS,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._surface_adapter: HoverPillSurfaceAdapter = (
            surface_adapter if surface_adapter is not None else create_surface_adapter()
        )
        self._surface_config = surface_config if surface_config is not None else SurfaceConfig()
        self._post_stop_duration_ms = max(0, post_stop_duration_ms)
        self._state = HoverPillState.HIDDEN
        self._current_app_name: str | None = None
        self._current_track_warning: str | None = None
        self._elapsed_seconds: float = 0.0
        self._custom_position: QPoint | None = None
        self._drag_offset: QPoint | None = None

        self._post_stop_timer = QTimer(self)
        self._post_stop_timer.setSingleShot(True)
        self._post_stop_timer.timeout.connect(self.hide_pill)

        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self._surface_adapter.configure(self, self._surface_config)

        self._build_ui()
        self.hide()

    def _build_ui(self) -> None:
        root_layout = QHBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)

        self._container = QFrame(self)
        self._container.setObjectName("hoverPillContainer")
        self._container.setStyleSheet(HOVER_PILL_CONTAINER)
        self._container.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        container_layout = QHBoxLayout(self._container)
        container_layout.setContentsMargins(10, 5, 10, 5)
        container_layout.setSpacing(6)

        self._stack = QStackedWidget(self._container)
        self._stack.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        container_layout.addWidget(self._stack)
        root_layout.addWidget(self._container)

        self._call_prompt_page = self._build_call_prompt_page()
        self._recording_page = self._build_recording_page()
        self._countdown_page = self._build_countdown_page()
        self._post_stop_page = self._build_post_stop_page()
        self._error_page = self._build_error_page()
        self._stack.addWidget(self._call_prompt_page)
        self._stack.addWidget(self._recording_page)
        self._stack.addWidget(self._countdown_page)
        self._stack.addWidget(self._post_stop_page)
        self._stack.addWidget(self._error_page)

    def _build_call_prompt_page(self) -> QWidget:
        page = QWidget(self._stack)
        layout = QHBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self._prompt_title_label = QLabel("Call detected", page)
        self._prompt_title_label.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred
        )
        layout.addWidget(self._prompt_title_label)

        self.record_button = QPushButton("Record", page)
        self.record_button.setStyleSheet(HOVER_PILL_PRIMARY_BUTTON)
        self.record_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.record_button.clicked.connect(self.record_requested.emit)
        layout.addWidget(self.record_button)

        self.dismiss_button = QPushButton("Dismiss", page)
        self.dismiss_button.setStyleSheet(HOVER_PILL_SECONDARY_BUTTON)
        self.dismiss_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.dismiss_button.clicked.connect(self.dismiss_requested.emit)
        layout.addWidget(self.dismiss_button)

        self.ignore_app_button = QPushButton("Ignore app", page)
        self.ignore_app_button.setStyleSheet(HOVER_PILL_SECONDARY_BUTTON)
        self.ignore_app_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.ignore_app_button.clicked.connect(self._on_ignore_app_clicked)
        layout.addWidget(self.ignore_app_button)

        return page

    def _build_recording_page(self) -> QWidget:
        page = QWidget(self._stack)
        layout = QHBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        rec_dot = QLabel(page)
        rec_dot.setStyleSheet(HOVER_PILL_RECORDING_DOT)
        rec_dot.setToolTip("Recording in progress")
        layout.addWidget(rec_dot)

        self._elapsed_label = QLabel("00:00", page)
        layout.addWidget(self._elapsed_label)

        self.vu_meter = MiniVuMeter(page)
        layout.addWidget(self.vu_meter)

        self.track_warning_dot = QLabel(page)
        self.track_warning_dot.setStyleSheet(HOVER_PILL_AMBER_DOT)
        self.track_warning_dot.hide()
        layout.addWidget(self.track_warning_dot)

        self.notes_button = QPushButton("Notes", page)
        self.notes_button.setStyleSheet(HOVER_PILL_SECONDARY_BUTTON)
        self.notes_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.notes_button.setToolTip("Open main window for meeting notes")
        self.notes_button.clicked.connect(self.notes_requested.emit)
        layout.addWidget(self.notes_button)

        self.stop_button = QPushButton("Stop", page)
        self.stop_button.setStyleSheet(HOVER_PILL_PRIMARY_BUTTON)
        self.stop_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.stop_button.clicked.connect(self.stop_requested.emit)
        layout.addWidget(self.stop_button)

        return page

    def _build_countdown_page(self) -> QWidget:
        page = QWidget(self._stack)
        layout = QHBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self._countdown_label = QLabel("Call ended — stopping in 15s", page)
        layout.addWidget(self._countdown_label)

        self.keep_recording_button = QPushButton("Keep Recording", page)
        self.keep_recording_button.setStyleSheet(HOVER_PILL_ACCENT_BUTTON)
        self.keep_recording_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.keep_recording_button.clicked.connect(self.keep_recording_requested.emit)
        layout.addWidget(self.keep_recording_button)

        self.stop_now_button = QPushButton("Stop Now", page)
        self.stop_now_button.setStyleSheet(HOVER_PILL_PRIMARY_BUTTON)
        self.stop_now_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.stop_now_button.clicked.connect(self.stop_now_requested.emit)
        layout.addWidget(self.stop_now_button)

        return page

    def _build_post_stop_page(self) -> QWidget:
        page = QWidget(self._stack)
        layout = QHBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self._post_stop_label = QLabel("Saved · Transcribing…", page)
        layout.addWidget(self._post_stop_label)

        self.open_button = QPushButton("Open", page)
        self.open_button.setStyleSheet(HOVER_PILL_ACCENT_BUTTON)
        self.open_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.open_button.clicked.connect(self._on_open_clicked)
        layout.addWidget(self.open_button)

        return page

    def _build_error_page(self) -> QWidget:
        page = QWidget(self._stack)
        layout = QHBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        error_dot = QLabel(page)
        error_dot.setStyleSheet(HOVER_PILL_RECORDING_DOT)
        error_dot.setToolTip("Recording error")
        layout.addWidget(error_dot)

        self._error_label = QLabel("Recording failed", page)
        self._error_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        layout.addWidget(self._error_label)

        self.error_dismiss_button = QPushButton("Dismiss", page)
        self.error_dismiss_button.setStyleSheet(HOVER_PILL_SECONDARY_BUTTON)
        self.error_dismiss_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.error_dismiss_button.clicked.connect(self.hide_pill)
        layout.addWidget(self.error_dismiss_button)

        return page

    @property
    def state(self) -> HoverPillState:
        """Current Hover Pill UI state."""
        return self._state

    @property
    def custom_position(self) -> QPoint | None:
        """User-dragged custom screen position, or None to use default edge anchor."""
        return self._custom_position

    def set_custom_position(self, x: int, y: int) -> None:
        """Set a persistent user-chosen screen position for the Hover Pill."""
        self._custom_position = QPoint(int(x), int(y))

    def clear_custom_position(self) -> None:
        """Reset to default screen-edge anchor positioning."""
        self._custom_position = None

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        if event is not None and event.button() == Qt.MouseButton.LeftButton:
            child = self.childAt(event.position().toPoint())
            if not isinstance(child, QPushButton):
                self._drag_offset = event.globalPosition().toPoint() - self.pos()
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent | None) -> None:
        if (
            event is not None
            and self._drag_offset is not None
            and event.buttons() & Qt.MouseButton.LeftButton
        ):
            new_pos = event.globalPosition().toPoint() - self._drag_offset
            self.move(new_pos)
            self._custom_position = QPoint(new_pos)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent | None) -> None:
        if (
            event is not None
            and event.button() == Qt.MouseButton.LeftButton
            and self._drag_offset is not None
        ):
            self._drag_offset = None
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            if self._custom_position is not None:
                self.position_changed.emit(self._custom_position.x(), self._custom_position.y())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    @property
    def surface_mode(self) -> SurfaceMode:
        """Active platform surface mode (layer-shell or tool-window fallback)."""
        return self._surface_adapter.mode

    @property
    def prompt_title(self) -> str:
        """Current Call prompt title text."""
        return self._prompt_title_label.text()

    @property
    def elapsed_text(self) -> str:
        """Current formatted elapsed Recording timer text."""
        return self._elapsed_label.text()

    @property
    def current_track_warning(self) -> str | None:
        """Current active amber track-disconnected warning, if any."""
        return self._current_track_warning

    @property
    def countdown_text(self) -> str:
        """Current Auto-Stop Countdown label text."""
        return self._countdown_label.text()

    @property
    def post_stop_text(self) -> str:
        """Current Post-stop confirmation label text."""
        return self._post_stop_label.text()

    @property
    def error_text(self) -> str:
        """Current error state label text."""
        return self._error_label.text()

    @property
    def post_stop_duration_ms(self) -> int:
        """Configured auto-hide duration (ms) for the Post-stop confirmation state."""
        return self._post_stop_duration_ms

    def _on_open_clicked(self) -> None:
        self.hide_pill()
        self.open_requested.emit()

    def update_auto_stop_countdown(self, remaining_seconds: float) -> None:
        """Update the Auto-Stop Countdown label text."""
        seconds = max(0, math.ceil(remaining_seconds))
        self._countdown_label.setText(f"Call ended — stopping in {seconds}s")

    def show_auto_stop_countdown(self, remaining_seconds: float) -> None:
        """Show the Auto-Stop Countdown state."""
        self._post_stop_timer.stop()
        self.update_auto_stop_countdown(remaining_seconds)
        self._stack.setCurrentWidget(self._countdown_page)
        self._set_state(HoverPillState.AUTO_STOP_COUNTDOWN)
        self._surface_adapter.present(self)

    def show_post_stop(self, *, status_text: str = "Saved · Transcribing…") -> None:
        """Show the 5-second post-stop confirmation state before auto-hiding."""
        self._post_stop_timer.stop()
        self._post_stop_label.setText(status_text)
        self._stack.setCurrentWidget(self._post_stop_page)
        self._set_state(HoverPillState.POST_STOP)
        self._surface_adapter.present(self)
        self._post_stop_timer.start(self._post_stop_duration_ms)

    def show_error(self, message: str) -> None:
        """Show a clear failure state on the Hover Pill before auto-hiding."""
        self._post_stop_timer.stop()
        cleaned = message.strip() if message else "Recording error"
        self._error_label.setText(cleaned)
        self._error_label.setToolTip(cleaned)
        self._stack.setCurrentWidget(self._error_page)
        self._set_state(HoverPillState.ERROR)
        self._surface_adapter.present(self)
        self._post_stop_timer.start(self._post_stop_duration_ms)

    def set_elapsed_seconds(self, seconds: float) -> None:
        """Update the live elapsed Recording timer text."""
        self._elapsed_seconds = max(0.0, float(seconds))
        self._elapsed_label.setText(format_elapsed_time(self._elapsed_seconds))

    def set_audio_levels(self, mic_level: float, system_level: float = 0.0) -> None:
        """Update the mini VU level indicator."""
        self.vu_meter.set_levels(mic_level, system_level)

    def set_track_warning(self, warning: str | None) -> None:
        """Show or hide the subtle amber track-disconnected dot with tooltip."""
        cleaned = warning.strip() if warning else ""
        self._current_track_warning = cleaned or None
        if cleaned:
            self.track_warning_dot.setToolTip(cleaned)
            self.track_warning_dot.show()
        else:
            self.track_warning_dot.setToolTip("")
            self.track_warning_dot.hide()

    def show_recording(
        self,
        *,
        elapsed_seconds: float | None = None,
        mic_level: float | None = None,
        system_level: float | None = None,
        track_warning: object = _UNSET,
    ) -> None:
        """Show the active Recording state.

        When returning from ``AUTO_STOP_COUNTDOWN`` without explicit overrides,
        preserves the current elapsed timer, VU levels, and amber track warning.
        """
        self._post_stop_timer.stop()
        resuming_from_countdown = self._state is HoverPillState.AUTO_STOP_COUNTDOWN

        resolved_elapsed = (
            elapsed_seconds
            if elapsed_seconds is not None
            else (self._elapsed_seconds if resuming_from_countdown else 0.0)
        )
        resolved_mic = (
            mic_level
            if mic_level is not None
            else (self.vu_meter.mic_level if resuming_from_countdown else 0.0)
        )
        resolved_sys = (
            system_level
            if system_level is not None
            else (self.vu_meter.system_level if resuming_from_countdown else 0.0)
        )
        if track_warning is _UNSET:
            resolved_warning = self._current_track_warning if resuming_from_countdown else None
        else:
            resolved_warning = track_warning if isinstance(track_warning, str) else None

        self.set_elapsed_seconds(resolved_elapsed)
        self.set_audio_levels(resolved_mic, resolved_sys)
        self.set_track_warning(resolved_warning)
        self._stack.setCurrentWidget(self._recording_page)
        self._set_state(HoverPillState.RECORDING)
        self._surface_adapter.present(self)

    def update_recording(
        self,
        *,
        elapsed_seconds: float | None = None,
        mic_level: float | None = None,
        system_level: float | None = None,
        track_warning: object = _UNSET,
    ) -> None:
        """Update live Recording indicators in place without re-presenting the surface."""
        if elapsed_seconds is not None:
            self.set_elapsed_seconds(elapsed_seconds)
        if mic_level is not None or system_level is not None:
            self.set_audio_levels(
                mic_level if mic_level is not None else self.vu_meter.mic_level,
                system_level if system_level is not None else self.vu_meter.system_level,
            )
        if track_warning is not _UNSET:
            self.set_track_warning(track_warning if isinstance(track_warning, str) else None)

    def _on_ignore_app_clicked(self) -> None:
        if self._current_app_name:
            self.ignore_app_requested.emit(self._current_app_name)

    def _set_state(self, new_state: HoverPillState) -> None:
        changed = self._state is not new_state
        self._state = new_state
        if changed:
            self.state_changed.emit(new_state)

    def show_call_prompt(
        self,
        *,
        meeting_title: str | None = None,
        app_name: str | None = None,
    ) -> None:
        """Show the Call prompt state for an active Call."""
        self._post_stop_timer.stop()
        cleaned_title = meeting_title.strip() if meeting_title else ""
        self._prompt_title_label.setText(cleaned_title or "Call detected")

        cleaned_app = app_name.strip() if app_name else ""
        self._current_app_name = cleaned_app or None
        self.ignore_app_button.setEnabled(self._current_app_name is not None)
        if self._current_app_name:
            self.ignore_app_button.setToolTip(
                f"Add {self._current_app_name} to the Call Ignore List"
            )
        else:
            self.ignore_app_button.setToolTip("No application name available to ignore")

        self._stack.setCurrentWidget(self._call_prompt_page)
        self._set_state(HoverPillState.CALL_PROMPT)
        self._surface_adapter.present(self)

    def hide_pill(self) -> None:
        """Hide the Hover Pill and return to the HIDDEN state."""
        self._post_stop_timer.stop()
        self._set_state(HoverPillState.HIDDEN)
        self._surface_adapter.hide(self)

    def apply_call_status(
        self,
        status: CallStatus,
        *,
        meeting_link: MeetingLink | None = None,
    ) -> None:
        """Synchronize Hover Pill visibility and state from a ``CallStatus`` snapshot."""
        if status.state is CallState.AUTO_STOP_COUNTDOWN:
            remaining = (
                status.auto_stop_remaining_seconds
                if status.auto_stop_remaining_seconds is not None
                else 0.0
            )
            if self._state is HoverPillState.AUTO_STOP_COUNTDOWN:
                self.update_auto_stop_countdown(remaining)
            else:
                self.show_auto_stop_countdown(remaining)
            return

        if status.state is CallState.RECORDING:
            if self._state is not HoverPillState.RECORDING:
                self.show_recording()
            return

        if status.state is CallState.CALL_ACTIVE and status.should_prompt:
            if self._state is HoverPillState.ERROR:
                return
            meeting_title = (
                meeting_link.title
                if meeting_link is not None and not meeting_link.is_impromptu
                else None
            )
            self.show_call_prompt(
                meeting_title=meeting_title,
                app_name=status.primary_app_name,
            )
            return

        # Keep an active post-stop confirmation or error notice visible until its timer expires.
        if self._state not in (HoverPillState.POST_STOP, HoverPillState.ERROR):
            self.hide_pill()
