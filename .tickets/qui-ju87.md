---
id: qui-ju87
status: in_progress
deps: []
links: []
created: 2026-12-01T17:39:16Z
type: epic
priority: 2
assignee: Ryan Swift
tags: [spec]
---
# Spec: Harden qui-hrk0 daily-driver capture, Call detection, and Hover Pill

Follow-up hardening epic addressing Critical and Important findings from Opus and Astra reviews of qui-hrk0 (88fbf63..36245b1). Includes Rust self-exclusion, dropout silence ordering/backpressure, WirePlumber manual-mic no-fallback, PipeWire monitor reconnect, CallController ignore-list reconciliation & auto-stop/auto-link fixes, Wayland layer-shell activation, Hover Pill warning preservation & error reporting, and Plasma login tray-race fix.


## Notes

**2026-12-01T18:08:08Z**

All 4 automated hardening slices landed and closed on main (3cc8631): qui-p5ae, qui-ye15, qui-85n2, qui-wge4. ./scripts/check.sh --mock green on main (ruff/mypy 74 files, 238 pytest passed, 44 cargo mock tests passed). Keeping qui-ju87 open pending human/real-host verification ticket qui-cwjt (libpipewire-0.3-dev + live KDE Plasma Wayland + BT A2DP<->HFP).
