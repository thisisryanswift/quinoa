---
id: qui-p5ae
status: closed
deps: []
links: []
created: 2026-12-01T17:39:16Z
type: bug
priority: 2
assignee: Ryan Swift
parent: qui-ju87
---
# Fix PipeWire monitor self-exclusion (media.name) and daemon reconnect loop

Address Opus/Astra review findings in quinoa_audio/src/device/ and lib.rs:
1. Update RegistryTracker::is_self_stream to also check media.name (quinoa-mic, quinoa-sys, quinoa*) in addition to node.name, application.name, and PID (Critical #1). Add realistic tests where node_name is python3.12 and media_name is quinoa-mic.
2. Add PipeWire reconnect loop with backoff to run_monitor_thread so Call detection recovers if PipeWire is not ready at login or restarts mid-day (no eprintln + permanent exit).
3. Filter out PipeWire stream.monitor=true peak-monitor nodes if present in registry properties.


## Notes

**2026-12-01T17:50:24Z**

Verified 95b6f79: Standards & Spec pass. media.name self-exclusion, stream.monitor peak-meter filtering, and PipeWire reconnect loop with capped backoff + clear_stale verified. ./scripts/check.sh --mock passed (217 pytest, 33 cargo mock tests, ruff/mypy clean; real-audio skipped on host without libpipewire-0.3-dev).
