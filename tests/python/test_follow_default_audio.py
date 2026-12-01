"""Tests for Follow System Default audio routing and silence-padded dropout recovery."""

from __future__ import annotations

import struct
import time
import wave
from pathlib import Path
from typing import Any

import pytest

import quinoa_audio


def _read_wav_pcm16(path: Path) -> tuple[int, int, int, tuple[int, ...]]:
    """Return (sample_rate, channels, n_frames, samples) for a 16-bit PCM WAV file."""
    with wave.open(str(path), "rb") as wav:
        sample_rate = wav.getframerate()
        channels = wav.getnchannels()
        sampwidth = wav.getsampwidth()
        assert sampwidth == 2, f"Expected 16-bit PCM WAV, got {sampwidth * 8}-bit"
        n_frames = wav.getnframes()
        raw = wav.readframes(n_frames)
    sample_count = n_frames * channels
    samples = struct.unpack(f"<{sample_count}h", raw)
    return sample_rate, channels, n_frames, samples


def _collect_events_until(
    session: Any,
    predicate: Any,
    timeout: float = 2.0,
) -> list[Any]:
    """Poll AudioEvents from session until predicate(events) is True or timeout expires."""
    collected: list[Any] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        collected.extend(session.poll_events())
        if predicate(collected):
            return collected
        time.sleep(0.02)
    collected.extend(session.poll_events())
    return collected


def test_follow_system_default_tracks_default_source_and_sink(tmp_path: Path) -> None:
    """Follow System Default (mic_device_id=None) dynamically tracks both default source and sink."""
    config = quinoa_audio.RecordingConfig(
        output_dir=str(tmp_path),
        mic_device_id=None,
        system_audio=True,
        sample_rate=48000,
    )
    session = quinoa_audio.start_recording(config)
    assert session.is_follow_system_default() is True

    events = _collect_events_until(
        session,
        lambda evs: any(e.type_ == "started" for e in evs)
        and any(e.type_ == "track_connected" and e.track == "mic" for e in evs)
        and any(e.type_ == "track_connected" and e.track == "system" for e in evs),
    )
    assert any(e.type_ == "started" for e in events)

    session.simulate_default_device_change("mic", "bt_headset_hfp")
    session.simulate_default_device_change("system", "bt_headset_a2dp.monitor")

    events.extend(
        _collect_events_until(
            session,
            lambda evs: any(
                e.type_ == "track_connected"
                and e.track == "mic"
                and e.connected is True
                and e.device_id == "bt_headset_hfp"
                for e in evs
            )
            and any(
                e.type_ == "track_connected"
                and e.track == "system"
                and e.connected is True
                and e.device_id == "bt_headset_a2dp.monitor"
                for e in evs
            ),
        )
    )

    session.stop()
    events.extend(session.poll_events())

    assert any(
        e.type_ == "track_connected"
        and e.track == "mic"
        and e.connected is True
        and e.device_id == "bt_headset_hfp"
        for e in events
    )
    assert any(
        e.type_ == "track_connected"
        and e.track == "system"
        and e.connected is True
        and e.device_id == "bt_headset_a2dp.monitor"
        for e in events
    )
    assert any(e.type_ == "stopped" for e in events)


def test_manual_mic_override_preserves_pinned_device_and_allows_returning_to_default(
    tmp_path: Path,
) -> None:
    """Explicit manual mic_device_id ignores default mic changes until switched back to None."""
    config = quinoa_audio.RecordingConfig(
        output_dir=str(tmp_path),
        mic_device_id="usb_desk_mic",
        system_audio=True,
        sample_rate=48000,
    )
    session = quinoa_audio.start_recording(config)
    assert session.is_follow_system_default() is False

    _collect_events_until(session, lambda evs: any(e.type_ == "started" for e in evs))

    # Default mic changes should be ignored while manual override is active.
    session.simulate_default_device_change("mic", "laptop_internal_mic")
    session.simulate_default_device_change("system", "usb_dac.monitor")

    events = _collect_events_until(
        session,
        lambda evs: any(
            e.type_ == "track_connected"
            and e.track == "system"
            and e.device_id == "usb_dac.monitor"
            for e in evs
        ),
    )
    assert not any(
        e.type_ == "track_connected" and e.track == "mic" and e.device_id == "laptop_internal_mic"
        for e in events
    )

    # Switching mic to None returns to Follow System Default mode.
    session.switch_mic(None)
    assert session.is_follow_system_default() is True

    session.simulate_default_device_change("mic", "laptop_internal_mic")
    events.extend(
        _collect_events_until(
            session,
            lambda evs: any(
                e.type_ == "track_connected"
                and e.track == "mic"
                and e.device_id == "laptop_internal_mic"
                for e in evs
            ),
        )
    )

    session.stop()
    events.extend(session.poll_events())

    assert any(e.type_ == "mic_switched" and e.device_id is None for e in events)
    assert any(
        e.type_ == "track_connected" and e.track == "mic" and e.device_id == "laptop_internal_mic"
        for e in events
    )


