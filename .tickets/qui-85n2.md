---
id: qui-85n2
status: closed
deps: []
links: []
created: 2026-12-01T17:39:16Z
type: bug
priority: 2
assignee: Ryan Swift
parent: qui-ju87
---
# Fix Rust capture self-ID props, dropout silence ordering, loss accounting, and manual-mic policy

Address Opus/Astra review findings in quinoa_audio/src/capture/:
1. Set explicit PipeWire node.name (quinoa-mic/quinoa-sys), application.name (Quinoa), and application.process.id on capture streams (Critical #1).
2. Fix dropout silence padding ordering & backpressure: timestamp/serialize state transitions so silence never lands after resumed live audio, do not silently drop WriteSilence on try_send full-queue backpressure, and pad silence across PipeWire daemon reconnects.
3. Restore/pad dropped-buffer loss accounting (remove silent drift and dead-code record_switch_gap/has_loss warnings).
4. Add explicit WirePlumber no-fallback policy (node.dont-reconnect) for Manual mic override mode.
5. Revert follow_system_default flag in RecordingSession.switch_mic if MicSwitchFailed occurs.
6. Extract shared testable recovery/transition seam and add Rust + Python tests for callback ordering, short gaps, backpressure, and dual-track alignment.


## Notes

**2026-12-01T17:55:25Z**

Verified 27a3209: Standards & Spec pass. Shared recovery seam (recovery.rs), explicit PipeWire self-ID props + Manual node.dont-reconnect policy, silence_gate ordering & backpressure retention, daemon reconnect silence padding, dropped-buffer loss accounting, and switch_mic follow_system_default revert verified. ./scripts/check.sh --mock passed (226 pytest, 44 cargo mock tests, ruff/mypy clean; real-audio skipped on host without libpipewire-0.3-dev).
