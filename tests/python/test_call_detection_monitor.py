"""Tests for PipeWire Call/stream detection and registry ID tracking in quinoa_audio."""

from __future__ import annotations

import os

import quinoa_audio


def test_mock_stream_start_and_stop_events() -> None:
    """External mic streams emit structured stream_started and stream_ended events."""
    monitor = quinoa_audio.subscribe_device_changes()
    try:
        # Drain initial mock hot-plug device event; stream queue starts empty.
        initial_devices = monitor.poll()
        assert len(initial_devices) == 1
        assert monitor.poll_stream_events() == []

        monitor.inject_stream_started(
            101,
            application_name="Google Chrome",
            node_name="Chromium input",
            media_name="Google Meet - Daily Standup",
        )

        # Stream events stay separate from device hot-plug events.
        assert monitor.poll() == []

        started_events = monitor.poll_stream_events()
        assert len(started_events) == 1
        ev = started_events[0]
        assert ev.type_ == "stream_started"
        assert ev.stream_id == 101
        assert ev.application_name == "Google Chrome"
        assert ev.node_name == "Chromium input"
        assert ev.media_name == "Google Meet - Daily Standup"

        # Queue is drained after poll.
        assert monitor.poll_stream_events() == []

        monitor.inject_stream_ended(101)
        ended_events = monitor.poll_stream_events()
        assert len(ended_events) == 1
        end_ev = ended_events[0]
        assert end_ev.type_ == "stream_ended"
        assert end_ev.stream_id == 101
        assert end_ev.application_name == "Google Chrome"
        assert end_ev.node_name == "Chromium input"
        assert end_ev.media_name == "Google Meet - Daily Standup"

        # Ending an already-ended or unknown stream emits nothing.
        monitor.inject_stream_ended(101)
        monitor.inject_stream_ended(9999)
        assert monitor.poll_stream_events() == []
    finally:
        monitor.stop()


def test_mock_multiple_concurrent_streams_tracked_by_id() -> None:
    """Multiple concurrent external mic streams resolve independently by stream_id."""
    monitor = quinoa_audio.subscribe_device_changes()
    try:
        monitor.inject_stream_started(
            201,
            application_name="Zoom",
            node_name="zoom-mic",
            media_name="Zoom Meeting",
        )
        monitor.inject_stream_started(
            202,
            application_name="Slack",
            node_name="slack-huddle",
            media_name="Huddle",
        )

        events = monitor.poll_stream_events()
        assert [(e.type_, e.stream_id, e.application_name) for e in events] == [
            ("stream_started", 201, "Zoom"),
            ("stream_started", 202, "Slack"),
        ]

        monitor.inject_stream_ended(201)
        ended_first = monitor.poll_stream_events()
        assert [(e.type_, e.stream_id, e.application_name) for e in ended_first] == [
            ("stream_ended", 201, "Zoom"),
        ]

        monitor.inject_stream_ended(202)
        ended_second = monitor.poll_stream_events()
        assert [(e.type_, e.stream_id, e.application_name) for e in ended_second] == [
            ("stream_ended", 202, "Slack"),
        ]
    finally:
        monitor.stop()


def test_mock_self_exclusion_filters_quinoa_capture_streams() -> None:
    """Quinoa's own capture streams (by node name, app name, or PID) are excluded."""
    monitor = quinoa_audio.subscribe_device_changes()
    try:
        monitor.inject_stream_started(301, application_name="python3", node_name="quinoa-mic")
        monitor.inject_stream_started(302, application_name="python3", node_name="quinoa-sys")
        monitor.inject_stream_started(303, application_name="Quinoa", node_name="capture")
        monitor.inject_stream_started(
            304,
            application_name="python3",
            node_name="anon-capture",
            application_process_id=os.getpid(),
        )
        assert monitor.poll_stream_events() == []

        for stream_id in (301, 302, 303, 304):
            monitor.inject_stream_ended(stream_id)
        assert monitor.poll_stream_events() == []
    finally:
        monitor.stop()


