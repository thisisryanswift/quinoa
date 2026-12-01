---
id: qui-wge4
status: in_progress
deps: [qui-ye15]
links: []
created: 2026-12-01T17:39:16Z
type: bug
priority: 2
assignee: Ryan Swift
parent: qui-ju87
---
# Fix Wayland layer-shell activation, Hover Pill warning/failure states, Settings sync, and Plasma login tray race

Address Opus/Astra review findings in quinoa/ui/, main.py, autostart.py:
1. Fix LayerShellQtBackend (layer_shell.py): do not gate on global QT_WAYLAND_SHELL_INTEGRATION=layer-shell; probe/configure per-window layer-shell safely with ABI/symbol guards, wire SurfaceConfig.namespace (setScope), and test real backend selection logic.
2. Preserve current_track_warning and elapsed timer in HoverPill.show_recording() when returning from Auto-Stop Countdown.
3. Propagate stop_recording success/error to HoverPill so failed finalization (e.g. disk full) shows a clear failure state instead of 'Saved · Transcribing…'; also surface failed start_recording_quick errors.
4. Wire Settings Call Ignore List save to reconcile CallController immediately.
5. Fix --minimized Plasma login tray race in main.py/main_window.py: always disable quitOnLastWindowClosed under --minimized, keep window hidden, and retry tray availability.
6. Fix _check_bluetooth_a2dp_warning in middle_panel.py to check the explicitly selected manual device.
7. Defer on_auto_stop callback via QTimer.singleShot(0, ...) to avoid re-entrant CallController mutation.
8. Prefer stable launcher/binary over transient venv sys.executable in autostart.py.

