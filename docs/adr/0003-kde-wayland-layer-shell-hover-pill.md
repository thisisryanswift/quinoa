---
status: accepted
---

# KDE Plasma Wayland Layer-Shell for the Hover Pill

The **Hover Pill** targets KDE Plasma on Wayland using the Wayland layer-shell protocol (`zwlr_layer_shell_v1`) to render a compact, edge-pinned, always-on-top overlay that does not steal focus from active call windows, with a standard floating PyQt6 tool-window fallback on desktops without layer-shell support.

## Considered Options

- **Standard PyQt6 `WindowStaysOnTopHint` tool window only:** On Wayland, regular toplevel surfaces cannot position themselves at a screen edge without manual user placement or compositor-specific window rules.
- **D-Bus notifications only (`org.freedesktop.Notifications`):** Cannot display a live recording timer, mini VU meter, active 15-second Auto-Stop Countdown, or one-click "Notes" / "Keep Recording" controls reliably across notification center dismiss behavior.
- **Layer-shell overlay with tool-window fallback:** Delivers a true Granola-like pinned overlay on KDE Plasma Wayland while remaining functional on X11 and other compositors.

## Consequences

- The Hover Pill introduces a thin platform surface boundary for Wayland layer-shell integration, isolated from the pill's PyQt6 state machine so it remains testable headlessly in CI.
- Closing the main window minimizes Quinoa to the system tray (with an optional start-minimized autostart setting) so Call detection and the Hover Pill stay active throughout the workday.
