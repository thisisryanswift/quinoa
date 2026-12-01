"""UI Stylesheets for Quinoa application.

This file contains only styles for custom widgets that need specific colors
for semantic meaning (e.g., record button = red, VU meters).

Standard widgets (lists, buttons, labels) inherit from the system theme
(Breeze on KDE) for a native look.
"""


def level_meter_style(chunk_color: str) -> str:
    """Generate a level meter stylesheet with the specified chunk color.

    These use semantic colors (green=mic, blue=system) that should
    remain consistent regardless of theme.
    """
    return f"""
        QProgressBar {{
            border: 1px solid palette(mid);
            border-radius: 3px;
            background-color: palette(base);
            height: 10px;
        }}
        QProgressBar::chunk {{
            background-color: {chunk_color};
        }}
    """


# Level meter styles - semantic colors for audio sources
LEVEL_METER_MIC = level_meter_style("#2ecc71")  # Green for microphone
LEVEL_METER_SYSTEM = level_meter_style("#3498db")  # Blue for system audio

# Recording button styles - semantic colors for recording state
BUTTON_RECORD = """
    QPushButton {
        background-color: #e74c3c;
        color: white;
        font-size: 16px;
        font-weight: bold;
        border-radius: 5px;
        padding: 8px 16px;
    }
    QPushButton:hover {
        background-color: #c0392b;
    }
    QPushButton:pressed {
        background-color: #a93226;
    }
"""

BUTTON_STOP = """
    QPushButton {
        background-color: #555;
        color: white;
        font-size: 16px;
        font-weight: bold;
        border-radius: 5px;
        padding: 8px 16px;
    }
    QPushButton:hover {
        background-color: #666;
    }
    QPushButton:pressed {
        background-color: #444;
    }
"""

BUTTON_PAUSE = """
    QPushButton {
        background-color: #f39c12;
        color: white;
        font-size: 16px;
        font-weight: bold;
        border-radius: 5px;
        padding: 8px 16px;
    }
    QPushButton:hover {
        background-color: #e67e22;
    }
    QPushButton:pressed {
        background-color: #d35400;
    }
    QPushButton:disabled {
        background-color: palette(mid);
        color: palette(disabled-text);
    }
"""

# Status label - just for the paused state color
STATUS_LABEL_PAUSED = "color: #f39c12;"  # Orange to match pause button

# Toggle tab buttons (Today/History in left panel)
TOGGLE_TAB = """
    QPushButton {
        background-color: transparent;
        border: none;
        border-bottom: 2px solid transparent;
        color: #888;
        font-size: 13px;
        font-weight: bold;
        padding: 6px 12px;
    }
    QPushButton:hover {
        color: #bbb;
    }
    QPushButton:checked {
        color: white;
        border-bottom: 2px solid #4a9eff;
    }
"""

# Speaker colors for transcript bubbles - keep these consistent
# First color is always for "Me" (the user)
SPEAKER_COLORS = [
    "#3498db",  # Blue (Me)
    "#9b59b6",  # Purple
    "#e67e22",  # Orange
    "#1abc9c",  # Teal
    "#e74c3c",  # Red
    "#2ecc71",  # Green
    "#f39c12",  # Yellow
    "#34495e",  # Dark gray
]

# Chat bubbles and citations
CHAT_BUBBLE_USER = """
    ChatMessageWidget {
        background-color: #3498db;
        border-radius: 10px;
        margin-left: 40px;
        margin-right: 5px;
    }
    QLabel {
        color: white;
    }
"""

CHAT_BUBBLE_ASSISTANT = """
    ChatMessageWidget {
        background-color: #404040;
        border-radius: 10px;
        margin-left: 5px;
        margin-right: 40px;
    }
    QLabel {
        color: #eee;
    }
"""

CITATION_BUTTON = """
    QPushButton {
        background-color: #555;
        color: #ddd;
        border: none;
        border-radius: 4px;
        padding: 2px 6px;
        font-size: 10px;
    }
    QPushButton:hover {
        background-color: #666;
        color: #fff;
    }
"""

# Hover Pill compact floating overlay styles
HOVER_PILL_CONTAINER = """
    QFrame#hoverPillContainer {
        background-color: rgba(30, 32, 36, 238);
        border: 1px solid rgba(255, 255, 255, 36);
        border-radius: 18px;
    }
    QFrame#hoverPillContainer QLabel {
        color: #f4f6f8;
        font-size: 12px;
    }
"""

HOVER_PILL_PRIMARY_BUTTON = """
    QPushButton {
        background-color: #e74c3c;
        color: white;
        border: none;
        border-radius: 10px;
        padding: 4px 10px;
        font-size: 12px;
        font-weight: bold;
    }
    QPushButton:hover {
        background-color: #c0392b;
    }
    QPushButton:pressed {
        background-color: #a93226;
    }
"""

HOVER_PILL_ACCENT_BUTTON = """
    QPushButton {
        background-color: #3498db;
        color: white;
        border: none;
        border-radius: 10px;
        padding: 4px 10px;
        font-size: 12px;
        font-weight: bold;
    }
    QPushButton:hover {
        background-color: #2980b9;
    }
"""

HOVER_PILL_SECONDARY_BUTTON = """
    QPushButton {
        background-color: rgba(255, 255, 255, 24);
        color: #e6e9ed;
        border: 1px solid rgba(255, 255, 255, 28);
        border-radius: 10px;
        padding: 4px 9px;
        font-size: 12px;
    }
    QPushButton:hover {
        background-color: rgba(255, 255, 255, 42);
    }
    QPushButton:disabled {
        color: rgba(230, 233, 237, 100);
        border-color: rgba(255, 255, 255, 14);
    }
"""

HOVER_PILL_AMBER_DOT = """
    QLabel {
        background-color: #f39c12;
        border: 1px solid #d68910;
        border-radius: 5px;
        min-width: 10px;
        max-width: 10px;
        min-height: 10px;
        max-height: 10px;
    }
"""

HOVER_PILL_RECORDING_DOT = """
    QLabel {
        background-color: #e74c3c;
        border-radius: 4px;
        min-width: 8px;
        max-width: 8px;
        min-height: 8px;
        max-height: 8px;
    }
"""
