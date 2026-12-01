---
id: qui-ak04
status: closed
deps: []
links: []
created: 2026-12-01T16:00:39Z
type: task
priority: 2
assignee: Ryan Swift
parent: qui-hrk0
---
# Add PipeWire Stream/Input/Audio Call detection and fix registry ID tracking in quinoa_audio

Extend quinoa_audio's PipeWire device monitor to reliably detect external apps opening/closing microphone input streams (ADR 0001) and fix existing registry add/remove ID mismatch.

## Requirements
- Fix quinoa_audio/src/device/monitor.rs so global_remove resolves the tracked node name/ID consistently with global add events.
- Watch PipeWire Stream/Input/Audio nodes (excluding Quinoa's own capture stream) and emit structured stream-started / stream-ended events including stream ID and application identity (application.name / node.name / media.name).
- Expose the Call/stream events through PyO3 in quinoa_audio/src/lib.rs with deterministic mock injection helpers under the mock feature so Python tests can simulate Calls without PipeWire.

## Acceptance Criteria
- Rust unit tests (mock + real-audio compile) verify add/remove ID consistency and Stream/Input/Audio filtering (including self-exclusion).
- Python tests against the mock build can simulate external mic stream start/stop events.
- cargo fmt, cargo check (mock + real-audio when available), and cargo test pass.


## Notes

**2026-12-01T16:38:39Z**

Verified fa800b3: two-axis review passed (Standards + Spec); ./scripts/check.sh --mock green on main (ruff/mypy/maturin mock build, 168 pytest passed including 5 in test_call_detection_monitor.py, cargo fmt/check/test 17 passed including 5 monitor tests; real-audio PipeWire checks skipped on no-libpipewire host).
