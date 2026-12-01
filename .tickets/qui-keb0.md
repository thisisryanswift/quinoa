---
id: qui-keb0
status: closed
deps: [qui-f6ep]
links: []
created: 2026-12-01T16:00:39Z
type: task
priority: 2
assignee: Ryan Swift
parent: qui-hrk0
---
# Build Hover Pill widget and KDE Plasma Wayland layer-shell surface with tool-window fallback

Implement the compact, non-focus-stealing Hover Pill UI and its KDE Plasma Wayland layer-shell surface adapter (ADR 0003, GLOSSARY.md).

## Requirements
- Build a decoupled HoverPill PyQt6 widget supporting all four states:
  1. Call prompt: matched Meeting title (or 'Call detected'), [Record], [Dismiss], and quick [Ignore app] action.
  2. Active Recording: live elapsed timer, mini VU level indicator, subtle amber track-disconnected dot/tooltip, [Stop], and [Notes] button (opens/focuses main window on demand without opening it automatically on Record).
  3. Auto-Stop Countdown: 'Call ended — stopping in Ns' with [Keep Recording] and [Stop Now].
  4. Post-stop confirmation: 5-second 'Saved · Transcribing… [Open]' state before hiding.
- Isolate Wayland layer-shell (zwlr_layer_shell_v1) surface pinning (edge-pinned, always-on-top, non-focus-stealing on KDE Plasma Wayland) behind a thin platform adapter with an automatic fallback to a standard floating PyQt6 tool window on non-layer-shell desktops and headless CI.

## Acceptance Criteria
- Headless PyQt6 tests verify all Hover Pill state transitions, timer/countdown/amber-indicator rendering, button signals, and fallback surface behavior without requiring a live Wayland compositor.
- Ruff, Mypy, and pytest pass.


## Notes

**2026-12-01T17:05:39Z**

Verified e82ba8d: two-axis review passed (Standards + Spec); ./scripts/check.sh --mock green on main (ruff/mypy 72 files, maturin mock build, 201 pytest passed including 13 in test_hover_pill.py, cargo fmt/check/test 28 passed; real-audio PipeWire checks skipped on no-libpipewire host).
