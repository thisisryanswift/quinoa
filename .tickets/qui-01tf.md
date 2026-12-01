---
id: qui-01tf
status: closed
deps: []
links: []
created: 2026-12-01T16:00:39Z
type: task
priority: 2
assignee: Ryan Swift
parent: qui-hrk0
---
# Implement Follow System Default audio routing and silence-padded dropout recovery in quinoa_audio

Make quinoa_audio support hands-off Follow System Default routing with seamless recovery across hot-plugs and Bluetooth A2DP<->HFP profile flips (ADR 0002).

## Requirements
- Support default-tracking mode (mic_device_id=None / Follow System Default) that tracks PipeWire's current default source AND current default sink monitor dynamically, while preserving explicit manual device override.
- When the active source or sink monitor disappears mid-Recording (e.g. Bluetooth disconnect or A2DP<->HFP node teardown), never abort or corrupt the WAV writer: write silence frames during the gap and automatically re-attach once a default source/sink is available.
- Emit track connection health events (connected / disconnected) over AudioEvent so the UI can show a subtle amber indicator on the Hover Pill.

## Acceptance Criteria
- Recording survives simulated mid-session source/sink dropout and re-attach without corrupting WAV headers/duration.
- Both Follow System Default and explicit manual device override work under mock and real-audio builds.
- Rust and Python tests cover dropout silence padding, re-attach, and health events.


## Notes

**2026-12-01T16:41:59Z**

Verified 642e324: two-axis review passed (Standards + Spec); ./scripts/check.sh --mock green on main (ruff/mypy/maturin mock build, 173 pytest passed including 5 in test_follow_default_audio.py, cargo fmt/check/test 28 passed; real-audio PipeWire checks skipped on no-libpipewire host).