def test_mock_self_exclusion_filters_pw_stream_new_media_name_defaults() -> None:
    """Realistic pw_stream_new defaults (node_name='python3.12', media_name='quinoa-*') are excluded."""
    monitor = quinoa_audio.subscribe_device_changes()
    try:
        # Matches real pw_stream_new(core, "quinoa-mic", ...) defaults where node.name is the
        # Python binary, application.name may be absent, and media.name carries the stream name.
        monitor.inject_stream_started(
            311,
            application_name=None,
            node_name="python3.12",
            media_name="quinoa-mic",
            application_process_id=None,
        )
        monitor.inject_stream_started(
            312,
            application_name="python3.12",
            node_name="python3.12",
            media_name="quinoa-sys",
            application_process_id=os.getpid() + 1000,
        )
        assert monitor.poll_stream_events() == []

        for stream_id in (311, 312):
            monitor.inject_stream_ended(stream_id)
        assert monitor.poll_stream_events() == []

        # A non-Quinoa Python stream with a different PID must still be reported.
        monitor.inject_stream_started(
            313,
            application_name=None,
            node_name="python3.12",
            media_name="voice-dictation",
            application_process_id=os.getpid() + 2000,
        )
        events = monitor.poll_stream_events()
        assert [(e.type_, e.stream_id, e.node_name, e.media_name) for e in events] == [
            ("stream_started", 313, "python3.12", "voice-dictation")
        ]
    finally:
        monitor.stop()


def test_mock_stream_monitor_peak_meters_are_ignored() -> None:
    """PipeWire peak-monitor streams (stream.monitor='true') do not trigger Calls."""
    monitor = quinoa_audio.subscribe_device_changes()
    try:
        monitor.inject_stream_started(
            401,
            application_name="plasma-pa",
            node_name="Peak detect",
            media_name="Peak detect",
            stream_monitor="true",
        )
        monitor.inject_stream_started(
            402,
            application_name="pavucontrol",
            node_name="Peak detect",
            media_name="Peak detect",
            stream_monitor="1",
        )
        assert monitor.poll_stream_events() == []

        monitor.inject_stream_started(
            403,
            application_name="Zoom",
            node_name="zoom-mic",
            media_name="Zoom Meeting",
            stream_monitor="false",
        )
        events = monitor.poll_stream_events()
        assert [(e.type_, e.stream_id, e.application_name) for e in events] == [
            ("stream_started", 403, "Zoom")
        ]
    finally:
        monitor.stop()


def test_mock_device_add_remove_id_and_name_consistency() -> None:
    """Removing a tracked device resolves the exact same device_id and device_name as add."""
    monitor = quinoa_audio.subscribe_device_changes()
    try:
        # Drain initial mock device event.
        monitor.poll()

        monitor.inject_device_added(
            42,
            node_name="alsa_input.usb-Shure_MV7-00.mono-fallback",
            node_description="Shure MV7",
            media_class="Audio/Source",
        )
        added = monitor.poll()
        assert len(added) == 1
        assert added[0].type_ == "added"
        assert added[0].device_id == "alsa_input.usb-Shure_MV7-00.mono-fallback"
        assert added[0].device_name == "Shure MV7"

        monitor.inject_global_removed(42)
        removed = monitor.poll()
        assert len(removed) == 1
        assert removed[0].type_ == "removed"
        assert removed[0].device_id == "alsa_input.usb-Shure_MV7-00.mono-fallback"
        assert removed[0].device_name == "Shure MV7"

        # Untracked global removal must not emit spurious events.
        monitor.inject_global_removed(42)
        monitor.inject_global_removed(888)
        assert monitor.poll() == []
    finally:
        monitor.stop()


def test_stream_event_construction_and_repr() -> None:
    """StreamEvent can be constructed directly for Python unit tests."""
    event = quinoa_audio.StreamEvent(
        "stream_started",
        55,
        application_name="Firefox",
        node_name="firefox-mic",
        media_name="Meet",
    )
    assert event.type_ == "stream_started"
    assert event.stream_id == 55
    assert event.application_name == "Firefox"
    assert event.node_name == "firefox-mic"
    assert event.media_name == "Meet"
    assert "Firefox" in repr(event)