def test_mic_dropout_pads_silence_and_reattaches_without_corrupting_wav(tmp_path: Path) -> None:
    """Mid-Recording mic dropout emits health events, pads silence, and preserves valid WAV."""
    config = quinoa_audio.RecordingConfig(
        output_dir=str(tmp_path),
        mic_device_id=None,
        system_audio=True,
        sample_rate=48000,
    )
    session = quinoa_audio.start_recording(config)
    events = _collect_events_until(session, lambda evs: any(e.type_ == "started" for e in evs))

    # Record connected audio before dropout.
    time.sleep(0.12)

    # Simulate Bluetooth A2DP<->HFP teardown.
    session.simulate_track_dropout("mic", "Bluetooth A2DP to HFP profile switch")
    events.extend(
        _collect_events_until(
            session,
            lambda evs: any(
                e.type_ == "track_disconnected" and e.track == "mic" and e.connected is False
                for e in evs
            ),
        )
    )

    # Stay disconnected long enough to pad silence frames and observe zero mic level.
    time.sleep(0.16)
    dropout_events = session.poll_events()
    events.extend(dropout_events)
    assert any(e.type_ == "levels" and e.mic_level == 0.0 for e in dropout_events)

    # Re-attach microphone track.
    session.simulate_track_reattach("mic", "bt_headset_hfp")
    events.extend(
        _collect_events_until(
            session,
            lambda evs: any(
                e.type_ == "track_connected"
                and e.track == "mic"
                and e.connected is True
                and e.device_id == "bt_headset_hfp"
                for e in evs
            ),
        )
    )

    # Record connected audio after re-attach.
    time.sleep(0.12)
    session.stop()
    events.extend(session.poll_events())

    # Verify health events.
    disc = [e for e in events if e.type_ == "track_disconnected" and e.track == "mic"]
    assert len(disc) == 1
    assert disc[0].connected is False
    assert disc[0].message == "Bluetooth A2DP to HFP profile switch"

    reconn = [
        e
        for e in events
        if e.type_ == "track_connected" and e.track == "mic" and e.device_id == "bt_headset_hfp"
    ]
    assert len(reconn) == 1
    assert reconn[0].connected is True

    # Verify microphone.wav header, duration, non-zero audio before/after, and silence gap.
    mic_wav = tmp_path / "microphone.wav"
    assert mic_wav.exists()
    rate, channels, n_frames, samples = _read_wav_pcm16(mic_wav)
    assert rate == 48000
    assert channels == 1
    assert n_frames > 4800  # >100ms total

    first_zero = samples.index(0)
    last_zero = len(samples) - 1 - samples[::-1].index(0)
    assert first_zero > 0, "Expected non-zero audio before dropout"
    assert last_zero < len(samples) - 1, "Expected non-zero audio after re-attach"
    assert all(s == 0 for s in samples[first_zero : last_zero + 1]), "Expected contiguous silence"
    silence_frames = last_zero - first_zero + 1
    assert silence_frames >= 3840, (
        f"Expected >=80ms of silence padding, got {silence_frames} frames"
    )

    # Verify system.wav remained intact.
    sys_wav = tmp_path / "system.wav"
    assert sys_wav.exists()
    sys_rate, sys_channels, sys_frames, _ = _read_wav_pcm16(sys_wav)
    assert sys_rate == 48000
    assert sys_channels == 2
    assert sys_frames > 4800


def test_system_audio_dropout_pads_stereo_silence_and_reattaches(tmp_path: Path) -> None:
    """Mid-Recording system sink monitor dropout pads stereo silence and emits health events."""
    config = quinoa_audio.RecordingConfig(
        output_dir=str(tmp_path),
        mic_device_id=None,
        system_audio=True,
        sample_rate=48000,
    )
    session = quinoa_audio.start_recording(config)
    events = _collect_events_until(session, lambda evs: any(e.type_ == "started" for e in evs))

    time.sleep(0.12)
    session.simulate_track_dropout("system", "Bluetooth headphones disconnected")
    events.extend(
        _collect_events_until(
            session,
            lambda evs: any(
                e.type_ == "track_disconnected" and e.track == "system" and e.connected is False
                for e in evs
            ),
        )
    )

    time.sleep(0.16)
    session.simulate_track_reattach("system", "laptop_speakers.monitor")
    events.extend(
        _collect_events_until(
            session,
            lambda evs: any(
                e.type_ == "track_connected"
                and e.track == "system"
                and e.connected is True
                and e.device_id == "laptop_speakers.monitor"
                for e in evs
            ),
        )
    )

    time.sleep(0.12)
    session.stop()
    events.extend(session.poll_events())

    assert any(
        e.type_ == "track_disconnected"
        and e.track == "system"
        and e.connected is False
        and e.message == "Bluetooth headphones disconnected"
        for e in events
    )
    assert any(
        e.type_ == "track_connected"
        and e.track == "system"
        and e.connected is True
        and e.device_id == "laptop_speakers.monitor"
        for e in events
    )

    sys_rate, sys_channels, sys_frames, samples = _read_wav_pcm16(tmp_path / "system.wav")
    assert sys_rate == 48000
    assert sys_channels == 2
    assert sys_frames > 4800

    first_zero = samples.index(0)
    last_zero = len(samples) - 1 - samples[::-1].index(0)
    assert first_zero > 0
    assert last_zero < len(samples) - 1
    assert all(s == 0 for s in samples[first_zero : last_zero + 1])
    # Stereo: 2 samples per frame, expect >=80ms (3840 frames = 7680 samples).
    assert (last_zero - first_zero + 1) >= 7680


