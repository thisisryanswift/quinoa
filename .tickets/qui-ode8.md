---
id: qui-ode8
status: closed
deps: [qui-01tf, qui-keb0]
links: []
created: 2026-12-01T16:00:39Z
type: task
priority: 2
assignee: Ryan Swift
parent: qui-hrk0
---
# Wire Follow System Default, Hover Pill, and background tray/autostart lifecycle into MainWindow and Settings

Integrate Follow System Default audio, Call detection, Hover Pill, and always-ready background tray lifecycle into MainWindow and Settings (ADR 0001, ADR 0002, ADR 0003).

## Requirements
- Default audio routing to Follow System Default in config/UI while preserving manual device override; remove false Bluetooth A2DP start-blocking whenever a working default mic exists.
- Wire Call lifecycle controller, Hover Pill, and track-disconnected amber status into MainWindow and MiddlePanel so starting/stopping from the Hover Pill stays in sync with the main window and triggers auto-transcription cleanly.
- Change main-window close behavior to minimize to the system tray (keeping PipeWire Call detection alive), with explicit Quit still available via tray menu and Ctrl+Q.
- Add Settings UI controls for: 'Start minimized on login' (XDG autostart desktop entry management) and editing the Call Ignore List.

## Acceptance Criteria
- Regression tests cover tray minimize-on-close vs explicit quit, autostart entry enable/disable, Hover Pill <-> MainWindow recording sync, and Follow System Default without A2DP false blocking.
- Full verification suite passes (Ruff, Mypy, pytest, Rust checks/tests).


## Notes

**2026-12-01T17:19:27Z**

Verified e671066: two-axis review passed (Standards + Spec); ./scripts/check.sh --mock green on main (ruff/mypy 74 files, maturin mock build, 215 pytest passed including 14 in test_daily_driver_integration.py, cargo fmt/check/test 28 passed; real-audio PipeWire checks skipped on no-libpipewire host).
