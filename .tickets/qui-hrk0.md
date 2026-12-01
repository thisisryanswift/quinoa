---
id: qui-hrk0
status: closed
deps: []
links: []
created: 2026-12-01T16:00:15Z
type: epic
priority: 2
assignee: Ryan Swift
tags: [spec]
---
# Spec: Daily-Driver Capture, Call Detection, and Hover Pill

Make Quinoa a consistent, Granola-like Linux daily driver by solving Bluetooth/PipeWire audio finickiness and start/stop friction in the existing PyQt6 + Rust (quinoa_audio) repo.

## Problem
Quinoa currently requires manual device babysitting (breaking across Bluetooth A2DP<->HFP switches and warning unnecessarily on split BT-output/USB-mic setups) and relies solely on calendar-timer D-Bus toasts, forcing the user to remember to start and stop recordings.

## Solution
1. **Follow System Default audio routing (ADR 0002):** Track PipeWire default source and default sink monitor automatically with silence-padded re-attach on dropouts/profile flips, keeping manual device selection as an override.
2. **PipeWire Call detection (ADR 0001):** Monitor PipeWire Stream/Input/Audio nodes (excluding Quinoa and the Call Ignore List) with a 3s debounce to detect real Calls (scheduled or impromptu) and their end.
3. **Hover Pill on KDE Plasma Wayland (ADR 0003):** Edge-pinned, non-focus-stealing overlay (Wayland layer-shell with floating tool-window fallback) for one-click Record (zero-friction Meeting auto-linking, no modal dialog), live timer/VU/amber-dropout indicator, 15s Auto-Stop Countdown (cancelled if mic re-opens), and 5s post-stop confirmation.
4. **Always-ready background lifecycle:** Closing the main window minimizes to tray so Call detection stays alive, plus an optional 'Start minimized on login' autostart toggle in Settings.

## Authoritative Docs
- Glossary: GLOSSARY.md
- ADRs: docs/adr/0001-pipewire-call-detection.md, docs/adr/0002-follow-system-default-audio.md, docs/adr/0003-kde-wayland-layer-shell-hover-pill.md

## Acceptance Criteria
- Joining a scheduled or impromptu call surfaces the Hover Pill within ~3s without stealing focus and without double-prompting alongside calendar D-Bus toasts.
- Clicking Record on the Hover Pill starts recording immediately (no modal dialog), auto-linking to an active/imminent Meeting when present.
- Switching audio devices or Bluetooth A2DP<->HFP mid-recording never aborts or corrupts the Recording; dropouts pad silence and recover automatically.
- Leaving a call triggers a 15s Auto-Stop Countdown on the Hover Pill, cancelling automatically if the mic re-opens, and shows a 5s saved/transcribing confirmation on stop.
- Closing the main window minimizes to tray with Call detection active.
- Canonical verifier (./scripts/check.sh, or mock/Python + Rust mock checks when pipewire-devel is absent) passes with full unit/regression coverage for new state machines and mock audio flows.

## Out of Scope
- Local transcription (Whisper/Parakeet) — deferred to a follow-up pass.
- Markdown/MCP export — deferred to a follow-up pass.
- Removing existing working features (folders, trim view, waveform, File Search chat).


## Notes

**2026-12-01T17:20:57Z**

Whole-spec verification passed on main (1a3eab0): all 5 child slices merged and closed (qui-ak04, qui-01tf, qui-f6ep, qui-keb0, qui-ode8). ./scripts/check.sh --mock green: ruff format/check (74 files), mypy (74 files), pytest (215 passed), cargo fmt/check/test mock (28 passed), bash -n, desktop-file-validate. Note: real-audio PipeWire Cargo checks skipped on this host (libpipewire-0.3-dev not installed); run ./scripts/check.sh on a PipeWire-dev host for final real-audio compile/runtime check.
