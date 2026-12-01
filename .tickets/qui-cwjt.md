---
id: qui-cwjt
status: open
deps: [qui-85n2, qui-p5ae, qui-wge4]
links: []
created: 2026-12-01T17:39:16Z
type: task
priority: 2
assignee: Ryan Swift
parent: qui-ju87
tags: [ready-for-human]
---
# Verify real-audio PipeWire build and live KDE Plasma Wayland + Bluetooth A2DP/HFP behavior

Run ./scripts/check.sh (full real-audio Cargo check/test) on a host with libpipewire-0.3-dev, and manually verify: (1) pw-dump confirms Quinoa capture streams are self-excluded, (2) Hover Pill pins non-focus-stealing on KDE Plasma Wayland, (3) mid-Recording Bluetooth A2DP<->HFP switch pads silence without drift/corruption, (4) Call start/end Auto-Stop Countdown.

