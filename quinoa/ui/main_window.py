"""Main application window - 3-column layout."""

import contextlib
import logging
from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt, QThread, QTimer
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import QApplication, QMainWindow, QMessageBox, QSplitter

from quinoa.audio.call_controller import CallController, CallState, CallStatus
from quinoa.audio.compression_worker import CompressionWorker
from quinoa.calendar import is_authenticated as calendar_is_authenticated
from quinoa.calendar.notification_worker import NotificationWorker
from quinoa.calendar.sync_worker import CalendarSyncWorker
from quinoa.calendar.utils import parse_attendee_names
from quinoa.config import config
from quinoa.constants import (
    CALL_POLL_INTERVAL_MS,
    FILE_SEARCH_DELAY_MS,
    LEFT_PANEL_MIN_WIDTH,
    LEFT_PANEL_WIDTH,
    RIGHT_PANEL_WIDTH,
    SILENCE_NOTIFICATION_SECONDS,
    SPLITTER_DEFAULT_SIZES,
    WINDOW_MIN_HEIGHT,
    WINDOW_MIN_WIDTH,
)
from quinoa.datetime_utils import to_local_naive
from quinoa.search.file_search import FileSearchManager
from quinoa.search.sync_worker import SyncWorker
from quinoa.storage.database import Database
from quinoa.transcription.manager import TranscriptionManager
from quinoa.ui.calendar_panel import CalendarPanel
from quinoa.ui.hover_pill import HoverPill, HoverPillState
from quinoa.ui.middle_panel import MiddlePanel
from quinoa.ui.right_panel import RightPanel
from quinoa.ui.settings_dialog import SettingsDialog
from quinoa.ui.tray_icon import TrayIconManager

if TYPE_CHECKING:
    from quinoa.ui.right_panel import MeetingContext

logger = logging.getLogger("quinoa")

# Process-lifetime set for workers that could not be stopped before the main
# window was closed.  They are held here (and deleted via their unconditional
# ``done`` signal) instead of being destroyed while their QThread is still
# running.  ``terminate()`` is never used.
_PENDING_WORKERS: set[QThread] = set()


def _stash_pending_worker(worker: QThread) -> None:
    """Keep a timed-out worker alive until its ``done`` signal fires."""
    _PENDING_WORKERS.add(worker)
    done_signal = getattr(worker, "done", None)
    if done_signal is not None:
        with contextlib.suppress(Exception):
            done_signal.connect(lambda w=worker: _release_pending_worker(w))


def _release_pending_worker(worker: QThread) -> None:
    """Remove a worker from the pending set and schedule deletion."""
    with contextlib.suppress(KeyError):
        _PENDING_WORKERS.remove(worker)
    worker.deleteLater()


