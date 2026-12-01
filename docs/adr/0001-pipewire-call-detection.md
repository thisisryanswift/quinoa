---
status: accepted
---

# PipeWire Active-Mic Detection for Call Lifecycle

Quinoa detects when a Call starts and ends by monitoring PipeWire `Stream/Input/Audio` nodes in `quinoa_audio` (excluding Quinoa's own stream and apps on the Call Ignore List), rather than relying solely on Google Calendar timers or window-title heuristics. A Call starts after an external app holds the microphone for at least 3 seconds and ends when all non-ignored external input streams close.

## Considered Options

- **Calendar-only polling:** Misses impromptu calls (Slack huddles, ad-hoc Meet links) and cannot know when a meeting actually ends or runs over.
- **Process / window-title heuristics:** Brittle across browsers, PWAs, Electron apps, and Wayland security boundaries.
- **PipeWire `Stream/Input/Audio` monitoring:** Works uniformly across browsers and native apps on Linux, provides exact start/end signals, and reuses the existing PipeWire registry connection in `quinoa_audio`.

## Consequences

- `quinoa_audio` must expose Call lifecycle events (with application identity) alongside device events, including deterministic mock support for automated tests.
- Non-call microphone consumers (e.g. OBS, dictation tools) are handled via a 3-second debounce and a user-editable Call Ignore List.
