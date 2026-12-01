"""Middle panel - Notes editor, transcript viewer, and recording controls."""

import contextlib
import json
import logging
import os
import re
import shutil
import time
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from quinoa.transcription.manager import TranscriptionManager

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QClipboard
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

import quinoa_audio
from quinoa.config import config
from quinoa.constants import (
    DEFAULT_SAMPLE_RATE,
    ICON_CALENDAR,
    ICON_STOPWATCH,
    LAYOUT_MARGIN,
    LAYOUT_MARGIN_SMALL,
    LAYOUT_SPACING,
    MIN_DISK_SPACE_BYTES,
    NOTES_AUTO_SAVE_INTERVAL_MS,
    SILENCE_NOTIFICATION_SECONDS,
    SILENCE_THRESHOLD,
    TIMER_INTERVAL_MS,
    PanelMode,
    ViewType,
    get_now,
)
from quinoa.datetime_utils import to_local_naive, utc_now
from quinoa.storage.database import Database
from quinoa.ui.audio_player import AudioPlayer
from quinoa.ui.calendar_panel import get_meeting_platform
from quinoa.ui.enhance_worker import EnhanceWorker
from quinoa.ui.rich_text_editor import RichTextEditor
from quinoa.ui.styles import (
    BUTTON_PAUSE,
    BUTTON_RECORD,
    BUTTON_STOP,
    LEVEL_METER_MIC,
    LEVEL_METER_SYSTEM,
    SPEAKER_COLORS,
    STATUS_LABEL_PAUSED,
)
from quinoa.ui.transcript_handler import (
    format_transcript_display,
    parse_transcription_result,
    utterances_from_json,
    utterances_to_json,
)
from quinoa.ui.transcript_view import SpeakerInputDialog, TranscriptView
from quinoa.ui.trim_view import TrimView

logger = logging.getLogger("quinoa")


def _is_generic_speaker(name: str) -> bool:
    """Check if a name is a generic Gemini speaker label (e.g. Speaker 2)."""
    return bool(re.match(r"^Speaker \d+$", name))


