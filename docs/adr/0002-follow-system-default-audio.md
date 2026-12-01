---
status: accepted
---

# Follow System Default Audio Routing

Quinoa defaults to **Follow System Default**, tracking PipeWire's current default source (microphone) and default sink monitor (system audio) automatically, while keeping manual device selection as an override. Quinoa never forces Bluetooth card profile switches via `pactl`/WirePlumber and never blocks recording on Bluetooth A2DP warnings when a working default microphone is available.

## Considered Options

- **Pinned device IDs + A2DP warning gates (previous behavior):** Breaks when WirePlumber tears down and recreates nodes during Bluetooth A2DP↔HFP profile switches, and falsely warns when using Bluetooth headphones (A2DP) paired with a laptop or USB microphone.
- **Actively switching Bluetooth profiles from Quinoa:** Fights WirePlumber and degrades audio quality unexpectedly when the user intends to use a separate mic.
- **Follow System Default with silence-padded re-attach:** Lets PipeWire/WirePlumber own device policy; if either default source or default sink disappears mid-Recording, Quinoa pads silence during the gap and silently re-attaches as soon as a default returns.

## Consequences

- Active Recordings must never abort or corrupt WAV output during transient device dropouts or profile flips.
- The Hover Pill surfaces a subtle amber indicator while a track is temporarily disconnected so the user can see recovery state without losing their Recording.
