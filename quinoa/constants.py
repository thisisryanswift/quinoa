"""Constants for Quinoa application."""

import os
from datetime import datetime
from enum import IntEnum

# Gemini Models
GEMINI_MODEL_TRANSCRIPTION = "gemini-2.5-flash"  # 65K output tokens (2.0-flash only has 8K)
GEMINI_MODEL_SEARCH = "gemini-2.5-flash"
GEMINI_AVAILABLE_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-2.0-flash",
]

# Window dimensions
WINDOW_MIN_WIDTH = 1000
WINDOW_MIN_HEIGHT = 600

# Panel dimensions (3-column layout)
LEFT_PANEL_WIDTH = 260
LEFT_PANEL_MIN_WIDTH = 200
RIGHT_PANEL_WIDTH = 300
SPLITTER_DEFAULT_SIZES = [LEFT_PANEL_WIDTH, 440, RIGHT_PANEL_WIDTH]

# Layout
LAYOUT_SPACING = 15
LAYOUT_MARGIN = 20
LAYOUT_MARGIN_SMALL = 10

# Audio
DEFAULT_SAMPLE_RATE = 48000
TIMER_INTERVAL_MS = 100
SILENCE_THRESHOLD = 0.01  # VU level below which audio is considered silent
SILENCE_NOTIFICATION_SECONDS = 90  # Notify after this many seconds of silence

# Call Detection & Lifecycle
CALL_POLL_INTERVAL_MS = 250  # Poll PipeWire stream events and Call timers
CALL_DEBOUNCE_SECONDS = 3.0  # Hold mic for 3s before declaring a Call active
AUTO_STOP_COUNTDOWN_SECONDS = 15.0  # Auto-Stop Countdown grace period after Call ends
MEETING_AUTOLINK_WINDOW_MINUTES = 10  # Match active or imminent Meetings within ±10 min
HOVER_PILL_POST_STOP_MS = 5000  # Post-stop confirmation display duration before hiding
HOVER_PILL_MARGIN = 16  # Screen-edge margin (px) for the Hover Pill overlay
DEFAULT_CALL_IGNORE_LIST: tuple[str, ...] = (
    "obs",
    "obs-studio",
    "obs studio",
    "whisper",
    "nerd-dictation",
    "voxtype",
    "speech-dispatcher",
    "plasma-pa",
    "pavucontrol",
    "pavucontrol-qt",
    "pulseaudio volume control",
    "peak detect",
    "peak-detect",
)

# Storage
MIN_DISK_SPACE_BYTES = 500 * 1024 * 1024  # 500 MB

# Notes
NOTES_AUTO_SAVE_INTERVAL_MS = 30000  # 30 seconds

# File Search
FILE_SEARCH_DELAY_MS = 60 * 1000  # 1 minute before sync
FILE_SEARCH_POLL_INTERVAL_MS = 60 * 1000  # Check every minute
MIN_SYNC_DURATION_SECONDS = 30  # Skip recordings shorter than 30s
CHAT_MAX_HISTORY = 50  # Max messages to retrieve

# Gemini network timeouts (ms) to bound SDK calls and keep shutdown finite
GEMINI_UPLOAD_TIMEOUT_MS = 300000  # 5 minutes for file uploads
GEMINI_GENERATION_TIMEOUT_MS = 600000  # 10 minutes for generation/transcription
GEMINI_STORE_TIMEOUT_MS = 120000  # 2 minutes for File Search store ops

# Application Icon
APP_ICON_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "quinoa_icon.png")


class PanelMode(IntEnum):
    """Mode for the middle panel."""

    IDLE = 0
    RECORDING = 1
    VIEWING = 2


class ViewType(IntEnum):
    """View type when in viewing mode."""

    NOTES = 0
    TRANSCRIPT = 1
    ENHANCED = 2
    TRIM = 3


# Unicode icons for UI
ICON_CHECKMARK = "\u2713"  # ✓
ICON_PLAY = "\u25b6"  # ▶
ICON_CIRCLE_EMPTY = "\u25cb"  # ○
ICON_BULLET = "\u2022"  # •
ICON_CALENDAR = "\U0001f4c5"  # 📅
ICON_STOPWATCH = "\u23f1"  # ⏱


def get_now() -> datetime:
    """Return the current datetime, or a spoofed date if QUINOA_DATE_OVERRIDE is set.

    Set QUINOA_DATE_OVERRIDE to an ISO date (e.g. '2026-03-02') to test the UI
    as if it were a different day. Time-of-day is preserved from the real clock.
    """
    override = os.environ.get("QUINOA_DATE_OVERRIDE")
    if override:
        try:
            fake_date = datetime.fromisoformat(override).date()
            real_now = datetime.now()
            return real_now.replace(year=fake_date.year, month=fake_date.month, day=fake_date.day)
        except ValueError:
            pass
    return datetime.now()
