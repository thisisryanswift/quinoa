---
id: qui-cwjt
status: closed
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


## Notes

**2026-12-01T22:23:04Z**

Verified live on marlin (Fedora 44 KDE Plasma, pipewire-devel-1.6.11): full ./scripts/check.sh passed (240 pytest, 44 mock + 42 real-audio cargo tests, ruff/mypy/cargo fmt clean), bundled --release via ./scripts/bundle.sh (with uv run --no-sync fix), and verified live Google Meet Call detection, non-focus-stealing compact draggable Hover Pill, one-click Record, PipeWire self-exclusion + 15s Auto-Stop Countdown, and mid-Recording Bluetooth Home XM5 off/on recovery (rec_20261201_171337: 45.07s mic / 45.14s sys aligned across 3 disconnects).