def test_simulate_track_helpers_reject_invalid_track_name(tmp_path: Path) -> None:
    """Invalid track names raise ValueError."""
    config = quinoa_audio.RecordingConfig(
        output_dir=str(tmp_path),
        mic_device_id=None,
        system_audio=False,
        sample_rate=48000,
    )
    session = quinoa_audio.start_recording(config)
    try:
        with pytest.raises(ValueError, match="Invalid track"):
            session.simulate_track_dropout("bluetooth")
        with pytest.raises(ValueError, match="Invalid track"):
            session.simulate_track_reattach("bluetooth")
        with pytest.raises(ValueError, match="Invalid track"):
            session.simulate_default_device_change("bluetooth", "dev1")
    finally:
        session.stop()


def test_switch_mic_failure_reverts_follow_system_default_flag(tmp_path: Path) -> None:
    """Failed switch_mic reverts is_follow_system_default() in both directions."""
    config = quinoa_audio.RecordingConfig(
        output_dir=str(tmp_path),
        mic_device_id=None,
        system_audio=False,
        sample_rate=48000,
    )
    session = quinoa_audio.start_recording(config)
    try:
        _collect_events_until(session, lambda evs: any(e.type_ == "started" for e in evs))
        assert session.is_follow_system_default() is True

        # Follow System Default -> failed manual override reverts to True.
        session.simulate_next_mic_switch_failure()
        session.switch_mic("missing_usb_mic")
        events = _collect_events_until(
            session,
            lambda evs: any(e.type_ == "mic_switch_failed" for e in evs),
        )
        assert any(e.type_ == "mic_switch_failed" for e in events)
        assert session.is_follow_system_default() is True

        # Valid switch to manual mic succeeds.
        session.switch_mic("usb_desk_mic")
        events = _collect_events_until(
            session,
            lambda evs: any(
                e.type_ == "mic_switched" and e.device_id == "usb_desk_mic" for e in evs
            ),
        )
        assert any(e.type_ == "mic_switched" and e.device_id == "usb_desk_mic" for e in events)
        assert session.is_follow_system_default() is False

        # Manual override -> failed switch back to default reverts to False.
        session.simulate_next_mic_switch_failure()
        session.switch_mic(None)
        events = _collect_events_until(
            session,
            lambda evs: any(e.type_ == "mic_switch_failed" for e in evs),
        )
        assert any(e.type_ == "mic_switch_failed" and e.device_id == "usb_desk_mic" for e in events)
        assert session.is_follow_system_default() is False
    finally:
        session.stop()


def test_short_dropout_gap_under_100ms_preserves_order_and_dual_track_alignment(
    tmp_path: Path,
) -> None:
    """A brief (<100ms) mic dropout pads silence before resumed audio and stays aligned with system."""
    config = quinoa_audio.RecordingConfig(
        output_dir=str(tmp_path),
        mic_device_id=None,
        system_audio=True,
        sample_rate=48000,
    )
    session = quinoa_audio.start_recording(config)
    _collect_events_until(session, lambda evs: any(e.type_ == "started" for e in evs))

    time.sleep(0.08)
    session.simulate_track_dropout("mic", "brief pipewire route blip")
    time.sleep(0.035)
    session.simulate_track_reattach("mic", "mock_mic_1")
    time.sleep(0.08)
    session.stop()

    mic_rate, mic_channels, mic_frames, mic_samples = _read_wav_pcm16(tmp_path / "microphone.wav")
    sys_rate, sys_channels, sys_frames, _ = _read_wav_pcm16(tmp_path / "system.wav")

    assert mic_rate == 48000
    assert mic_channels == 1
    assert sys_rate == 48000
    assert sys_channels == 2

    # Silence gap appears strictly between pre-dropout and post-reattach live audio.
    first_zero = mic_samples.index(0)
    last_zero = len(mic_samples) - 1 - mic_samples[::-1].index(0)
    assert first_zero > 0
    assert last_zero < len(mic_samples) - 1
    assert all(s == 0 for s in mic_samples[first_zero : last_zero + 1])
    silence_frames = last_zero - first_zero + 1
    assert silence_frames >= 480, f"Expected >=10ms silence for 35ms gap, got {silence_frames}"

    # Dual-track alignment: mic and system frame counts match within 10ms (480 frames).
    assert abs(mic_frames - sys_frames) <= 480, (
        f"Dual-track drift too large: mic={mic_frames}, sys={sys_frames}"
    )