class MeetingSelectionDialog(QDialog):
    """Dialog for selecting which meeting to link a recording to."""

    RESULT_CONFIRMED = 1  # Use selected meeting
    RESULT_DIFFERENT = 2  # Show picker for different meeting
    RESULT_IMPROMPTU = 3  # Start as impromptu (no link)

    def __init__(
        self,
        current_meeting: dict | None = None,
        todays_meetings: list[dict] | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Start Recording")
        self.setMinimumWidth(400)

        self.current_meeting = current_meeting
        self.todays_meetings = todays_meetings or []
        self.selected_event_id: str | None = None
        self.result_type = self.RESULT_IMPROMPTU

        self._setup_ui()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(16)

        if self.current_meeting:
            # Show current meeting prompt
            title = self.current_meeting.get("title", "Untitled Meeting")
            self.selected_event_id = self.current_meeting.get("event_id")

            prompt = QLabel("<b>Record this meeting?</b>")
            prompt.setStyleSheet("font-size: 14px;")
            layout.addWidget(prompt)

            meeting_label = QLabel(f'<span style="font-size: 16px;">{title}</span>')
            meeting_label.setWordWrap(True)
            layout.addWidget(meeting_label)

            # Buttons
            btn_layout = QVBoxLayout()
            btn_layout.setSpacing(8)

            yes_btn = QPushButton(f'Yes, record "{title[:30]}{"..." if len(title) > 30 else ""}"')
            yes_btn.setMinimumHeight(36)
            yes_btn.clicked.connect(self._on_confirmed)
            btn_layout.addWidget(yes_btn)

            diff_btn = QPushButton("Different meeting...")
            diff_btn.setMinimumHeight(36)
            diff_btn.clicked.connect(self._on_different)
            btn_layout.addWidget(diff_btn)

            impromptu_btn = QPushButton("Impromptu (no meeting)")
            impromptu_btn.setMinimumHeight(36)
            impromptu_btn.clicked.connect(self._on_impromptu)
            btn_layout.addWidget(impromptu_btn)

            layout.addLayout(btn_layout)

        else:
            # Show meeting picker if no current meeting
            prompt = QLabel("<b>Which meeting are you recording?</b>")
            prompt.setStyleSheet("font-size: 14px;")
            layout.addWidget(prompt)

            if self.todays_meetings:
                self.meeting_list = QListWidget()
                for meeting in self.todays_meetings:
                    title = meeting.get("title", "Untitled")
                    try:
                        start_dt = to_local_naive(meeting["start_time"])
                        time_str = start_dt.strftime("%I:%M %p").lstrip("0")
                    except (ValueError, TypeError, KeyError):
                        time_str = ""
                    item = QListWidgetItem(f"{title}\n{time_str}")
                    item.setData(Qt.ItemDataRole.UserRole, meeting.get("event_id"))
                    self.meeting_list.addItem(item)
                self.meeting_list.itemDoubleClicked.connect(self._on_list_confirmed)
                layout.addWidget(self.meeting_list)

                select_btn = QPushButton("Record selected meeting")
                select_btn.setMinimumHeight(36)
                select_btn.clicked.connect(self._on_list_selected)
                layout.addWidget(select_btn)
            else:
                no_meetings = QLabel("No meetings found for today.")
                no_meetings.setStyleSheet("color: #888;")
                layout.addWidget(no_meetings)

            impromptu_btn = QPushButton("Impromptu (no meeting)")
            impromptu_btn.setMinimumHeight(36)
            impromptu_btn.clicked.connect(self._on_impromptu)
            layout.addWidget(impromptu_btn)

        # Cancel button
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        layout.addWidget(cancel_btn)

    def _on_confirmed(self):
        """User confirmed the current meeting."""
        self.result_type = self.RESULT_CONFIRMED
        self.accept()

    def _on_different(self):
        """User wants to pick a different meeting."""
        self.result_type = self.RESULT_DIFFERENT
        self.accept()

    def _on_impromptu(self):
        """User wants to start without linking to a meeting."""
        self.result_type = self.RESULT_IMPROMPTU
        self.selected_event_id = None
        self.accept()

    def _on_list_selected(self):
        """User selected a meeting from the list."""
        current = self.meeting_list.currentItem()
        if current:
            self.selected_event_id = current.data(Qt.ItemDataRole.UserRole)
            self.result_type = self.RESULT_CONFIRMED
            self.accept()

    def _on_list_confirmed(self, item: QListWidgetItem):
        """User double-clicked a meeting in the list."""
        self.selected_event_id = item.data(Qt.ItemDataRole.UserRole)
        self.result_type = self.RESULT_CONFIRMED
        self.accept()


class MiddlePanel(QWidget):
    """Middle panel with notes/transcript view and recording controls."""

    # Type annotations for attributes set in untyped _setup_ui
    notes_editor: RichTextEditor

    # Signals
    recording_started = pyqtSignal(str)  # recording_id
    recording_stopped = pyqtSignal(str)  # recording_id
    recording_state_changed = pyqtSignal(bool)  # is_recording
    metadata_changed = pyqtSignal(str)  # recording_id
    silence_detected = pyqtSignal()  # extended silence during recording
    track_warning_changed = pyqtSignal(object)  # str | None (amber dropout warning)
    recording_telemetry = pyqtSignal(float, float, float)  # elapsed_s, mic_level, sys_level

    def __init__(
        self,
        db: Database,
        transcription_manager: "TranscriptionManager | None" = None,
        parent: QWidget | None = None,
        on_history_changed: Callable[[], None] | None = None,
    ):
        super().__init__(parent)
        self.db = db
        self.transcription_manager = transcription_manager
        self.on_history_changed = on_history_changed

        # Recording state
        self.recording_session = None
        self.recording_start_time = 0.0
        self.recording_paused_time = 0.0
        self.pause_start_time = 0.0
        self.is_paused = False
        self.current_session_dir: str | None = None
        self.current_rec_id: str | None = None
        self.devices: list = []
        self.device_monitor = None
        self._has_microphone: bool = False
        self._current_mic_id: str | None = None  # Track current mic for mid-recording switches
        self._disconnected_tracks: dict[str, str] = {}
        self._last_mic_level: float = 0.0
        self._last_system_level: float = 0.0
        self.last_start_error: str | None = None
        self.last_stop_error: str | None = None
        self._silence_start_time: float | None = None  # When silence was first detected
        self._silence_notified = False  # Whether we've already notified for this silence period

        # Viewing state
        self._mode = PanelMode.IDLE
        self._viewing_rec_id: str | None = None
        self._viewing_event_id: str | None = None  # Track currently viewed calendar event
        self._current_view = ViewType.TRANSCRIPT
        self._cached_notes = ""
        self._cached_transcript = ""
        self._cached_enhanced = ""
        self._cached_utterances: list[dict] = []
        self._cached_speaker_names: dict[str, str] = {}
        self._speaker_suggestions: list[str] = []

        # Timers
        self.timer = QTimer()
        self.timer.timeout.connect(self._update_timer)

        self.auto_save_timer = QTimer()
        self.auto_save_timer.timeout.connect(self._auto_save_notes)

        # One-shot timer for deferred auto-transcription (kept as instance so it
        # can be cancelled during shutdown)
        self._auto_transcribe_timer = QTimer(self)
        self._auto_transcribe_timer.setSingleShot(True)
        self._auto_transcribe_timer.timeout.connect(self._start_transcription)

        # Set during teardown to prevent stale callbacks from running
        self._shutting_down = False

        # Transcription tracking
        if self.transcription_manager:
            self.transcription_manager.job_started.connect(self._on_transcription_job_started)
            self.transcription_manager.job_finished.connect(self._on_transcription_job_finished)
            self.transcription_manager.job_partial.connect(self._on_transcription_job_partial)
            self.transcription_manager.job_failed.connect(self._on_transcription_job_error)

        # Enhancement worker
        self._enhance_worker: EnhanceWorker | None = None

        self._setup_ui()
        self.refresh_devices()
        self._start_device_monitor()
        self._refresh_speaker_suggestions()

    def _setup_ui(self):
        """Setup the panel UI."""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(LAYOUT_MARGIN, LAYOUT_MARGIN, LAYOUT_MARGIN, LAYOUT_MARGIN)
        layout.setSpacing(LAYOUT_SPACING)

        # Meeting header (visible when viewing a meeting)
        self.meeting_header = self._create_meeting_header()
        self.meeting_header.setVisible(False)
        layout.addWidget(self.meeting_header)

        # Suggestion banner
        self.suggestion_banner = self._create_suggestion_banner()
        self.suggestion_banner.setVisible(False)
        layout.addWidget(self.suggestion_banner)

        # Audio Player (visible when viewing a meeting)
        self.audio_player = AudioPlayer()
        self.audio_player.setVisible(False)
        layout.addWidget(self.audio_player)

        # Content area (stacked widget for notes/transcript)
        self.content_stack = QStackedWidget()

        # Page 0: Notes editor (for recording or idle)
        self.notes_editor = self._create_notes_editor()
        self.content_stack.addWidget(self.notes_editor)

        # Page 1: Plain text transcript viewer (fallback)
        self.transcript_viewer = RichTextEditor()
        self.transcript_viewer.set_read_only(True)
        self.transcript_viewer.set_placeholder_text("Select a meeting to view its transcript...")
        self.content_stack.addWidget(self.transcript_viewer)

        # Page 2: Chat-bubble transcript viewer (for diarized transcripts)
        self.diarized_transcript_view = TranscriptView()
        self.diarized_transcript_view.utterances_changed.connect(self._on_utterances_changed)
        self.diarized_transcript_view.speaker_names_changed.connect(self._on_speaker_names_changed)
        self.diarized_transcript_view.set_as_me_requested.connect(self._set_speaker_as_me)
        self.diarized_transcript_view.merge_speakers_requested.connect(self._merge_speakers)
        self.diarized_transcript_view.timestamp_clicked.connect(self._on_timestamp_clicked)
        self.audio_player.player.positionChanged.connect(
            self.diarized_transcript_view.highlight_utterance_at_time
        )

        self.content_stack.addWidget(self.diarized_transcript_view)

        # Page 3: Empty state (shown when no meeting is selected)
        self.empty_state_widget = QWidget()
        empty_layout = QVBoxLayout(self.empty_state_widget)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_state_label = QLabel(
            "Select a meeting from the left panel\n"
            "to view notes and transcripts,\n"
            "or start a new recording."
        )
        empty_state_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_state_label.setStyleSheet("color: #888; font-size: 14px;")
        empty_layout.addWidget(empty_state_label)
        self.content_stack.addWidget(self.empty_state_widget)

        # Page 4: Trim view
        self.trim_view = TrimView()
        self.trim_view.trim_applied.connect(self._on_trim_applied)
        self.content_stack.addWidget(self.trim_view)

        layout.addWidget(self.content_stack, stretch=1)

        separator = QFrame()
        separator.setFrameShape(QFrame.Shape.HLine)
        separator.setFrameShadow(QFrame.Shadow.Sunken)
        layout.addWidget(separator)

        controls_widget = self._create_recording_controls()
        layout.addWidget(controls_widget)

        # Start with empty state visible
        self.content_stack.setCurrentIndex(3)

    def _create_meeting_header(self) -> QWidget:
        """Create the meeting header with title and metadata chips."""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 8)
        layout.setSpacing(8)

        # Title (clickable to rename)
        self.header_title = QPushButton()
        self.header_title.setCursor(Qt.CursorShape.PointingHandCursor)
        self.header_title.setStyleSheet("""
            QPushButton {
                font-size: 20px;
                font-weight: bold;
                color: #ffffff;
                background: transparent;
                border: none;
                text-align: left;
                padding: 0;
                margin: 0;
            }
            QPushButton:hover {
                color: #4a9eff;
            }
        """)
        self.header_title.clicked.connect(self._rename_meeting_from_header)
        layout.addWidget(self.header_title)

        # Metadata chips row
        chips_row = QHBoxLayout()
        chips_row.setSpacing(8)

        self.header_date_chip = QLabel()
        chips_row.addWidget(self.header_date_chip)

        self.header_duration_chip = QLabel()
        chips_row.addWidget(self.header_duration_chip)

        chips_row.addStretch()
        layout.addLayout(chips_row)

        # Speakers row
        self.speakers_row = QHBoxLayout()
        self.speakers_row.setSpacing(6)
        self.speakers_label = QLabel("Speakers:")
        self.speakers_row.addWidget(self.speakers_label)
        self.speaker_chips_container = QWidget()
        self.speaker_chips_layout = QHBoxLayout(self.speaker_chips_container)
        self.speaker_chips_layout.setContentsMargins(0, 0, 0, 0)
        self.speaker_chips_layout.setSpacing(6)
        self.speakers_row.addWidget(self.speaker_chips_container)
        self.speakers_row.addStretch()
        layout.addLayout(self.speakers_row)

        # Initially hidden until we have speakers
        self.speakers_label.setVisible(False)
        self.speaker_chips_container.setVisible(False)

        return widget

    def _create_suggestion_banner(self) -> QFrame:
        """Create a banner for suggesting actions (e.g. create folder)."""
        banner = QFrame()
        banner.setObjectName("suggestionBanner")
        banner.setStyleSheet("""
            QFrame#suggestionBanner {
                background-color: #2d3e50;
                border: 1px solid #4a9eff;
                border-radius: 4px;
            }
            QLabel {
                color: #e0e0e0;
            }
        """)
        layout = QHBoxLayout(banner)
        layout.setContentsMargins(12, 8, 12, 8)

        self.suggestion_label = QLabel()
        layout.addWidget(self.suggestion_label, stretch=1)

        self.suggestion_action_btn = QPushButton()
        self.suggestion_action_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.suggestion_action_btn.setStyleSheet("""
            QPushButton {
                background-color: #4a9eff;
                color: white;
                border: none;
                border-radius: 3px;
                padding: 4px 12px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #3b8ce0;
            }
        """)
        layout.addWidget(self.suggestion_action_btn)

        close_btn = QPushButton("✕")
        close_btn.setFlat(True)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet("color: #aaa; font-weight: bold;")
        close_btn.clicked.connect(lambda: banner.setVisible(False))
        layout.addWidget(close_btn)

        return banner

    def _update_meeting_header(self, rec_id: str) -> None:
        """Update the meeting header with recording info."""
        rec = self.db.get_recording(rec_id)
        if not rec:
            return

        # Title
        self.header_title.setText(rec["title"])

        # Date chip
        try:
            dt = to_local_naive(rec["started_at"])
            date_str = dt.strftime("%b %d, %Y • %I:%M %p")
        except (ValueError, TypeError):
            date_str = str(rec["started_at"])
        self.header_date_chip.setText(f"📅 {date_str}")

        # Duration chip
        duration = rec.get("duration_seconds", 0)
        if duration:
            mins = int(duration // 60)
            secs = int(duration % 60)
            self.header_duration_chip.setText(f"⏱ {mins}:{secs:02d}")
            self.header_duration_chip.setVisible(True)
        else:
            self.header_duration_chip.setVisible(False)

    def _update_speaker_chips(self) -> None:
        """Update speaker chips in the header based on cached utterances."""
        # Clear existing chips
        while self.speaker_chips_layout.count():
            item = self.speaker_chips_layout.takeAt(0)
            if item:
                widget = item.widget()
                if widget:
                    widget.deleteLater()

        if not self._cached_utterances:
            self.speakers_label.setVisible(False)
            self.speaker_chips_container.setVisible(False)
            return

        # Get unique speakers in order of appearance
        speakers_seen = []
        for u in self._cached_utterances:
            speaker = u.get("speaker", "Unknown")
            if speaker not in speakers_seen:
                speakers_seen.append(speaker)

        # Assign colors
        speaker_colors = {}
        for i, speaker in enumerate(speakers_seen):
            if speaker.lower() == "me":
                speaker_colors[speaker] = SPEAKER_COLORS[0]
            else:
                color_idx = (i + 1) % len(SPEAKER_COLORS)
                speaker_colors[speaker] = SPEAKER_COLORS[color_idx]

        # Create chips
        for speaker in speakers_seen:
            display_name = self._cached_speaker_names.get(speaker, speaker)
            color = speaker_colors.get(speaker, SPEAKER_COLORS[1])

            chip = QPushButton(display_name)
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setStyleSheet(f"""
                QPushButton {{
                    background-color: {color}22;
                    color: {color};
                    border: 1px solid {color};
                    border-radius: 12px;
                    padding: 4px 12px;
                    font-size: 12px;
                    font-weight: bold;
                }}
                QPushButton:hover {{
                    background-color: {color}44;
                }}
            """)
            chip.clicked.connect(
                lambda checked, s=speaker, c=chip: self._on_speaker_chip_clicked(s, c)
            )
            self.speaker_chips_layout.addWidget(chip)

        self.speakers_label.setVisible(True)
        self.speaker_chips_container.setVisible(True)

    def _on_speaker_chip_clicked(self, speaker: str, chip: QPushButton) -> None:
        """Show context menu when clicking a speaker chip."""
        display_name = self._cached_speaker_names.get(speaker, speaker)

        menu = QMenu(self)

        # Rename option
        rename_action = QAction(f'Rename "{display_name}"...', self)
        rename_action.triggered.connect(lambda: self._rename_speaker(speaker))
        menu.addAction(rename_action)

        # Set as Me option (only if not already "Me")
        if speaker.lower() != "me":
            set_as_me_action = QAction("Set as Me", self)
            set_as_me_action.triggered.connect(lambda: self._set_speaker_as_me(speaker))
            menu.addAction(set_as_me_action)

        # Merge with submenu
        other_speakers = self._get_other_speakers(speaker)
        if other_speakers:
            menu.addSeparator()
            merge_menu = menu.addMenu("Merge with")
            assert merge_menu is not None
            for other in other_speakers:
                other_display = self._cached_speaker_names.get(other, other)
                merge_action = QAction(other_display, self)
                merge_action.triggered.connect(
                    lambda checked, target=other: self._merge_speakers(speaker, target)
                )
                merge_menu.addAction(merge_action)

        # Reset to original option (only if any utterances have been modified)
        if self._speaker_has_modifications(speaker):
            menu.addSeparator()
            reset_action = QAction("Reset to original", self)
            reset_action.triggered.connect(lambda: self._reset_speaker_to_original(speaker))
            menu.addAction(reset_action)

        # Show menu below the chip
        menu.exec(chip.mapToGlobal(chip.rect().bottomLeft()))

    def _rename_speaker(self, speaker: str) -> None:
        """Rename a speaker globally."""
        current_name = self._cached_speaker_names.get(speaker, speaker)

        suggestions = self._speaker_suggestions
        new_name = None

        dialog = SpeakerInputDialog(
            "Rename Speaker",
            f'Rename "{current_name}" to:',
            current_name,
            suggestions,
            self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            new_name = dialog.get_new_name()

        if new_name and new_name != current_name:
            if not _is_generic_speaker(new_name):
                self.db.upsert_speaker_profile(new_name)
                self._refresh_speaker_suggestions()
            self._cached_speaker_names[speaker] = new_name
            self._save_speaker_changes_and_refresh()

    def _get_other_speakers(self, exclude_speaker: str) -> list[str]:
        """Get list of speakers excluding the given one."""
        speakers = []
        for u in self._cached_utterances:
            s = u.get("speaker", "Unknown")
            if s != exclude_speaker and s not in speakers:
                speakers.append(s)
        return speakers

    def _refresh_speaker_suggestions(self) -> None:
        """Fetch and cache frequent speaker names, and update the view."""
        self._speaker_suggestions = self.db.get_frequent_speakers()
        self.diarized_transcript_view.set_speaker_suggestions(self._speaker_suggestions)

    def _speaker_has_modifications(self, speaker: str) -> bool:
        """Check if any utterances for this speaker have been modified from original."""
        for u in self._cached_utterances:
            if u.get("speaker") == speaker:
                original = u.get("original_speaker")
                if original and original != speaker:
                    return True
        return False

    def _get_next_speaker_name(self) -> str:
        """Get next available 'Speaker N' name."""
        existing_speakers = set()
        for u in self._cached_utterances:
            existing_speakers.add(u.get("speaker", ""))

        n = 2
        while f"Speaker {n}" in existing_speakers:
            n += 1
        return f"Speaker {n}"

    def _set_speaker_as_me(self, speaker: str) -> None:
        """Designate a speaker as 'Me', renaming current 'Me' to generic name."""
        if speaker.lower() == "me":
            return  # Already "Me"

        # Find a name for the old "Me"
        new_name_for_old_me = self._get_next_speaker_name()

        # Update all utterances
        for u in self._cached_utterances:
            current = u.get("speaker", "")
            if current.lower() == "me":
                u["speaker"] = new_name_for_old_me
            elif current == speaker:
                u["speaker"] = "Me"

        # Clear display name mappings for affected speakers
        self._cached_speaker_names.pop(speaker, None)
        self._cached_speaker_names.pop("Me", None)

        self._save_utterances_and_refresh()

    def _merge_speakers(self, source_speaker: str, target_speaker: str) -> None:
        """Merge source speaker into target speaker."""
        # Update all utterances from source to target
        for u in self._cached_utterances:
            if u.get("speaker") == source_speaker:
                u["speaker"] = target_speaker

        # Remove display name mapping for source (it no longer exists)
        self._cached_speaker_names.pop(source_speaker, None)

        self._save_utterances_and_refresh()

    def _reset_speaker_to_original(self, speaker: str) -> None:
        """Reset a speaker's utterances to their original Gemini labels."""
        for u in self._cached_utterances:
            if u.get("speaker") == speaker:
                original = u.get("original_speaker")
                if original:
                    u["speaker"] = original

        # Clear display name mapping
        self._cached_speaker_names.pop(speaker, None)

        self._save_utterances_and_refresh()

    def _save_utterances_and_refresh(self) -> None:
        """Save utterances to database and refresh UI."""
        if self._viewing_rec_id:
            self.db.update_utterances(
                self._viewing_rec_id, utterances_to_json(self._cached_utterances)
            )
            self.db.save_speaker_names(self._viewing_rec_id, json.dumps(self._cached_speaker_names))

        # Refresh transcript view
        if self._current_view == ViewType.TRANSCRIPT and self._cached_utterances:
            self.diarized_transcript_view.set_utterances(
                self._cached_utterances, self._cached_speaker_names
            )

        # Refresh speaker chips
        self._update_speaker_chips()

    def _save_speaker_changes_and_refresh(self) -> None:
        """Save speaker name mappings and refresh UI."""
        if self._viewing_rec_id:
            self.db.save_speaker_names(self._viewing_rec_id, json.dumps(self._cached_speaker_names))

        # Refresh transcript view
        if self._current_view == ViewType.TRANSCRIPT and self._cached_utterances:
            self.diarized_transcript_view.set_utterances(
                self._cached_utterances, self._cached_speaker_names
            )

        # Refresh speaker chips
        self._update_speaker_chips()

    def _create_notes_editor(self) -> RichTextEditor:
        """Create the WYSIWYG notes editor."""
        editor = RichTextEditor()
        editor.set_placeholder_text("Take notes during your meeting...")
        return editor

    def _create_view_selector(self) -> QWidget:
        """Create the view selector for historic meetings."""
        widget = QWidget()
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Create button group for mutual exclusivity
        self.view_button_group = QButtonGroup(self)

        # Notes button
        self.notes_btn = QPushButton("Notes")
        self.notes_btn.setCheckable(True)
        self.notes_btn.setFlat(True)
        self.view_button_group.addButton(self.notes_btn, ViewType.NOTES)
        layout.addWidget(self.notes_btn)

        # Transcript button
        self.transcript_btn = QPushButton("Transcript")
        self.transcript_btn.setCheckable(True)
        self.transcript_btn.setChecked(True)  # Default view
        self.transcript_btn.setFlat(True)
        self.view_button_group.addButton(self.transcript_btn, ViewType.TRANSCRIPT)
        layout.addWidget(self.transcript_btn)

        # Enhanced button
        self.enhanced_btn = QPushButton("Enhanced")
        self.enhanced_btn.setCheckable(True)
        self.enhanced_btn.setFlat(True)
        self.view_button_group.addButton(self.enhanced_btn, ViewType.ENHANCED)
        layout.addWidget(self.enhanced_btn)

        # Trim button
        self.trim_btn = QPushButton("Trim")
        self.trim_btn.setCheckable(True)
        self.trim_btn.setFlat(True)
        self.view_button_group.addButton(self.trim_btn, ViewType.TRIM)
        layout.addWidget(self.trim_btn)

        layout.addStretch()

        # Export button with format menu
        self.export_btn = QPushButton("Copy")
        self.export_btn.setFlat(True)
        self.export_btn.setVisible(False)
        export_menu = QMenu(self.export_btn)
        export_menu.addAction("Copy as Plain Text", self._export_plain_text)
        export_menu.addAction("Copy as Markdown", self._export_markdown)
        self.export_btn.setMenu(export_menu)
        layout.addWidget(self.export_btn)

        # Enhance button (visible only in Enhanced view when enhancement is needed)
        self.enhance_notes_btn = QPushButton("Generate Enhanced Notes")
        self.enhance_notes_btn.setVisible(False)
        self.enhance_notes_btn.clicked.connect(self._start_enhancement)
        layout.addWidget(self.enhance_notes_btn)

        # Connect button group signal
        self.view_button_group.idClicked.connect(self._on_view_changed)

        return widget

    def _on_view_changed(self, view_id: int) -> None:
        """Handle view selector button click."""
        new_view = ViewType(view_id)
        if self._current_view == ViewType.NOTES and new_view != ViewType.NOTES:
            self._save_current_notes()

        self._current_view = new_view
        self._update_view_content()

    def _update_view_content(self) -> None:
        """Update the displayed content based on current view."""
        # Hide action buttons by default
        self.enhance_notes_btn.setVisible(False)
        self.export_btn.setVisible(False)

        if self._current_view == ViewType.NOTES:
            # Show notes in editable notes_editor
            self.notes_editor.set_markdown(self._cached_notes)
            self.content_stack.setCurrentIndex(0)
        elif self._current_view == ViewType.TRANSCRIPT:
            # Show transcript - use diarized view if utterances available
            if self._cached_utterances:
                self.diarized_transcript_view.set_utterances(
                    self._cached_utterances, self._cached_speaker_names
                )
                self.content_stack.setCurrentIndex(2)  # Diarized view
                self.export_btn.setVisible(True)
            else:
                self.transcript_viewer.set_markdown(self._cached_transcript)
                self.content_stack.setCurrentIndex(1)  # Plain text fallback
                self.export_btn.setVisible(bool(self._cached_transcript))
        elif self._current_view == ViewType.ENHANCED:
            # Show enhanced notes or prompt to generate
            if self._cached_enhanced:
                self.transcript_viewer.set_markdown(self._cached_enhanced)
                self.export_btn.setVisible(True)
            else:
                # Show placeholder and enable generate button if we have notes + transcript
                can_enhance = bool(self._cached_notes and self._cached_transcript)
                if can_enhance:
                    self.transcript_viewer.set_markdown(
                        "## Enhanced Notes\n\n"
                        "Click **Generate Enhanced Notes** to create AI-enhanced notes "
                        "that expand your notes with context from the transcript."
                    )
                    self.enhance_notes_btn.setVisible(True)
                else:
                    missing = []
                    if not self._cached_notes:
                        missing.append("notes")
                    if not self._cached_transcript:
                        missing.append("transcript")
                    self.transcript_viewer.set_markdown(
                        "## Enhanced Notes\n\n"
                        f"Cannot generate enhanced notes. Missing: {', '.join(missing)}.\n\n"
                        "Enhanced notes require both user notes and a transcript."
                    )
            self.content_stack.setCurrentIndex(1)
        elif self._current_view == ViewType.TRIM:
            self._load_trim_view()
            self.content_stack.setCurrentIndex(4)  # Trim view

    def _load_trim_view(self) -> None:
        """Load the trim view for the current recording."""
        if not self._viewing_rec_id:
            return

        rec = self.db.get_recording(self._viewing_rec_id)
        if not rec:
            return

        # Find audio file to analyse (prefer stereo mix, then mic)
        audio_path = rec.get("stereo_path")
        if not audio_path or not os.path.exists(audio_path):
            audio_path = rec.get("mic_path")

        recording_dir = rec.get("directory_path")
        duration = rec.get("duration_seconds", 0) or 0

        if not audio_path or not os.path.exists(audio_path):
            logger.warning("No audio file found for trim: %s", self._viewing_rec_id)
            return

        if not recording_dir or not os.path.isdir(recording_dir):
            logger.warning("No recording directory for trim: %s", self._viewing_rec_id)
            return

        self.trim_view.load_recording(audio_path, recording_dir, self._viewing_rec_id, duration)

    def _on_trim_applied(self, new_duration: float) -> None:
        """Handle trim completion -- update DB and UI."""
        if not self._viewing_rec_id:
            return

        # Update duration in database
        self.db.update_recording_status(
            self._viewing_rec_id,
            status="completed",
            duration=new_duration,
        )

        # Refresh the meeting header to show new duration
        self._update_meeting_header(self._viewing_rec_id)

        # Reload the audio player with trimmed audio
        rec = self.db.get_recording(self._viewing_rec_id)
        if rec:
            audio_path = rec.get("stereo_path")
            if not audio_path or not os.path.exists(audio_path):
                audio_path = rec.get("mic_path")
            if audio_path and os.path.exists(audio_path):
                self.audio_player.load_audio(audio_path)

        # Notify history panel to refresh
        if self.on_history_changed:
            self.on_history_changed()

    def _get_exportable_content(self, fmt: str) -> str:
        """Build exportable content string from current view.

        Args:
            fmt: Either 'plain' or 'markdown'.
        """
        if self._current_view == ViewType.TRANSCRIPT:
            if self._cached_utterances:
                lines: list[str] = []
                for u in self._cached_utterances:
                    original = u.get("original_speaker", u.get("speaker", "Unknown"))
                    display = self._cached_speaker_names.get(original, original)
                    text = u.get("text", "")
                    if fmt == "markdown":
                        lines.append(f"**{display}:** {text}")
                    else:
                        lines.append(f"{display}: {text}")
                return "\n\n".join(lines)
            return self._cached_transcript
        elif self._current_view == ViewType.ENHANCED:
            return self._cached_enhanced
        return ""

    def _export_plain_text(self) -> None:
        """Copy current view content to clipboard as plain text."""
        content = self._get_exportable_content("plain")
        if content:
            clipboard = QApplication.clipboard()
            if clipboard:
                clipboard.setText(content, QClipboard.Mode.Clipboard)
                logger.info("Copied %d chars of plain text to clipboard", len(content))

    def _export_markdown(self) -> None:
        """Copy current view content to clipboard as markdown."""
        content = self._get_exportable_content("markdown")
        if content:
            clipboard = QApplication.clipboard()
            if clipboard:
                clipboard.setText(content, QClipboard.Mode.Clipboard)
                logger.info("Copied %d chars of markdown to clipboard", len(content))

    def _create_recording_controls(self) -> QWidget:
        """Create the recording controls widget."""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(LAYOUT_MARGIN_SMALL)

        # View selector (only visible in viewing mode)
        self.view_selector_widget = self._create_view_selector()
        self.view_selector_widget.setVisible(False)
        layout.addWidget(self.view_selector_widget)

        # Recording controls container (hidden when viewing history)
        self.recording_controls_container = QWidget()
        rec_layout = QVBoxLayout(self.recording_controls_container)
        rec_layout.setContentsMargins(0, 0, 0, 0)
        rec_layout.setSpacing(LAYOUT_MARGIN_SMALL)

        # Device selection row
        dev_row = QHBoxLayout()

        dev_row.addWidget(QLabel("Mic:"))
        self.mic_combo = QComboBox()
        self.mic_combo.setMinimumWidth(150)
        self.mic_combo.currentIndexChanged.connect(self._on_mic_combo_changed)
        dev_row.addWidget(self.mic_combo, stretch=1)

        self.sys_audio_check = QCheckBox("System Audio")
        self.sys_audio_check.setChecked(True)
        dev_row.addWidget(self.sys_audio_check)

        rec_layout.addLayout(dev_row)

        # Level meters row (hidden when not recording)
        self.meters_widget = QWidget()
        meters_row = QHBoxLayout(self.meters_widget)
        meters_row.setContentsMargins(0, 0, 0, 0)

        meters_row.addWidget(QLabel("Mic:"))
        self.mic_level_bar = QProgressBar()
        self.mic_level_bar.setRange(0, 100)
        self.mic_level_bar.setTextVisible(False)
        self.mic_level_bar.setStyleSheet(LEVEL_METER_MIC)
        self.mic_level_bar.setMaximumHeight(15)
        meters_row.addWidget(self.mic_level_bar, stretch=1)

        meters_row.addWidget(QLabel("Sys:"))
        self.sys_level_bar = QProgressBar()
        self.sys_level_bar.setRange(0, 100)
        self.sys_level_bar.setTextVisible(False)
        self.sys_level_bar.setStyleSheet(LEVEL_METER_SYSTEM)
        self.sys_level_bar.setMaximumHeight(15)
        meters_row.addWidget(self.sys_level_bar, stretch=1)

        self.meters_widget.setVisible(False)
        rec_layout.addWidget(self.meters_widget)

        # Status label (inside recording container)
        self.status_label = QLabel("Ready")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        rec_layout.addWidget(self.status_label)

        # Recording buttons row
        rec_btn_row = QHBoxLayout()

        self.record_btn = QPushButton("Start Recording")
        self.record_btn.setMinimumHeight(40)
        self.record_btn.setStyleSheet(BUTTON_RECORD)
        self.record_btn.clicked.connect(self.toggle_recording)
        rec_btn_row.addWidget(self.record_btn)

        self.pause_btn = QPushButton("Pause")
        self.pause_btn.setMinimumHeight(40)
        self.pause_btn.setEnabled(False)
        self.pause_btn.setStyleSheet(BUTTON_PAUSE)
        self.pause_btn.clicked.connect(self.toggle_pause)
        rec_btn_row.addWidget(self.pause_btn)

        rec_layout.addLayout(rec_btn_row)

        layout.addWidget(self.recording_controls_container)

        # Transcribe button (always visible, outside container)
        self.transcribe_btn = QPushButton("Transcribe")
        self.transcribe_btn.setMinimumHeight(40)
        self.transcribe_btn.setEnabled(False)
        self.transcribe_btn.clicked.connect(self._start_transcription)
        layout.addWidget(self.transcribe_btn)

        return widget

    def _start_device_monitor(self):
        """Start monitoring for device changes."""
        try:
            self.device_monitor = quinoa_audio.subscribe_device_changes()
        except Exception as e:
            logger.warning("Failed to start device monitor: %s", e)

    def stop_device_monitor(self):
        """Stop the device monitor."""
        if self.device_monitor:
            try:
                self.device_monitor.stop()
            except Exception as e:
                logger.warning("Error stopping device monitor: %s", e)
        # Cancel any pending deferred operations so they don't fire after teardown
        self._shutting_down = True
        self._auto_transcribe_timer.stop()

    def refresh_devices(self):
        """Refresh the list of available audio devices, defaulting to Follow System Default."""
        desired_mic_id = (
            self._current_mic_id if self.recording_session else config.get("mic_device_id", None)
        )
        self.mic_combo.blockSignals(True)
        self.mic_combo.clear()
        try:
            self.devices = quinoa_audio.list_devices()
            mics = [d for d in self.devices if d.device_type == quinoa_audio.DeviceType.Microphone]

            if mics:
                self._has_microphone = True
                default_mic = next((d for d in mics if d.is_default), None)
                follow_label = (
                    f"Follow System Default ({default_mic.name})"
                    if default_mic is not None
                    else "Follow System Default"
                )
                self.mic_combo.addItem(follow_label, None)

                selected_index = 0
                for device in mics:
                    self.mic_combo.addItem(f"{device.name}", device.id)
                    if desired_mic_id is not None and device.id == desired_mic_id:
                        selected_index = self.mic_combo.count() - 1

                self.mic_combo.setCurrentIndex(selected_index)
                self.record_btn.setEnabled(True)
            else:
                self._has_microphone = False
                self.mic_combo.addItem("No microphones found", None)
                self.record_btn.setEnabled(False)

        except Exception as e:
            logger.error("Failed to list devices: %s", e)
            self._has_microphone = False
            self.record_btn.setEnabled(False)
        finally:
            self.mic_combo.blockSignals(False)

    def _has_working_default_mic(self) -> bool:
        """Return True when a non-A2DP default microphone (or any non-A2DP mic) is available."""
        mics = [d for d in self.devices if d.device_type == quinoa_audio.DeviceType.Microphone]
        if not mics:
            return False
        default_mics = [d for d in mics if d.is_default]
        candidates = default_mics or mics
        for device in candidates:
            profile = getattr(device, "bluetooth_profile", None)
            is_a2dp = bool(device.is_bluetooth and profile and "a2dp" in profile.lower())
            if not is_a2dp:
                return True
        return False

    def _check_bluetooth_a2dp_warning(self, mic_id: str | None) -> bool:
        """Return True if recording should proceed.

        In Follow System Default mode (``mic_id is None``), skip the warning when
        a working default microphone exists. When a manual microphone override is
        selected, always check that explicitly selected device.
        """
        if mic_id is None:
            if self._has_working_default_mic():
                return True
            mics = [d for d in self.devices if d.device_type == quinoa_audio.DeviceType.Microphone]
            target = next((d for d in mics if d.is_default), mics[0] if mics else None)
        else:
            target = next((d for d in self.devices if d.id == mic_id), None)

        if target is not None and target.is_bluetooth:
            profile = getattr(target, "bluetooth_profile", None)
            if profile and "a2dp" in profile.lower():
                reply = QMessageBox.warning(
                    self,
                    "Bluetooth Warning",
                    f"'{target.name}' is in A2DP mode. Mic may not work.\nContinue?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if reply == QMessageBox.StandardButton.No:
                    return False
        return True

    @property
    def current_track_warning(self) -> str | None:
        """Return combined amber warning text when one or more audio tracks are disconnected."""
        if not self._disconnected_tracks:
            return None
        return "; ".join(self._disconnected_tracks.values())

    def load_calendar_event(self, event_id: str):
        """Load an unrecorded calendar event for display."""
        # If recording, save current notes before switching view
        if self.recording_session:
            self._save_notes()

        event = self.db.get_calendar_event(event_id)
        if not event:
            return

        # Clear previous state
        self._viewing_rec_id = None
        self._viewing_event_id = event_id
        self._mode = PanelMode.VIEWING

        # Check for smart suggestions
        self._check_folder_suggestion(event, is_recording=False)

        self._cached_notes = ""
        self._cached_transcript = ""
        self._cached_enhanced = ""
        self._cached_utterances = []
        self._cached_speaker_names = {}

        # Show meeting info in header
        self.header_title.setText(event["title"])

        # Date chip
        start_dt: datetime | None = None
        end_dt: datetime | None = None
        try:
            start_dt = to_local_naive(event["start_time"])
            end_dt = to_local_naive(event["end_time"])
            date_str = start_dt.strftime("%b %d, %Y \u2022 %I:%M %p")
        except (ValueError, TypeError):
            date_str = str(event["start_time"])
        self.header_date_chip.setText(f"{ICON_CALENDAR} {date_str}")

        # Duration chip - show meeting length
        if start_dt and end_dt:
            duration_mins = int((end_dt - start_dt).total_seconds() // 60)
            self.header_duration_chip.setText(f"{ICON_STOPWATCH} {duration_mins} min scheduled")
            self.header_duration_chip.setVisible(True)
        else:
            self.header_duration_chip.setVisible(False)

        attendees_json = event.get("attendees")
        attendee_names = []
        if attendees_json:
            try:
                attendees = json.loads(attendees_json)
                attendee_names = [a.get("name", a.get("email", "")) for a in attendees if a]
            except json.JSONDecodeError:
                pass

        # Show meeting header
        self.meeting_header.setVisible(True)
        self.speakers_label.setVisible(False)
        self.speaker_chips_container.setVisible(False)

        meet_link = event.get("meet_link", "")
        platform = get_meeting_platform(meet_link, full_name=True)

        # Check if meeting is upcoming or in progress (convert to local naive for comparison)
        now = get_now()
        start_dt_local: datetime | None = None
        end_dt_local: datetime | None = None
        if start_dt:
            start_dt_local = to_local_naive(start_dt)
        if end_dt:
            end_dt_local = to_local_naive(end_dt)

        is_future = start_dt_local > now if start_dt_local else False
        is_in_progress = (
            (start_dt_local <= now <= end_dt_local) if (start_dt_local and end_dt_local) else False
        )

        # Show recording controls for upcoming/in-progress meetings
        if is_future or is_in_progress or self.recording_session:
            self.recording_controls_container.setVisible(True)
            if self.recording_session:
                # Keep current status label (it has the timer)
                pass
            elif is_in_progress:
                self.status_label.setText("Meeting in progress")
            else:
                self.status_label.setText("Upcoming meeting")
        else:
            self.recording_controls_container.setVisible(False)

        # Enable view selector for Notes
        self.view_selector_widget.setVisible(True)
        self._current_view = ViewType.NOTES
        self.notes_btn.setChecked(True)

        # Disable Transcript and Enhanced tabs
        self.transcript_btn.setEnabled(False)
        self.enhanced_btn.setEnabled(False)
        self.trim_btn.setEnabled(False)
        self.transcribe_btn.setEnabled(False)

        # Load notes
        self._cached_notes = self.db.get_calendar_event_notes(event_id)
        self._update_view_content()

        # Prevent unused variable warnings
        _ = platform
        _ = attendee_names

    def load_meeting(self, rec_id: str):
        """Load a meeting for viewing."""
        # If recording, save current notes before switching view
        if self.recording_session:
            self._save_notes()

        # Fetch recording data first
        rec = self.db.get_recording(rec_id)
        if not rec:
            return

        # Save any pending notes from previous view
        if self._mode == PanelMode.VIEWING and self._current_view == ViewType.NOTES:
            self._save_current_notes()

        self._viewing_rec_id = rec_id
        self._viewing_event_id = None

        # If this is the active recording, stay in RECORDING mode
        if self.recording_session and rec_id == self.current_rec_id:
            self._mode = PanelMode.RECORDING
        else:
            self._mode = PanelMode.VIEWING

        # Check for smart suggestions
        # Check if this recording is linked to an event
        # I'll implement _check_folder_suggestion to handle this lookup.
        self._check_folder_suggestion(rec, is_recording=True)

        # Load and cache all data
        transcript_data = self.db.get_transcript(rec_id)
        self._cached_notes = self.db.get_notes(rec_id)
        self._cached_enhanced = self.db.get_enhanced_notes(rec_id)

        # Enable tabs (only for historic meetings)
        is_active = self.recording_session and rec_id == self.current_rec_id
        self.transcript_btn.setEnabled(not is_active and bool(transcript_data))
        self.enhanced_btn.setEnabled(not is_active and bool(self._cached_notes and transcript_data))
        self.trim_btn.setEnabled(not is_active)
        self.transcribe_btn.setEnabled(not is_active)

        # Load utterances and speaker names
        if transcript_data:
            self._cached_utterances = utterances_from_json(transcript_data.get("utterances"))
            speaker_names_json = transcript_data.get("speaker_names")
            if speaker_names_json:
                try:
                    self._cached_speaker_names = json.loads(speaker_names_json)
                except json.JSONDecodeError:
                    self._cached_speaker_names = {}
            else:
                self._cached_speaker_names = {}
        else:
            self._cached_utterances = []
            self._cached_speaker_names = {}

        # Build transcript display text
        if transcript_data:
            text = transcript_data["text"]
            if transcript_data["summary"]:
                text = f"## Summary\n{transcript_data['summary']}\n\n## Transcript\n{text}"
            self._cached_transcript = text
            self.transcribe_btn.setText("Re-transcribe")
        else:
            self._cached_transcript = "No transcript available. Click Transcribe to generate one."
            self.transcribe_btn.setText("Transcribe")

        # Show meeting header
        self._update_meeting_header(rec_id)
        self._update_speaker_chips()
        self.meeting_header.setVisible(True)

        # Load audio
        # Try stereo path first, then mic path
        audio_path = rec.get("stereo_path")
        if not audio_path or not os.path.exists(audio_path):
            audio_path = rec.get("mic_path")

        if audio_path and os.path.exists(audio_path):
            self.audio_player.load_audio(audio_path)
            self.audio_player.setVisible(True)
        elif is_active:
            self.audio_player.setVisible(False)
        else:
            self.audio_player.set_error("Audio file not found")
            self.audio_player.setVisible(True)

        # Hide recording controls if not recording, show view selector
        if not self.recording_session:
            self.recording_controls_container.setVisible(False)
        self.view_selector_widget.setVisible(True)

        if is_active:
            self._current_view = ViewType.NOTES
            self.notes_btn.setChecked(True)
        else:
            self._current_view = ViewType.TRANSCRIPT
            self.transcript_btn.setChecked(True)

        self._update_view_content()

    def _check_folder_suggestion(self, item: dict, is_recording: bool):
        """Check if we should suggest creating a folder for this item."""
        self.suggestion_banner.setVisible(False)

        # We need recurring_event_id.
        recurring_id = None
        event = None

        if is_recording:
            # Need to find linked event
            # We can use db.get_calendar_events with a wide range, but that's slow.
            # Better to add a method to DB to get event by recording_id.
            # For now, let's just implement that method in DB or execute raw query here?
            # Accessing DB raw here is okay since we have self.db
            with self.db._conn() as conn:
                cursor = conn.execute(
                    "SELECT * FROM calendar_events WHERE recording_id = ?", (item["id"],)
                )
                row = cursor.fetchone()
                if row:
                    event = dict(row)
        else:
            event = item

        if not event:
            return

        recurring_id = event.get("recurring_event_id")
        if not recurring_id:
            return

        # Check if item is already in a folder
        current_folder_id = item.get("folder_id")
        # If it's a recording, check if the EVENT has a folder too?
        # Usually we sync them. But let's check the item itself first.

        # If already folderized, check if it matches the series folder?
        # Actually, if it's already in a folder, we assume the user is happy.
        if current_folder_id:
            return

        # Check if a folder already exists for this series
        existing_folder = self.db.get_folder_by_recurring_id(recurring_id)

        if existing_folder:
            # Folder exists, suggest moving to it?
            # "This meeting belongs to 'Folder Name'. Move it there?"
            # For now, let's implement the creation suggestion as requested.
            # If folder exists, we could auto-move or suggest moving.
            # Let's focus on CREATION first as per user request.
            # If folder exists, we might want to suppress suggestion or suggest move.
            pass
        else:
            # No folder exists. Suggest creating one.
            # Use event title as default name, but strip " (recurrence)" or similar?
            # Usually series title is same as event title.
            series_title = event["title"]

            # Escape HTML characters for the label
            import html

            safe_title = html.escape(series_title)

            self.suggestion_label.setText(
                f"This appears to be a recurring meeting. Create a folder for <b>{safe_title}</b>?"
            )
            self.suggestion_action_btn.setText("Create Folder")

            # Disconnect previous connections
            with contextlib.suppress(TypeError):
                self.suggestion_action_btn.clicked.disconnect()

            self.suggestion_action_btn.clicked.connect(
                lambda: self._create_series_folder(recurring_id, series_title, item, is_recording)
            )
            self.suggestion_banner.setVisible(True)

    def _create_series_folder(self, recurring_id: str, name: str, item: dict, is_recording: bool):
        """Create a folder for the series and move current item into it."""
        import uuid

        folder_id = str(uuid.uuid4())

        try:
            # Create folder
            self.db.create_folder(folder_id, name, recurring_event_id=recurring_id)

            # Move current item
            if is_recording:
                self.db.set_recording_folder(item["id"], folder_id)
            else:
                self.db.set_calendar_event_folder(item["event_id"], folder_id)

            # Hide banner
            self.suggestion_banner.setVisible(False)

            # Notify history to refresh
            if self.on_history_changed:
                self.on_history_changed()

            QMessageBox.information(
                self, "Folder Created", f"Created folder '{name}' and moved this meeting into it."
            )

        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to create folder: {e}")

    def clear_view(self):
        """Clear the view and return to idle mode."""
        if self.recording_session and self.current_rec_id:
            # If recording, go back to recording notes view
            self.load_meeting(self.current_rec_id)
            return

        self._save_current_notes()

        self._viewing_rec_id = None
        self._viewing_event_id = None
        self._mode = PanelMode.IDLE

        # Clear cached data
        self._cached_notes = ""
        self._cached_transcript = ""
        self._cached_enhanced = ""
        self._cached_utterances = []
        self._cached_speaker_names = {}
        self.diarized_transcript_view.clear()
        self.trim_view.clear()

        # Hide view selector and meeting header, show recording controls
        self.view_selector_widget.setVisible(False)
        self.meeting_header.setVisible(False)
        self.recording_controls_container.setVisible(True)
        self.audio_player.stop()
        self.audio_player.setVisible(False)

        self._set_notes_text("")
        self.transcript_viewer.clear()
        self.transcribe_btn.setEnabled(False)
        self.content_stack.setCurrentIndex(3)  # Show empty state

    def toggle_recording(self):
        """Toggle between start and stop recording."""
        if self.recording_session:
            self._stop_recording()
        else:
            self._start_recording()

    def toggle_pause(self):
        """Toggle between pause and resume."""
        if not self.recording_session:
            return

        try:
            if self.is_paused:
                self.recording_session.resume()
            else:
                self.recording_session.pause()
        except Exception as e:
            QMessageBox.critical(self, "Error", f"Failed to toggle pause: {str(e)}")

    def _check_disk_space(self, *, show_dialog: bool = True) -> bool:
        """Check if there's enough disk space for recording."""
        output_dir = config.get("output_dir")
        if not output_dir:
            self.last_start_error = "Output directory not set"
            return False

        try:
            if not os.path.exists(output_dir):
                return True
            total, used, free = shutil.disk_usage(output_dir)
            if free < MIN_DISK_SPACE_BYTES:
                free_mb = free // (1024 * 1024)
                self.last_start_error = f"Low disk space ({free_mb} MB free)"
                if show_dialog and self.isVisible():
                    QMessageBox.warning(
                        self,
                        "Low Disk Space",
                        f"Only {free_mb} MB free in {output_dir}.",
                    )
                return False
        except Exception as e:
            logger.warning("Failed to check disk space: %s", e)
        return True

    def _prompt_meeting_selection(self) -> tuple[str | None, str | None] | None:
        """Prompt user to select a meeting to link recording to.

        Returns:
            (event_id, title) tuple if a meeting was selected or impromptu chosen,
            None if user cancelled the dialog.
        """
        current_meeting = None

        # Prioritize currently viewed meeting
        if self._viewing_event_id:
            current_meeting = self.db.get_calendar_event(self._viewing_event_id)

        # Fallback to time-based detection
        if not current_meeting:
            current_meeting = self.db.get_current_meeting()

        if not current_meeting:
            return (None, None)

        dialog = MeetingSelectionDialog(
            current_meeting=current_meeting,
            todays_meetings=self.db.get_todays_calendar_events(),
            parent=self,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None

        if dialog.result_type == MeetingSelectionDialog.RESULT_IMPROMPTU:
            return (None, None)

        if dialog.result_type == MeetingSelectionDialog.RESULT_DIFFERENT:
            dialog = MeetingSelectionDialog(
                current_meeting=None,
                todays_meetings=self.db.get_todays_calendar_events(),
                parent=self,
            )
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return None
            if dialog.result_type != MeetingSelectionDialog.RESULT_CONFIRMED:
                return (None, None)

        # RESULT_CONFIRMED - get event details
        event_id = dialog.selected_event_id
        if not event_id:
            return (None, None)

        event = self.db.get_calendar_event(event_id)
        title = event.get("title") if event else None
        return (event_id, title)

    def start_recording_quick(
        self,
        *,
        event_id: str | None = None,
        title: str | None = None,
    ) -> bool:
        """Start recording immediately without modal dialogs (used by Hover Pill)."""
        self.last_start_error = None
        if self.recording_session:
            return False
        if not self._has_microphone:
            self.last_start_error = "No microphone available"
            logger.warning("Cannot start quick recording: no microphones available")
            return False
        if not self._check_disk_space(show_dialog=False):
            return False
        self._do_start_recording(event_id, title)
        if self.recording_session is None and self.last_start_error is None:
            self.last_start_error = "Failed to start recording"
        return self.recording_session is not None

    def stop_recording(self) -> None:
        """Stop the current recording session if one is active."""
        if self.recording_session:
            self._stop_recording()

    def start_recording_for_event(self, event_id: str):
        """Start recording immediately for a specific calendar event (no dialog)."""
        if self.recording_session:
            return

        event = self.db.get_calendar_event(event_id)
        if not event:
            # Fallback to generic start if event not found.
            # _start_recording will perform its own safety checks.
            self._start_recording()
            return

        if not self._has_microphone:
            QMessageBox.warning(self, "Warning", "No microphones available.")
            return

        if not self._check_disk_space():
            return

        mic_id = self.mic_combo.currentData()
        if not self._check_bluetooth_a2dp_warning(mic_id):
            return

        title = event.get("title", "Meeting")
        self._do_start_recording(event_id, title)

    def _start_recording(self):
        """Start a new recording session."""
        if not self._has_microphone:
            QMessageBox.warning(self, "Warning", "Please select a microphone.")
            return

        mic_id = self.mic_combo.currentData()
        if not self._check_bluetooth_a2dp_warning(mic_id):
            return

        if not self._check_disk_space():
            return

        # Check for current meeting to link to
        result = self._prompt_meeting_selection()
        if result is None:
            return  # User cancelled
        linked_event_id, meeting_title = result
        self._do_start_recording(linked_event_id, meeting_title)

    def _do_start_recording(self, linked_event_id: str | None, meeting_title: str | None):
        """Internal core logic to start recording."""
        if not self._has_microphone:
            return
        mic_id = self.mic_combo.currentData()

        try:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.current_rec_id = f"rec_{timestamp}"

            base_dir = config.get("output_dir")
            if not base_dir:
                self.last_start_error = "Output directory not set"
                if self.isVisible():
                    QMessageBox.critical(self, "Error", "Output directory not set.")
                return

            self.current_session_dir = os.path.join(base_dir, self.current_rec_id)
            os.makedirs(self.current_session_dir, exist_ok=True)

            config_obj = quinoa_audio.RecordingConfig(
                output_dir=self.current_session_dir,
                mic_device_id=mic_id,
                system_audio=self.sys_audio_check.isChecked(),
                sample_rate=DEFAULT_SAMPLE_RATE,
            )

            self.recording_session = quinoa_audio.start_recording(config_obj)
            self.recording_start_time = time.time()
            self.recording_paused_time = 0
            self.is_paused = False
            self._mode = PanelMode.RECORDING
            self._disconnected_tracks.clear()
            self._last_mic_level = 0.0
            self._last_system_level = 0.0

            # Use meeting title if linked, otherwise default
            rec_title = meeting_title if meeting_title else f"Recording {timestamp}"

            # Add to DB
            mic_name = (
                self.mic_combo.currentText() if mic_id is not None else "Follow System Default"
            )

            # Check for existing notes from calendar event
            initial_notes = ""
            if linked_event_id:
                initial_notes = self.db.get_calendar_event_notes(linked_event_id)

            self.db.add_recording(
                self.current_rec_id,
                rec_title,
                utc_now(),
                os.path.join(self.current_session_dir, "microphone.wav"),
                os.path.join(self.current_session_dir, "system.wav"),
                mic_device_id=mic_id,
                mic_device_name=mic_name,
                directory_path=self.current_session_dir,
            )

            if initial_notes:
                self.db.save_notes(self.current_rec_id, initial_notes)

            # Link to calendar event if selected
            if linked_event_id:
                self.db.link_recording_to_event(linked_event_id, self.current_rec_id)
                logger.info("Recording linked to calendar event: %s", linked_event_id)

            # Set notes text (copying from calendar event or clearing)
            self._set_notes_text(initial_notes)
            self.content_stack.setCurrentIndex(0)  # Show notes editor

            # Update UI
            self.record_btn.setText("Stop Recording")
            self.record_btn.setStyleSheet(BUTTON_STOP)
            # Keep mic_combo enabled to allow mid-recording mic switching
            self.sys_audio_check.setEnabled(False)
            self.transcribe_btn.setEnabled(False)
            self.pause_btn.setEnabled(True)
            self.meters_widget.setVisible(True)
            self.status_label.setText("Recording...")
            self._current_mic_id = mic_id  # Track current mic for switch detection

            # Start timers
            self.timer.start(TIMER_INTERVAL_MS)
            self.auto_save_timer.start(NOTES_AUTO_SAVE_INTERVAL_MS)

            # Reset silence detection
            self._silence_start_time = None
            self._silence_notified = False

            # Emit signals
            self.track_warning_changed.emit(None)
            self.recording_started.emit(self.current_rec_id)
            self.recording_state_changed.emit(True)
            if self.on_history_changed:
                self.on_history_changed()

        except Exception as e:
            self.last_start_error = f"Failed to start recording: {e}"
            if self.isVisible():
                QMessageBox.critical(self, "Error", f"Failed to start recording: {str(e)}")
            else:
                logger.error("Failed to start recording: %s", e)

    def _stop_recording(self, *, shutting_down: bool = False):
        """Stop the current recording session."""
        if not self.recording_session:
            return

        rec_id = self.current_rec_id
        stop_error: Exception | None = None
        try:
            self.recording_session.stop()
        except Exception as e:
            stop_error = e
            logger.error("Error stopping session for %s: %s", rec_id, e)
        self.last_stop_error = str(stop_error) if stop_error is not None else None

        # Save notes while the recording is still the active context
        self._save_notes()

        # Best-effort duration, even if stop/finalize failed
        duration = time.time() - self.recording_start_time - self.recording_paused_time

        # Update DB based on whether the stop succeeded
        if stop_error is None:
            self.db.update_recording_status(
                rec_id,
                "completed",
                duration=duration,
                ended_at=utc_now(),
            )
        else:
            self.db.update_recording_status(
                rec_id,
                "failed",
                duration=duration,
                ended_at=utc_now(),
            )

        # Reset recording state safely
        self.recording_session = None
        self._mode = PanelMode.IDLE
        self._disconnected_tracks.clear()
        self._last_mic_level = 0.0
        self._last_system_level = 0.0
        self.status_label.setStyleSheet("")
        self.status_label.setToolTip("")
        self.track_warning_changed.emit(None)

        # Stop timers
        self.timer.stop()
        self.auto_save_timer.stop()

        # Reset meters
        self.mic_level_bar.setValue(0)
        self.sys_level_bar.setValue(0)
        self.meters_widget.setVisible(False)

        # Update UI
        self.record_btn.setText("Start Recording")
        self.record_btn.setStyleSheet(BUTTON_RECORD)
        self.mic_combo.setEnabled(True)
        self.sys_audio_check.setEnabled(True)
        self.transcribe_btn.setEnabled(True)
        self.pause_btn.setEnabled(False)
        self.pause_btn.setText("Pause")
        self.is_paused = False

        if stop_error is None:
            self.status_label.setText("Recording saved")
        else:
            self.status_label.setText("Recording failed")
            if not shutting_down and self.isVisible():
                QMessageBox.critical(
                    self,
                    "Recording Error",
                    f"Failed to save recording: {stop_error}",
                )

        # Emit signals to reset tray/history state
        self.recording_stopped.emit(rec_id)
        self.recording_state_changed.emit(False)
        if self.on_history_changed:
            self.on_history_changed()

        # Auto-transcribe only on a clean, non-shutdown stop
        if (
            not shutting_down
            and stop_error is None
            and config.get("auto_transcribe", True)
            and config.get("api_key")
        ):
            logger.info("Auto-transcribe: starting transcription for %s", rec_id)
            # Short delay to let UI settle before starting transcription.
            # Use instance timer so it can be cancelled if the app closes first.
            self._auto_transcribe_timer.start(500)

    def stop_recording_for_shutdown(self) -> None:
        """Finalize an active recording during application shutdown.

        Suppresses auto-transcription and modal error dialogs while
        preserving truthful completed/failed status and best-effort duration.
        """
        self._shutting_down = True
        self._auto_transcribe_timer.stop()
        if self.recording_session:
            self._stop_recording(shutting_down=True)
        self._auto_transcribe_timer.stop()

    def _auto_save_notes(self):
        """Auto-save notes during recording."""
        if self.recording_session and self.current_rec_id:
            self._save_notes()

    def _save_notes(self):
        """Save current notes to database."""
        rec_id = self.current_rec_id if self._mode == PanelMode.RECORDING else self._viewing_rec_id
        if rec_id:
            notes = self._get_notes_text()
            if notes:
                self.db.save_notes(rec_id, notes)
                logger.debug("Notes auto-saved for %s", rec_id)

    def _save_current_notes(self):
        """Save notes from the editor when in viewing mode."""
        if self._mode == PanelMode.VIEWING and self._current_view == ViewType.NOTES:
            notes = self.notes_editor.get_markdown()

            # Only save and emit if content actually changed
            if notes == self._cached_notes:
                return

            self._cached_notes = notes  # Update cache

            if self._viewing_rec_id:
                self.db.save_notes(self._viewing_rec_id, notes)
                self.metadata_changed.emit(self._viewing_rec_id)
                logger.debug("Notes saved for recording %s", self._viewing_rec_id)
            elif self._viewing_event_id:
                self.db.save_calendar_event_notes(self._viewing_event_id, notes)
                logger.debug("Notes saved for event %s", self._viewing_event_id)

    def _on_timestamp_clicked(self, ms: int) -> None:
        """Handle click on a transcript timestamp to seek audio."""
        if self.audio_player.isVisible():
            # Stop seeking/playing briefly to set position reliably
            self.audio_player.player.setPosition(ms)
            self.audio_player.play()

    def _on_utterances_changed(self, utterances: list[dict]):
        """Handle utterances being edited (speaker reassignment)."""
        if self._viewing_rec_id:
            self._cached_utterances = utterances
            self.db.update_utterances(self._viewing_rec_id, utterances_to_json(utterances))
            self._update_speaker_chips()  # Refresh header chips (speaker list may have changed)
            logger.debug("Utterances updated for %s", self._viewing_rec_id)

    def _on_speaker_names_changed(self, speaker_names: dict[str, str]):
        """Handle speaker names being edited."""
        if self._viewing_rec_id:
            suggestions_changed = False
            for key, new_name in speaker_names.items():
                old_name = self._cached_speaker_names.get(key)
                if (
                    new_name
                    and new_name.lower() != "me"
                    and new_name != old_name
                    and not _is_generic_speaker(new_name)
                ):
                    self.db.upsert_speaker_profile(new_name)
                    suggestions_changed = True

            if suggestions_changed:
                self._refresh_speaker_suggestions()

            self._cached_speaker_names = speaker_names
            self.db.save_speaker_names(self._viewing_rec_id, json.dumps(speaker_names))
            self._update_speaker_chips()  # Refresh header chips
            self.metadata_changed.emit(self._viewing_rec_id)
            logger.debug("Speaker names updated for %s", self._viewing_rec_id)

    def _rename_meeting_from_header(self):
        """Rename meeting when clicking the header title."""
        if not self._viewing_rec_id:
            return

        current_title = self.header_title.text()
        new_title, ok = QInputDialog.getText(self, "Rename Meeting", "Title:", text=current_title)

        if ok and new_title and new_title != current_title:
            self.db.update_recording_title(self._viewing_rec_id, new_title)
            self.header_title.setText(new_title)
            self.metadata_changed.emit(self._viewing_rec_id)
            # Notify left panel to refresh
            if self.on_history_changed:
                self.on_history_changed()

    def on_meeting_renamed(self, rec_id: str, new_title: str):
        """Handle meeting rename from left panel."""
        if self._viewing_rec_id == rec_id:
            self.header_title.setText(new_title)
            self.metadata_changed.emit(rec_id)

    def _get_notes_text(self) -> str:
        """Get markdown text from notes editor."""
        return self.notes_editor.get_markdown()

    def _set_notes_text(self, text: str) -> None:
        """Set markdown text in notes editor."""
        self.notes_editor.set_markdown(text)

    def _update_timer(self):
        """Update timer display and poll events."""
        if self.recording_session:
            self._update_elapsed_time()
            self._poll_recording_events()
        self._poll_device_events()

    def _update_elapsed_time(self):
        """Update the elapsed time display."""
        if self.is_paused:
            current_pause = time.time() - self.pause_start_time
            elapsed = (
                time.time() - self.recording_start_time - self.recording_paused_time - current_pause
            )
        else:
            elapsed = time.time() - self.recording_start_time - self.recording_paused_time

        elapsed = max(0.0, elapsed)
        mins = int(elapsed // 60)
        secs = int(elapsed % 60)

        if self.is_paused:
            self.status_label.setText(f"Paused: {mins:02d}:{secs:02d}")
        elif self._disconnected_tracks:
            self.status_label.setText(f"Recording: {mins:02d}:{secs:02d} · Reconnecting…")
        else:
            self.status_label.setText(f"Recording: {mins:02d}:{secs:02d}")

        self.recording_telemetry.emit(elapsed, self._last_mic_level, self._last_system_level)

    def _update_track_status_display(self) -> None:
        """Apply or clear amber status styling in MiddlePanel for disconnected tracks."""
        warning = self.current_track_warning
        if warning:
            self.status_label.setStyleSheet(STATUS_LABEL_PAUSED)
            self.status_label.setToolTip(warning)
        elif self.is_paused:
            self.status_label.setStyleSheet(STATUS_LABEL_PAUSED)
            self.status_label.setToolTip("")
        else:
            self.status_label.setStyleSheet("")
            self.status_label.setToolTip("")
        self.track_warning_changed.emit(warning)

    def _revert_mic_combo_to_current(self) -> None:
        """Revert mic_combo selection to self._current_mic_id (including None)."""
        for i in range(self.mic_combo.count()):
            if self.mic_combo.itemData(i) == self._current_mic_id:
                self.mic_combo.blockSignals(True)
                self.mic_combo.setCurrentIndex(i)
                self.mic_combo.blockSignals(False)
                break

    def _poll_recording_events(self):
        """Poll and handle recording events."""
        if self.recording_session is None:
            return
        try:
            events = self.recording_session.poll_events()
            for event in events:
                if event.type_ == "levels":
                    if event.mic_level is not None:
                        self._last_mic_level = float(event.mic_level)
                        self.mic_level_bar.setValue(min(100, int(event.mic_level * 100)))
                    if event.system_level is not None:
                        self._last_system_level = float(event.system_level)
                        self.sys_level_bar.setValue(min(100, int(event.system_level * 100)))

                    # Silence detection (skip when paused)
                    if not self.is_paused:
                        mic = event.mic_level or 0.0
                        sys = event.system_level or 0.0
                        if mic < SILENCE_THRESHOLD and sys < SILENCE_THRESHOLD:
                            if self._silence_start_time is None:
                                self._silence_start_time = time.time()
                            elif (
                                not self._silence_notified
                                and time.time() - self._silence_start_time
                                >= SILENCE_NOTIFICATION_SECONDS
                            ):
                                self._silence_notified = True
                                self.silence_detected.emit()
                                logger.info(
                                    "Extended silence detected (>%ds)", SILENCE_NOTIFICATION_SECONDS
                                )
                        else:
                            # Reset on any audio activity
                            self._silence_start_time = None
                            self._silence_notified = False
                elif event.type_ == "paused":
                    self.is_paused = True
                    self.pause_start_time = time.time()
                    self.pause_btn.setText("Resume")
                    self._update_track_status_display()
                    # Reset silence tracking so pause duration isn't counted
                    self._silence_start_time = None
                    self._silence_notified = False
                elif event.type_ == "resumed":
                    self.is_paused = False
                    self.recording_paused_time += time.time() - self.pause_start_time
                    self.pause_btn.setText("Pause")
                    self._update_track_status_display()
                    # Reset silence tracking to start fresh after resume
                    self._silence_start_time = None
                    self._silence_notified = False
                elif event.type_ == "stopped":
                    self._stop_recording()
                elif event.type_ == "error":
                    self._handle_audio_error(event.message)
                elif event.type_ == "pipewire_disconnected":
                    self._disconnected_tracks["pipewire"] = "Audio server reconnecting…"
                    self.status_label.setText("Reconnecting...")
                    self._update_track_status_display()
                elif event.type_ == "track_disconnected":
                    track = getattr(event, "track", None) or "audio"
                    track_label = (
                        "Microphone"
                        if track == "mic"
                        else "System audio"
                        if track == "system"
                        else track
                    )
                    reason = (
                        getattr(event, "message", None)
                        or f"{track_label} disconnected — reconnecting"
                    )
                    self._disconnected_tracks[track] = reason
                    logger.warning("Audio track disconnected (%s): %s", track, reason)
                    self._update_track_status_display()
                elif event.type_ == "track_connected":
                    track = getattr(event, "track", None) or "audio"
                    self._disconnected_tracks.pop(track, None)
                    self._disconnected_tracks.pop("pipewire", None)
                    logger.info(
                        "Audio track connected (%s): %s",
                        track,
                        getattr(event, "device_id", None),
                    )
                    self._update_track_status_display()
                elif event.type_ == "started":
                    self._disconnected_tracks.clear()
                    self.status_label.setText("Recording...")
                    self._update_track_status_display()
                elif event.type_ == "mic_switched":
                    new_id = event.device_id
                    self._current_mic_id = new_id
                    logger.info("Mic switched to: %s", new_id or "Follow System Default")
                elif event.type_ == "mic_switch_failed":
                    logger.warning("Mic switch failed: %s", event.message)
                    self._revert_mic_combo_to_current()
        except Exception as e:
            logger.error("Error polling events: %s", e)

    def _poll_device_events(self):
        """Poll device monitor for hot-plug events."""
        if self.device_monitor:
            try:
                device_events = self.device_monitor.poll()
                for event in device_events:
                    # Only react to real device changes (ignore spurious events with no name)
                    if event.type_ in ["added", "removed"] and event.device_name:
                        logger.info("Device %s: %s", event.type_, event.device_name)
                        self.refresh_devices()
                        break
            except Exception as e:
                logger.error("Error polling device events: %s", e)

    def poll_device_events(self) -> None:
        """Public wrapper to poll PipeWire device hot-plug events."""
        self._poll_device_events()

    def _on_mic_combo_changed(self, index: int):
        """Handle mic combo selection change - persist routing choice and switch mic if recording."""
        if not self._has_microphone or index < 0:
            return

        new_mic_id = self.mic_combo.itemData(index)
        config.set("mic_device_id", new_mic_id)

        if not self.recording_session:
            return

        if new_mic_id == self._current_mic_id:
            return

        # Switch mic mid-recording (None switches back to Follow System Default)
        try:
            self.recording_session.switch_mic(new_mic_id)
            logger.info("Requesting mic switch to: %s", new_mic_id or "Follow System Default")
        except Exception as e:
            logger.error("Failed to switch mic: %s", e)
            self._revert_mic_combo_to_current()

    def _handle_audio_error(self, error_msg: str):
        """Handle audio errors."""
        friendly_msg = error_msg
        if "PipeWire" in error_msg:
            if "connection" in error_msg.lower():
                friendly_msg = "Lost connection to audio server. Check settings or restart."
            else:
                friendly_msg = f"Audio server error: {error_msg}"
        elif "device" in error_msg.lower() and "not found" in error_msg.lower():
            friendly_msg = "Microphone not found. It may have been unplugged."

        logger.error("Audio Error: %s", error_msg)
        self.status_label.setText("Error occurred")
        if self._shutting_down:
            return
        QMessageBox.critical(self, "Audio Error", friendly_msg)

    def _start_transcription(self):
        """Start transcription."""
        if self._shutting_down:
            return

        if not self.transcription_manager:
            return

        # Determine which recording to transcribe
        session_dir: str | None = None
        rec_id: str | None = None
        if self._mode == PanelMode.VIEWING and self._viewing_rec_id:
            rec = self.db.get_recording(self._viewing_rec_id)
            if not rec:
                QMessageBox.warning(self, "Error", "Recording not found.")
                return
            session_dir = os.path.dirname(rec["mic_path"])
            rec_id = self._viewing_rec_id
        elif self.current_session_dir is not None and self.current_rec_id is not None:
            session_dir = self.current_session_dir
            rec_id = self.current_rec_id

        if not session_dir or not rec_id:
            return

        if not os.path.exists(session_dir):
            QMessageBox.warning(self, "Error", f"Directory not found: {session_dir}")
            return

        # Submit to manager
        self.transcription_manager.submit(rec_id, session_dir)

    def _on_transcription_job_started(self, rec_id: str):
        """Handle transcription job start signal."""
        # Only update UI if we're viewing this recording or it's the current/just-finished one
        if rec_id == self._viewing_rec_id or rec_id == self.current_rec_id:
            self.transcribe_btn.setEnabled(False)
            self.transcribe_btn.setText("Transcribing...")
            self.status_label.setText("Transcribing...")

    def _on_transcription_job_finished(self, rec_id: str, json_str: str):
        """Handle transcription completion."""
        # Refresh left panel via signal
        if self.on_history_changed:
            self.on_history_changed()

        # Only update content if we're viewing this recording or we're idle and it's the current one
        is_viewing = rec_id == self._viewing_rec_id
        is_just_finished = rec_id == self.current_rec_id and self._mode == PanelMode.IDLE

        if not is_viewing and not is_just_finished:
            return

        self.status_label.setText("Transcription Complete")
        self.transcribe_btn.setEnabled(True)
        self.transcribe_btn.setText("Re-transcribe")

        result = parse_transcription_result(json_str)
        utterances = result.get("utterances", [])
        display_text = format_transcript_display(result["transcript"], result["summary"])

        # Update cached data
        self._cached_utterances = utterances
        self._cached_transcript = display_text
        self._cached_speaker_names = {}  # Reset speaker names on new transcription

        # Update speaker chips in header
        self._update_speaker_chips()

        # Display using diarized view if utterances available
        if utterances:
            self.diarized_transcript_view.set_utterances(utterances, {})
            self.content_stack.setCurrentIndex(2)  # Diarized view
        else:
            # Fallback to plain text viewer
            notes = self.db.get_notes(rec_id)
            if notes:
                display_text = f"## Notes\n{notes}\n\n{display_text}"
            self.transcript_viewer.set_markdown(display_text)
            self.content_stack.setCurrentIndex(1)

    def _on_transcription_job_partial(self, rec_id: str, json_str: str):
        """Handle a partial/truncated transcription recovery."""
        # Refresh left panel via signal
        if self.on_history_changed:
            self.on_history_changed()

        # Only update content if we're viewing this recording
        if rec_id != self._viewing_rec_id:
            return

        self.status_label.setText("Partial Transcription")
        self.transcribe_btn.setEnabled(True)
        self.transcribe_btn.setText("Re-transcribe")

        result = parse_transcription_result(json_str)
        utterances = result.get("utterances", [])
        display_text = format_transcript_display(result["transcript"], result.get("summary", ""))

        self._cached_utterances = utterances
        self._cached_transcript = display_text

        if utterances:
            self.diarized_transcript_view.set_utterances(utterances, {})
            self.content_stack.setCurrentIndex(2)  # Diarized view
        else:
            self.transcript_viewer.set_markdown(display_text)
            self.content_stack.setCurrentIndex(1)

    def _on_transcription_job_error(self, rec_id: str, error_msg: str):
        """Handle transcription error."""
        if rec_id == self._viewing_rec_id or (
            rec_id == self.current_rec_id and self._mode == PanelMode.IDLE
        ):
            self.status_label.setText("Transcription Failed")
            self.transcribe_btn.setEnabled(True)
            self.transcribe_btn.setText("Transcribe")
            if self._shutting_down:
                return
            QMessageBox.warning(self, "Transcription Error", error_msg)

    def cleanup(self, timeout_ms: int = 2000) -> tuple[bool, EnhanceWorker | None]:
        """Stop any running enhancement worker during shutdown.

        Returns ``(True, None)`` if the worker finished or was not running,
        and ``(False, worker)`` if it is still running after the timeout.
        A running QThread is never destroyed here; the caller is responsible
        for keeping the returned worker alive until its ``done`` signal fires.
        """
        worker = self._enhance_worker
        if worker is None or not worker.isRunning():
            self._enhance_worker = None
            return True, None

        logger.debug("Waiting for enhancement worker to finish...")
        worker.cancel()
        if worker.wait(timeout_ms):
            self._enhance_worker = None
            return True, None

        logger.warning("Enhancement worker did not stop within timeout")
        self._enhance_worker = None
        return False, worker

    def _start_enhancement(self):
        """Start AI enhancement of notes."""
        if not config.get("api_key"):
            QMessageBox.warning(self, "Missing API Key", "Set your Gemini API Key in Settings.")
            return

        if not self._cached_notes or not self._cached_transcript:
            QMessageBox.warning(
                self, "Cannot Enhance", "Both notes and transcript are required for enhancement."
            )
            return

        # Get summary if available
        summary = None
        if self._viewing_rec_id:
            transcript_data = self.db.get_transcript(self._viewing_rec_id)
            if transcript_data:
                summary = transcript_data.get("summary")

        # Update UI
        self.enhance_notes_btn.setEnabled(False)
        self.enhance_notes_btn.setText("Enhancing...")
        self.status_label.setText("Generating enhanced notes...")

        # Extract just the transcript text (remove summary header if present)
        transcript_text = self._cached_transcript
        if transcript_text.startswith("## Summary"):
            # Find where transcript section starts
            transcript_marker = "## Transcript\n"
            idx = transcript_text.find(transcript_marker)
            if idx != -1:
                transcript_text = transcript_text[idx + len(transcript_marker) :]

        self._enhance_worker = EnhanceWorker(self._cached_notes, transcript_text, summary)
        self._enhance_worker.notes_ready.connect(self._on_enhancement_finished)
        self._enhance_worker.error.connect(self._on_enhancement_error)
        self._enhance_worker.done.connect(lambda worker=self._enhance_worker: worker.deleteLater())
        self._enhance_worker.start()

    def _on_enhancement_finished(self, enhanced_notes: str):
        """Handle enhancement completion."""
        self._enhance_worker = None
        self.status_label.setText("Enhancement Complete")
        self.enhance_notes_btn.setEnabled(True)
        self.enhance_notes_btn.setText("Regenerate Enhanced Notes")
        self.enhance_notes_btn.setVisible(False)

        # Update cache and display
        self._cached_enhanced = enhanced_notes
        self.transcript_viewer.set_markdown(enhanced_notes)

        # Save to DB
        if self._viewing_rec_id:
            self.db.save_enhanced_notes(self._viewing_rec_id, enhanced_notes)
            if self.on_history_changed:
                self.on_history_changed()

    def _on_enhancement_error(self, error_msg: str):
        """Handle enhancement error."""
        self._enhance_worker = None
        self.status_label.setText("Enhancement Failed")
        self.enhance_notes_btn.setEnabled(True)
        self.enhance_notes_btn.setText("Generate Enhanced Notes")
        if self._shutting_down:
            return
        QMessageBox.warning(self, "Enhancement Error", error_msg)

    def focus_notes(self):
        """Focus the notes editor."""
        self.content_stack.setCurrentIndex(0)
        self.notes_editor.setFocus()

    @property
    def is_recording(self) -> bool:
        """Check if currently recording."""
        return self.recording_session is not None

    @property
    def mode(self) -> int:
        """Get current mode."""
        return self._mode