class MainWindow(QMainWindow):
    """Main application window with 3-column layout."""

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Quinoa")
        self.setMinimumSize(WINDOW_MIN_WIDTH, WINDOW_MIN_HEIGHT)

        # Database
        self.db = Database()

        # Transcription Manager
        self.transcription_manager = TranscriptionManager(self.db, self)
        self.transcription_manager.job_finished.connect(self._on_transcription_finished)
        # Always connect the sync queue handler.  It persists a pending sync
        # state even when File Search initialization has not created a worker.
        self.transcription_manager.job_finished.connect(self._queue_sync_after_transcription)

        # File Search components (initialized later if enabled)
        self._file_search: FileSearchManager | None = None
        self._sync_worker: SyncWorker | None = None

        # Calendar sync worker (initialized later if authenticated)
        self._calendar_sync_worker: CalendarSyncWorker | None = None

        # Notification worker (initialized later if calendar is authenticated)
        self._notification_worker: NotificationWorker | None = None

        # Compression worker (for converting WAV -> FLAC after transcription)
        self._compression_worker: CompressionWorker | None = None

        # Flag to distinguish quit vs minimize-to-tray
        self._quitting = False

        # Guard to ensure cleanup only runs once during shutdown
        self._shutdown_started = False

        # Last stopped recording ID (used by Hover Pill post-stop [Open] action)
        self._last_stopped_rec_id: str | None = None

        # PipeWire Call lifecycle controller (ADR 0001)
        self.call_controller = CallController(
            meeting_provider=self.db.get_todays_calendar_events,
            on_auto_stop=self._on_call_auto_stop,
            on_call_detected_changed=self._on_call_detected_changed,
        )

        # Hover Pill compact floating overlay (ADR 0003)
        self.hover_pill = HoverPill()
        saved_pill_pos = config.get("hover_pill_position")
        if (
            isinstance(saved_pill_pos, list)
            and len(saved_pill_pos) == 2
            and all(isinstance(v, int) for v in saved_pill_pos)
        ):
            self.hover_pill.set_custom_position(saved_pill_pos[0], saved_pill_pos[1])
        self.hover_pill.position_changed.connect(
            lambda x, y: config.set("hover_pill_position", [x, y])
        )
        self.hover_pill.record_requested.connect(self._on_hover_pill_record_requested)
        self.hover_pill.dismiss_requested.connect(self._on_hover_pill_dismiss_requested)
        self.hover_pill.ignore_app_requested.connect(self._on_hover_pill_ignore_app_requested)
        self.hover_pill.stop_requested.connect(self._on_hover_pill_stop_requested)
        self.hover_pill.notes_requested.connect(self._on_hover_pill_notes_requested)
        self.hover_pill.keep_recording_requested.connect(
            self._on_hover_pill_keep_recording_requested
        )
        self.hover_pill.stop_now_requested.connect(self._on_hover_pill_stop_now_requested)
        self.hover_pill.open_requested.connect(self._on_hover_pill_open_requested)

        # Create main splitter (horizontal, 3 columns)
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setHandleWidth(6)
        self.setCentralWidget(self.splitter)

        # Left panel - Calendar/Navigation
        self.left_panel = CalendarPanel(self.db)
        self.left_panel.setMinimumWidth(LEFT_PANEL_MIN_WIDTH)
        self.left_panel.meeting_selected.connect(self._on_calendar_meeting_selected)
        self.left_panel.recording_selected.connect(self._on_meeting_selected)
        self.left_panel.search_result_selected.connect(self._on_search_result_selected)
        self.left_panel.new_meeting_requested.connect(self._on_new_meeting)
        self.left_panel.settings_requested.connect(self._open_settings)
        self.splitter.addWidget(self.left_panel)

        # Middle panel - Notes/Transcript + Recording controls
        self.middle_panel = MiddlePanel(
            db=self.db,
            transcription_manager=self.transcription_manager,
            on_history_changed=self._on_history_changed,
        )
        self.middle_panel.recording_state_changed.connect(self._on_recording_state_changed)
        self.middle_panel.recording_started.connect(self._on_recording_started)
        self.middle_panel.recording_stopped.connect(self._on_recording_stopped)
        self.middle_panel.silence_detected.connect(self._on_silence_detected)
        self.middle_panel.metadata_changed.connect(self._on_meeting_metadata_changed)
        self.middle_panel.track_warning_changed.connect(self._on_track_warning_changed)
        self.middle_panel.recording_telemetry.connect(self._on_recording_telemetry)
        self.left_panel.meeting_renamed.connect(self.middle_panel.on_meeting_renamed)
        self.left_panel.meeting_renamed.connect(self._on_meeting_renamed)
        self.splitter.addWidget(self.middle_panel)

        # Right panel - AI Chat
        self.right_panel = RightPanel(db=self.db)
        self.right_panel.citation_clicked.connect(self._on_citation_clicked)
        self.splitter.addWidget(self.right_panel)

        # Restore splitter sizes from config or use defaults
        saved_sizes = config.get("splitter_sizes")
        if saved_sizes and len(saved_sizes) == 3:
            self.splitter.setSizes(saved_sizes)
        else:
            self.splitter.setSizes(SPLITTER_DEFAULT_SIZES)

        # Restore collapsed states from config
        self._left_collapsed = config.get("left_panel_collapsed", False)
        self._right_collapsed = config.get("right_panel_collapsed", False)
        self._left_size = LEFT_PANEL_WIDTH
        self._right_size = RIGHT_PANEL_WIDTH

        # Apply collapsed states if needed
        if self._left_collapsed:
            sizes = self.splitter.sizes()
            self._left_size = sizes[0] if sizes[0] > 0 else LEFT_PANEL_WIDTH
            sizes[0] = 0
            self.splitter.setSizes(sizes)

        if self._right_collapsed:
            sizes = self.splitter.sizes()
            self._right_size = sizes[2] if sizes[2] > 0 else RIGHT_PANEL_WIDTH
            sizes[2] = 0
            self.splitter.setSizes(sizes)

        # Setup shortcuts
        self._setup_shortcuts()

        # Setup tray icon (with bounded retry timer for KDE Plasma login StatusNotifier race)
        self.tray_manager = TrayIconManager(self)
        self.tray_manager.setup()
        self._tray_retry_timer = QTimer(self)
        self._tray_retry_timer.timeout.connect(self._retry_tray_setup)
        self._tray_retry_attempts = 0
        self._tray_max_retries = 30

        # Initialize File Search if enabled
        self._init_file_search()

        # Initialize Calendar sync if authenticated
        self._init_calendar_sync()

        # Initialize notification worker if calendar is authenticated
        self._init_notification_worker()

        # Initialize compression worker for background WAV -> FLAC conversion
        self._init_compression_worker()

        # Persistent background polling timer for PipeWire Call detection & device hotplug
        self._call_poll_timer = QTimer(self)
        self._call_poll_timer.timeout.connect(self._poll_call_lifecycle)
        self._call_poll_timer.start(CALL_POLL_INTERVAL_MS)

    def _setup_shortcuts(self):
        """Setup keyboard shortcuts."""
        # Start/Stop Recording (Ctrl+R)
        QShortcut(QKeySequence("Ctrl+R"), self).activated.connect(self.toggle_recording)

        # Pause/Resume (Space) - only when not editing text
        QShortcut(QKeySequence("Space"), self).activated.connect(self._handle_space)

        # Focus notes (Ctrl+N)
        QShortcut(QKeySequence("Ctrl+N"), self).activated.connect(self._focus_notes)

        # Toggle left panel (Ctrl+[)
        QShortcut(QKeySequence("Ctrl+["), self).activated.connect(self._toggle_left_panel)

        # Toggle right panel (Ctrl+])
        QShortcut(QKeySequence("Ctrl+]"), self).activated.connect(self._toggle_right_panel)

        # Quit (Ctrl+Q)
        QShortcut(QKeySequence("Ctrl+Q"), self).activated.connect(self.request_quit)

    def _handle_space(self):
        """Handle space key - pause/resume if recording, otherwise ignore."""
        # Only pause/resume if we're recording and not focused on a text input
        focus_widget = self.focusWidget()
        if focus_widget and hasattr(focus_widget, "toPlainText"):
            # Focus is on a text editor, let it handle space
            return

        if self.middle_panel.is_recording:
            self.middle_panel.toggle_pause()

    def toggle_recording(self):
        """Toggle recording state."""
        self.middle_panel.toggle_recording()

    def request_quit(self) -> None:
        """Sole explicit quit entrypoint: set intent and close the window."""
        if self._quitting:
            return
        self._quitting = True
        self.close()

    def _cleanup_for_exit(self) -> None:
        """Idempotent shutdown: stop recording first, then clean up workers."""
        if self._shutdown_started:
            return
        self._shutdown_started = True

        # Stop Call lifecycle polling, tray retry timer, and close Hover Pill overlay
        self._call_poll_timer.stop()
        self._tray_retry_timer.stop()
        self.hover_pill.hide_pill()
        self.hover_pill.close()

        try:
            self.middle_panel.stop_recording_for_shutdown()
        except Exception:
            logger.exception("Unexpected error stopping recording during shutdown")

        self._save_window_state()

        # Stop sync worker
        if self._sync_worker:
            self._sync_worker.stop()
            self._sync_worker.wait(3000)

        # Stop transcription jobs
        if self.transcription_manager:
            self.transcription_manager.cancel_all()

        # Stop calendar sync worker
        self._stop_calendar_sync()

        # Stop notification worker
        self._stop_notification_worker()

        # Stop compression worker
        self._stop_compression_worker()

        # Stop any running UI workers (enhancement, chat).  If a worker
        # does not finish in time, keep it in the process-lifetime pending
        # set until its unconditional ``done`` signal cleans it up.
        pending: QThread | None
        finished, pending = self.middle_panel.cleanup()
        if not finished and pending is not None:
            _stash_pending_worker(pending)
        finished, pending = self.right_panel.cleanup()
        if not finished and pending is not None:
            _stash_pending_worker(pending)

        # Stop device monitor
        self.middle_panel.stop_device_monitor()

        # Clean up D-Bus / tray
        self.tray_manager.cleanup()

    def _focus_notes(self):
        """Focus the notes editor."""
        self.middle_panel.focus_notes()

    def _toggle_left_panel(self):
        """Toggle left panel visibility."""
        sizes = self.splitter.sizes()

        if self._left_collapsed:
            # Expand
            sizes[0] = self._left_size
            self._left_collapsed = False
        else:
            # Collapse
            self._left_size = sizes[0] if sizes[0] > 0 else LEFT_PANEL_WIDTH
            sizes[0] = 0
            self._left_collapsed = True

        self.splitter.setSizes(sizes)

    def _toggle_right_panel(self):
        """Toggle right panel visibility."""
        sizes = self.splitter.sizes()

        if self._right_collapsed:
            # Expand
            sizes[2] = self._right_size
            self._right_collapsed = False
        else:
            # Collapse
            self._right_size = sizes[2] if sizes[2] > 0 else RIGHT_PANEL_WIDTH
            sizes[2] = 0
            self._right_collapsed = True

        self.splitter.setSizes(sizes)

    def _init_file_search(self) -> None:
        """Initialize File Search if enabled and API key is configured."""
        api_key = config.get("api_key")
        file_search_enabled = config.get("file_search_enabled", False)

        if not api_key or not file_search_enabled:
            logger.debug(
                "File Search not initialized: enabled=%s, has_key=%s",
                file_search_enabled,
                bool(api_key),
            )
            return

        try:
            # Get existing store name if any
            store_name = config.get("file_search_store_name")

            # Initialize File Search manager
            self._file_search = FileSearchManager(api_key, store_name)
            self.right_panel.set_file_search(self._file_search)

            # Initialize sync worker
            self._sync_worker = SyncWorker(self.db, self._file_search)
            self._sync_worker.store_ready.connect(self._on_store_ready)
            self._sync_worker.sync_completed.connect(self._on_sync_completed)
            self._sync_worker.sync_failed.connect(self._on_sync_failed)

            # Start sync worker and queue existing unsynced recordings
            self._sync_worker.queue_all_unsynced()
            self._sync_worker.start()

            logger.info("File Search initialized")

        except Exception as e:
            logger.error("Failed to initialize File Search: %s", e)
            self._file_search = None
            self._sync_worker = None

    def _init_calendar_sync(self) -> None:
        """Initialize Calendar sync worker if authenticated."""
        if self._calendar_sync_worker is not None:
            logger.debug("Calendar sync worker already running")
            return

        if not calendar_is_authenticated():
            logger.debug("Calendar sync not initialized: not authenticated")
            return

        try:
            self._calendar_sync_worker = CalendarSyncWorker(self.db)
            self._calendar_sync_worker.sync_started.connect(self._on_calendar_sync_started)
            self._calendar_sync_worker.sync_completed.connect(self._on_calendar_sync_completed)
            self._calendar_sync_worker.sync_failed.connect(self._on_calendar_sync_failed)
            self._calendar_sync_worker.events_updated.connect(self._on_calendar_events_updated)
            self._calendar_sync_worker.start()
            logger.info("Calendar sync worker started")
        except Exception as e:
            logger.error("Failed to initialize Calendar sync: %s", e)
            self._calendar_sync_worker = None

    def _stop_calendar_sync(self) -> None:
        """Stop the calendar sync worker."""
        if self._calendar_sync_worker:
            self._calendar_sync_worker.stop()
            self._calendar_sync_worker.wait(2000)
            self._calendar_sync_worker = None
            logger.info("Calendar sync worker stopped")

    def _init_notification_worker(self) -> None:
        """Initialize the notification worker if calendar is authenticated."""
        if self._notification_worker is not None:
            logger.debug("Notification worker already running")
            return

        if not calendar_is_authenticated():
            logger.debug("Notification worker not initialized: calendar not authenticated")
            return

        try:
            self._notification_worker = NotificationWorker(self.db)
            self._notification_worker.set_call_detected(self.call_controller.is_call_detected())
            self._notification_worker.notify.connect(self._on_meeting_notification)
            self._notification_worker.recording_reminder.connect(self._on_recording_reminder)

            # Feed recording state to the notification worker
            self.middle_panel.recording_state_changed.connect(
                self._notification_worker.set_recording_state
            )

            # Connect tray notification click to show window (via TrayIconManager signal
            # so the connection survives any future icon recreation)
            self.tray_manager.message_clicked.connect(self._on_notification_clicked)
            self.tray_manager.start_recording_requested.connect(
                self._on_notification_start_recording
            )

            self._notification_worker.start()
            logger.info("Notification worker started")
        except Exception as e:
            logger.error("Failed to initialize notification worker: %s", e)
            self._notification_worker = None

    def _stop_notification_worker(self) -> None:
        """Stop the notification worker."""
        if self._notification_worker:
            self._notification_worker.stop()
            self._notification_worker.wait(2000)
            self._notification_worker = None
            logger.info("Notification worker stopped")

    def _on_meeting_notification(self, title: str, message: str, duration_ms: int) -> None:
        """Handle meeting notification from worker."""
        self.tray_manager.show_message(title, message, duration_ms)

    def _on_recording_reminder(self, event_id: str, title: str) -> None:
        """Handle recording reminder — meeting started but not recording."""
        self.tray_manager.show_message(
            "Not Recording",
            f'Your meeting "{title}" has started.\nClick to open Quinoa.',
            10000,  # Persistent-ish: 10 seconds
            event_id=event_id,
            show_action=True,
        )

    def _on_notification_start_recording(self, event_id: str) -> None:
        """Handle 'Start Recording' action from a D-Bus notification."""
        # Ensure window is visible if we're starting a recording
        self.show()
        self.activateWindow()

        self.middle_panel.start_recording_for_event(event_id)

    def _on_notification_clicked(self) -> None:
        """Handle user clicking a notification — show and activate the window."""
        self.show()
        self.activateWindow()

    def _on_silence_detected(self) -> None:
        """Handle extended silence during recording."""
        self.tray_manager.show_message(
            "Silence Detected",
            f"No audio activity for {SILENCE_NOTIFICATION_SECONDS} seconds."
            "\nYou may want to stop recording.",
            10000,
        )

    def _init_compression_worker(self) -> None:
        """Initialize background compression worker."""
        try:
            self._compression_worker = CompressionWorker(self.db)
            self._compression_worker.compression_started.connect(
                lambda rec_id: logger.debug("Compressing recording %s", rec_id)
            )
            self._compression_worker.compression_completed.connect(
                lambda rec_id, count: logger.info(
                    "Compressed %d files for recording %s", count, rec_id
                )
            )
            self._compression_worker.compression_failed.connect(
                lambda rec_id, err: logger.warning("Compression failed for %s: %s", rec_id, err)
            )
            self._compression_worker.start()
            logger.info("Compression worker started")
        except Exception as e:
            logger.error("Failed to start compression worker: %s", e)
            self._compression_worker = None

    def _stop_compression_worker(self) -> None:
        """Stop the compression worker."""
        if self._compression_worker:
            self._compression_worker.stop()
            self._compression_worker.wait(2000)
            self._compression_worker = None
            logger.info("Compression worker stopped")

    def _on_calendar_sync_started(self) -> None:
        """Handle calendar sync started."""
        logger.debug("Calendar sync started")

    def _on_calendar_sync_completed(self, count: int) -> None:
        """Handle calendar sync completed."""
        logger.debug("Calendar sync completed: %d events", count)

    def _on_calendar_sync_failed(self, error: str) -> None:
        """Handle calendar sync failed."""
        logger.warning("Calendar sync failed: %s", error)

    def _on_calendar_events_updated(self, changed: bool) -> None:
        """Handle calendar events updated - refresh left panel only if data changed."""
        if changed:
            self.left_panel.refresh()

    def _on_calendar_connected(self) -> None:
        """Handle calendar connection from settings dialog."""
        # Start the sync worker
        self._init_calendar_sync()
        # Start notification worker
        self._init_notification_worker()
        # Trigger immediate sync
        if self._calendar_sync_worker:
            self._calendar_sync_worker.sync_now()

    def _on_calendar_disconnected(self) -> None:
        """Handle calendar disconnection from settings dialog."""
        self._stop_calendar_sync()
        self._stop_notification_worker()
        # Clear calendar events from database
        self.db.clear_calendar_events()
        # Refresh left panel
        self.left_panel.refresh()

    def _on_store_ready(self, store_name: str) -> None:
        """Handle store ready signal - save store name to config."""
        config.set("file_search_store_name", store_name)
        self.right_panel.set_enabled(True)
        logger.info("File Search store ready: %s", store_name)

    def _on_sync_completed(self, rec_id: str) -> None:
        """Handle successful sync."""
        logger.debug("Synced recording %s to File Search", rec_id)

    def _on_sync_failed(self, rec_id: str, error: str) -> None:
        """Handle sync failure."""
        logger.warning("Failed to sync recording %s: %s", rec_id, error)

    def _on_meeting_selected(self, rec_id: str):
        """Handle recording selection from left panel."""
        self.middle_panel.load_meeting(rec_id)
        self._update_chat_context_for_recording(rec_id)

    def _on_search_result_selected(self, rec_id: str, search_term: str):
        """Handle search result selection from left panel."""
        self._on_meeting_selected(rec_id)
        # Use singleShot(0) to wait until the next event loop iteration (after rendering)
        QTimer.singleShot(
            0, lambda: self.middle_panel.diarized_transcript_view.highlight_search_term(search_term)
        )

    def _on_calendar_meeting_selected(self, event_id: str):
        """Handle calendar event selection (unrecorded meeting)."""
        # Load the calendar event details in the middle panel
        self.middle_panel.load_calendar_event(event_id)
        self._update_chat_context_for_event(event_id)

    def _on_citation_clicked(self, rec_id: str) -> None:
        """Handle citation click in AI chat."""
        if not self.left_panel.select_meeting(rec_id):
            QMessageBox.information(
                self,
                "Meeting Not Found",
                "This meeting is no longer available or couldn't be located.",
            )

    def _on_new_meeting(self):
        """Handle new meeting request - return to idle/recording mode."""
        if self.middle_panel.recording_session and self.middle_panel.current_rec_id:
            # If recording, navigate back to current recording
            self._on_meeting_selected(self.middle_panel.current_rec_id)
            return

        self.middle_panel.clear_view()
        self.right_panel.set_viewing_context(None)

    def _get_series_context(
        self, folder_id: str, exclude_rec_id: str | None, ctx: "MeetingContext"
    ) -> None:
        """Helper to populate folder/series context for a meeting."""
        folder = self.db.get_folder(folder_id)
        if not folder:
            return

        ctx.folder_name = folder.get("name")

        # Get recent meetings in the same folder for series context
        recent = self.db.get_recordings_in_folder(folder_id, limit=5)
        for r in recent:
            if exclude_rec_id and r["id"] == exclude_rec_id:
                continue

            title = r.get("title", "Untitled")
            date_raw = r.get("started_at", "")
            date_display = date_raw
            if date_raw:
                with contextlib.suppress(ValueError, TypeError):
                    date_display = to_local_naive(date_raw).strftime("%b %d, %Y")

            ctx.recent_meetings.append(f"{title} ({date_display})")

            # Add summary for the most recent 2 meetings in the series
            if len(ctx.summaries) < 2:
                transcript = self.db.get_transcript(r["id"])
                if transcript and transcript.get("summary"):
                    ctx.summaries.append(
                        {
                            "id": r["id"],
                            "title": title,
                            "date": date_display,
                            "summary": transcript["summary"],
                        }
                    )

    def _update_chat_context_for_recording(self, rec_id: str) -> None:
        """Build and set meeting context for the AI chat panel."""
        from quinoa.ui.right_panel import MeetingContext

        rec = self.db.get_recording(rec_id)
        if not rec:
            self.right_panel.set_viewing_context(None)
            return

        ctx = MeetingContext(
            title=rec.get("title"),
            date=rec.get("started_at"),
        )

        # Resolve folder/series context
        folder_id = rec.get("folder_id")
        if folder_id:
            self._get_series_context(folder_id, rec_id, ctx)

        # Resolve attendees from linked calendar event
        event = self.db.get_event_for_recording(rec_id)
        if event:
            ctx.attendees = parse_attendee_names(event.get("attendees"))

        self.right_panel.set_viewing_context(ctx)

    def _update_chat_context_for_event(self, event_id: str) -> None:
        """Build and set meeting context for a calendar event (no recording)."""
        from quinoa.ui.right_panel import MeetingContext

        event = self.db.get_calendar_event(event_id)
        if not event:
            self.right_panel.set_viewing_context(None)
            return

        ctx = MeetingContext(
            title=event.get("title"),
            date=event.get("start_time"),
        )

        # Resolve folder/series context
        folder_id = event.get("folder_id")
        if folder_id:
            self._get_series_context(folder_id, None, ctx)

        # Attendees
        ctx.attendees = parse_attendee_names(event.get("attendees"))

        self.right_panel.set_viewing_context(ctx)

    def ensure_tray_ready(
        self,
        *,
        retry_interval_ms: int = 1000,
        max_retries: int = 30,
    ) -> bool:
        """Ensure the system tray icon is ready, retrying with a bounded timer if needed."""
        if self.tray_manager.is_visible():
            self._tray_retry_timer.stop()
            return True

        self._tray_retry_attempts = 0
        self._tray_max_retries = max(1, max_retries)
        self._tray_retry_timer.start(max(1, retry_interval_ms))
        return False

    def _retry_tray_setup(self) -> None:
        """Retry tray icon registration when StatusNotifierWatcher starts after login."""
        if self._shutdown_started or self._quitting:
            self._tray_retry_timer.stop()
            return

        if self.tray_manager.is_visible():
            self._tray_retry_timer.stop()
            return

        self._tray_retry_attempts += 1
        if self.tray_manager.setup() and self.tray_manager.is_visible():
            self._tray_retry_timer.stop()
            self.tray_manager.set_recording_state(self.middle_panel.is_recording)
            app = QApplication.instance()
            if isinstance(app, QApplication):
                app.setQuitOnLastWindowClosed(False)
            logger.info(
                "System tray icon initialized after %d retry attempt(s)",
                self._tray_retry_attempts,
            )
            return

        if self._tray_retry_attempts >= self._tray_max_retries:
            self._tray_retry_timer.stop()
            logger.warning(
                "System tray did not become available after %d attempts; showing main window",
                self._tray_retry_attempts,
            )
            app = QApplication.instance()
            if isinstance(app, QApplication):
                app.setQuitOnLastWindowClosed(True)
            if not self.isVisible():
                self.showMaximized()

    def _open_settings(self):
        """Open settings dialog."""
        dialog = SettingsDialog(self)
        dialog.calendar_connected.connect(self._on_calendar_connected)
        dialog.calendar_disconnected.connect(self._on_calendar_disconnected)
        dialog.call_ignore_list_changed.connect(self._on_call_ignore_list_changed)
        dialog.exec()

    def _on_call_ignore_list_changed(self, ignored_apps: list[str]) -> None:
        """Reconcile CallController immediately when Call Ignore List is saved in Settings."""
        status = self.call_controller.set_ignore_list(ignored_apps)
        self._sync_hover_pill_from_call_status(status)

    def _on_history_changed(self):
        """Handle history changes."""
        self.left_panel.refresh()

    def _sync_hover_pill_from_call_status(self, status: CallStatus) -> None:
        """Apply a CallStatus snapshot to the Hover Pill without redundant re-presents."""
        if status.state is CallState.CALL_ACTIVE and status.should_prompt:
            if self.hover_pill.state in (HoverPillState.CALL_PROMPT, HoverPillState.ERROR):
                return
            meeting_link = self.call_controller.resolve_meeting_link()
            self.hover_pill.apply_call_status(status, meeting_link=meeting_link)
            return
        self.hover_pill.apply_call_status(status)

    def _poll_call_lifecycle(self) -> None:
        """Poll PipeWire stream events and advance Call/Auto-Stop timers."""
        if self._shutdown_started:
            return
        if not self.middle_panel.is_recording:
            poll_devices = getattr(self.middle_panel, "poll_device_events", None)
            if poll_devices is not None:
                poll_devices()
        device_monitor = getattr(self.middle_panel, "device_monitor", None)
        status = self.call_controller.poll(device_monitor)
        self._sync_hover_pill_from_call_status(status)

    def _on_call_detected_changed(self, detected: bool) -> None:
        """Feed Call-detected state to NotificationWorker to suppress redundant toasts."""
        if self._notification_worker is not None:
            self._notification_worker.set_call_detected(detected)

    def _on_call_auto_stop(self) -> None:
        """Defer auto-stop so CallController is not mutated re-entrantly inside tick()."""
        QTimer.singleShot(0, self._execute_call_auto_stop)

    def _execute_call_auto_stop(self) -> None:
        """Auto-stop Recording when the 15s Auto-Stop Countdown elapses."""
        if self._shutdown_started or self._quitting:
            return
        if (
            self.call_controller.state is CallState.AUTO_STOP_COUNTDOWN
            and self.middle_panel.is_recording
        ):
            self.middle_panel.stop_recording()

    def _on_hover_pill_record_requested(self) -> None:
        """Start Recording immediately from the Hover Pill with zero-friction Meeting auto-link."""
        if self.middle_panel.is_recording:
            return
        meeting_link = self.call_controller.resolve_meeting_link()
        started = self.middle_panel.start_recording_quick(
            event_id=meeting_link.event_id,
            title=meeting_link.title,
        )
        if not started:
            error_msg = (
                getattr(self.middle_panel, "last_start_error", None) or "Failed to start recording"
            )
            self.hover_pill.show_error(error_msg)

    def _on_hover_pill_dismiss_requested(self) -> None:
        """Dismiss the Hover Pill prompt for the remainder of the current Call."""
        status = self.call_controller.dismiss_prompt()
        self._sync_hover_pill_from_call_status(status)

    def _on_hover_pill_ignore_app_requested(self, app_name: str) -> None:
        """Add the active Call's application to the Call Ignore List and hide the prompt."""
        status = self.call_controller.add_ignored_app(app_name)
        self._sync_hover_pill_from_call_status(status)

    def _on_hover_pill_stop_requested(self) -> None:
        """Stop Recording from the Hover Pill."""
        if self.middle_panel.is_recording:
            self.middle_panel.stop_recording()

    def _on_hover_pill_stop_now_requested(self) -> None:
        """Stop Recording immediately from the Auto-Stop Countdown."""
        if self.middle_panel.is_recording:
            self.middle_panel.stop_recording()

    def _on_hover_pill_keep_recording_requested(self) -> None:
        """Cancel the Auto-Stop Countdown and continue Recording."""
        status = self.call_controller.keep_recording()
        self._sync_hover_pill_from_call_status(status)

    def _on_hover_pill_notes_requested(self) -> None:
        """Bring up the main window and focus the notes editor."""
        self.show()
        self.raise_()
        self.activateWindow()
        self.middle_panel.focus_notes()

    def _on_hover_pill_open_requested(self) -> None:
        """Open the main window and navigate to the just-stopped Recording."""
        self.show()
        self.raise_()
        self.activateWindow()
        if self._last_stopped_rec_id:
            self.left_panel.select_meeting(self._last_stopped_rec_id)
            self.middle_panel.load_meeting(self._last_stopped_rec_id)

    def _on_track_warning_changed(self, warning: object) -> None:
        """Sync amber track-disconnected status to the Hover Pill."""
        self.hover_pill.update_recording(
            track_warning=warning if isinstance(warning, str) else None
        )

    def _on_recording_telemetry(
        self, elapsed_seconds: float, mic_level: float, system_level: float
    ) -> None:
        """Sync live elapsed timer and VU levels to the Hover Pill."""
        if self.hover_pill.state in (
            HoverPillState.RECORDING,
            HoverPillState.AUTO_STOP_COUNTDOWN,
        ):
            self.hover_pill.update_recording(
                elapsed_seconds=elapsed_seconds,
                mic_level=mic_level,
                system_level=system_level,
            )

    def _on_recording_state_changed(self, is_recording: bool):
        """Handle recording state changes."""
        self.tray_manager.set_recording_state(is_recording)
        status = self.call_controller.set_recording_active(is_recording)
        self._sync_hover_pill_from_call_status(status)

    def _on_recording_started(self, rec_id: str):
        """Handle recording started."""
        # Select the new recording in the left panel
        self.left_panel.refresh()
        self.left_panel.select_meeting(rec_id)

    def _on_recording_stopped(self, rec_id: str):
        """Handle recording stopped."""
        self._last_stopped_rec_id = rec_id
        self.left_panel.refresh()
        if not self._shutdown_started and not self._quitting:
            stop_error = getattr(self.middle_panel, "last_stop_error", None)
            if stop_error:
                self.hover_pill.show_error(f"Save failed: {stop_error}")
            else:
                will_transcribe = bool(
                    config.get("auto_transcribe", True) and config.get("api_key")
                )
                status_text = "Saved · Transcribing…" if will_transcribe else "Saved"
                self.hover_pill.show_post_stop(status_text=status_text)

    def _on_meeting_metadata_changed(self, rec_id: str):
        """Handle meeting metadata changes (title, speakers, notes)."""
        self._mark_sync_dirty(rec_id)

        # Update chat context if this is the meeting being viewed
        viewing_id = self.middle_panel._viewing_rec_id or self.middle_panel.current_rec_id
        if rec_id == viewing_id:
            self._update_chat_context_for_recording(rec_id)

    def _on_meeting_renamed(self, rec_id: str, new_title: str):
        """Handle meeting rename from any source (tree, list, header)."""
        # Non-viewed renames do not emit metadata_changed from the middle panel,
        # so persist the dirty sync state here as well.
        self._mark_sync_dirty(rec_id)

        # Update chat context if this is the meeting being viewed
        if rec_id == self.middle_panel._viewing_rec_id:
            self._update_chat_context_for_recording(rec_id)

    def _mark_sync_dirty(self, rec_id: str) -> None:
        """Persist a pending sync state and queue if the sync worker is available."""
        try:
            self.db.set_sync_status(rec_id, "pending")
        except Exception as e:
            logger.warning("Failed to mark sync pending for %s: %s", rec_id, e)

        if self._sync_worker:
            self._sync_worker.queue_for_sync(rec_id, delay_seconds=10)

    def _on_transcription_finished(self, rec_id: str, json_str: str):
        """Handle transcription completion."""
        # Wake up compression worker to process the newly transcribed recording
        if self._compression_worker:
            self._compression_worker.wake()

    def _queue_sync_after_transcription(self, rec_id: str, _json_str: str) -> None:
        """Persist a pending sync state and queue the recording for File Search.

        The pending state is written even when no SyncWorker exists (e.g. File
        Search initialization failed) so the next startup backfill will sync it.
        """
        if not config.get("file_search_enabled", False):
            return

        try:
            self.db.set_sync_status(rec_id, "pending")
        except Exception as e:
            logger.warning("Failed to mark sync pending for %s: %s", rec_id, e)

        if self._sync_worker:
            delay_seconds = FILE_SEARCH_DELAY_MS // 1000
            self._sync_worker.queue_for_sync(rec_id, delay_seconds)

    def _save_window_state(self):
        """Save window state (splitter sizes, collapsed states) to config."""
        # Save current splitter sizes (only if not collapsed)
        sizes = self.splitter.sizes()

        # If panels are collapsed, restore their saved sizes for persistence
        if self._left_collapsed:
            sizes[0] = self._left_size
        if self._right_collapsed:
            sizes[2] = self._right_size

        config.set("splitter_sizes", sizes)
        config.set("left_panel_collapsed", self._left_collapsed)
        config.set("right_panel_collapsed", self._right_collapsed)

    def closeEvent(self, a0):
        """Handle window close - minimize to tray or perform guarded shutdown."""
        if self._shutdown_started:
            a0.accept()
            return

        if self.tray_manager.is_visible() and not self._quitting:
            # Minimize to tray instead of closing
            self.hide()
            a0.ignore()
            self.tray_manager.show_message(
                "Quinoa",
                "Minimized to tray. Right-click icon to quit.",
            )
            return

        # Actual close: set quit intent, stop recording, and clean up workers.
        self._quitting = True
        self._cleanup_for_exit()
        a0.accept()

        app = QApplication.instance()
        if isinstance(app, QApplication) and not app.quitOnLastWindowClosed():
            app.quit()
