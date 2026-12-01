# Quinoa

A Linux meeting recording, transcription, and note-taking application centered on effortless daily-driver capture and structured meeting notes.

## Language

### Capture & Lifecycle

**Call**:
A live audio conversation detected when another application actively holds the microphone, whether or not it appears on a calendar.
_Avoid_: Active stream, mic session, audio call

**Meeting**:
A scheduled calendar event with a title, time window, and optional attendees or video link that a Recording can be linked to.
_Avoid_: Event, calendar item, appointment

**Recording**:
A captured dual-track audio session (local microphone and system audio) together with its notes, transcript, and metadata.
_Avoid_: Session, capture, audio file

**Hover Pill**:
The compact, non-focus-stealing floating overlay that surfaces Call prompts, active Recording status, and auto-stop countdowns without opening the main window.
_Avoid_: Floating bar, popup, toast, mini-window

**Follow System Default**:
The hands-off audio routing mode in which Quinoa automatically tracks the operating system's current default microphone and default output device across hot-plugs and Bluetooth profile switches.
_Avoid_: Auto device, default mic mode, dynamic routing

**Auto-Stop Countdown**:
The brief grace period shown on the Hover Pill after a Call ends, giving the user a chance to keep recording or letting the Recording continue uninterrupted if the Call reconnects.
_Avoid_: Silence timeout, stop timer, grace window

**Call Ignore List**:
The user-managed set of applications whose microphone usage is excluded from Call detection.
_Avoid_: Blocklist, app filter, mute list
