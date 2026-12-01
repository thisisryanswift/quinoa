---
id: qui-f6ep
status: closed
deps: [qui-ak04]
links: []
created: 2026-12-01T16:00:39Z
type: task
priority: 2
assignee: Ryan Swift
parent: qui-hrk0
---
# Add Call lifecycle controller, Call Ignore List, and zero-friction Meeting auto-linking

Build the Python Call lifecycle state machine on top of quinoa_audio's stream events (ADR 0001, GLOSSARY.md).

## Requirements
- Debounce external Stream/Input/Audio activity by 3 seconds before declaring a Call active; filter out apps in the persisted Call Ignore List (configurable defaults e.g. OBS/dictation + user additions).
- Support dismissing a prompt for the remainder of the current Call (resetting only when the Call ends and a new Call begins).
- Provide zero-friction Meeting auto-linking: match an active or imminent calendar Meeting (e.g. within +-10 min or in progress) without ever opening MeetingSelectionDialog; fall back to an impromptu Recording when no Meeting matches.
- Implement the 15-second Auto-Stop Countdown when all non-ignored external mic streams close; cancel auto-stop automatically if a non-ignored mic stream re-opens during the countdown, or on explicit 'Keep Recording'.
- Coordinate with NotificationWorker: keep the 5-minute pre-meeting toast, and suppress the redundant 'Meeting started — Start Recording' D-Bus toast whenever a Call is already detected.

## Acceptance Criteria
- Unit tests cover 3s debounce, Call Ignore List filtering, dismiss-for-this-Call, Meeting auto-linking vs impromptu fallback, 15s Auto-Stop Countdown + reconnect cancellation, and D-Bus notification deduplication.
- Ruff, Mypy, and pytest pass.


## Notes

**2026-12-01T16:53:34Z**

Verified d4a411e: two-axis review passed (Standards + Spec); ./scripts/check.sh --mock green on main (ruff/mypy 69 files, maturin mock build, 188 pytest passed including 15 in test_call_controller.py, cargo fmt/check/test 28 passed; real-audio PipeWire checks skipped on no-libpipewire host).
