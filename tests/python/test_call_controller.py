"""Tests for Call lifecycle controller, Call Ignore List, Meeting auto-linking, and notification deduplication."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from quinoa.audio.call_controller import (
    CallController,
    CallState,
    MeetingLink,
    resolve_meeting_link,
)


@dataclass
class FakeStreamEvent:
    """Minimal StreamEvent stand-in matching quinoa_audio.StreamEvent attributes."""

    type_: str
    stream_id: int
    application_name: str | None = None
    node_name: str | None = None
    media_name: str | None = None


class FakeClock:
    """Controllable monotonic clock for deterministic state machine tests."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class InMemoryConfig:
    """In-memory config store avoiding disk writes during tests."""

    def __init__(self, initial: dict[str, object] | None = None) -> None:
        self._data: dict[str, object] = dict(initial or {})

    def get(self, key: str, default: object = None) -> object:
        return self._data.get(key, default)

    def set(self, key: str, value: object) -> None:
        self._data[key] = value


def test_call_debounces_external_stream_for_three_seconds() -> None:
    """An external mic stream must stay active for 3 seconds before declaring a Call active."""
    clock = FakeClock()
    controller = CallController(config_store=InMemoryConfig(), monotonic_clock=clock)

    assert controller.state is CallState.IDLE
    assert not controller.is_call_detected()
    assert not controller.snapshot().should_prompt

    controller.handle_stream_events(
        [
            FakeStreamEvent(
                type_="stream_started",
                stream_id=10,
                application_name="Google Chrome",
                node_name="Chromium input",
                media_name="Google Meet",
            )
        ]
    )

    assert controller.state is CallState.DEBOUNCING
    assert not controller.is_call_detected()
    assert not controller.snapshot().should_prompt

    clock.advance(2.9)
    controller.tick()
    assert controller.state is CallState.DEBOUNCING
    assert not controller.is_call_detected()

    clock.advance(0.1)
    controller.tick()
    snap = controller.snapshot()
    assert snap.state is CallState.CALL_ACTIVE
    assert controller.is_call_detected()
    assert snap.should_prompt
    assert snap.primary_app_name == "Google Chrome"


def test_brief_mic_blip_under_three_seconds_does_not_activate_call() -> None:
    """A mic stream that closes before the 3-second debounce returns to IDLE without prompting."""
    clock = FakeClock()
    controller = CallController(config_store=InMemoryConfig(), monotonic_clock=clock)

    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_started", stream_id=11, application_name="Zoom")]
    )
    clock.advance(2.0)
    controller.tick()
    assert controller.state is CallState.DEBOUNCING

    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_ended", stream_id=11, application_name="Zoom")]
    )
    clock.advance(5.0)
    controller.tick()

    assert controller.state is CallState.IDLE
    assert not controller.is_call_detected()
    assert not controller.snapshot().should_prompt


def test_overlapping_streams_keep_call_alive_until_all_close() -> None:
    """Closing one stream while another external stream remains open keeps the Call active."""
    clock = FakeClock()
    controller = CallController(config_store=InMemoryConfig(), monotonic_clock=clock)

    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_started", stream_id=1, application_name="Chrome")]
    )
    clock.advance(2.0)
    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_started", stream_id=2, application_name="Slack")]
    )
    clock.advance(0.5)
    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_ended", stream_id=1, application_name="Chrome")]
    )
    clock.advance(0.5)
    controller.tick()

    assert controller.state is CallState.CALL_ACTIVE
    assert controller.is_call_detected()
    assert controller.snapshot().primary_app_name == "Slack"

    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_ended", stream_id=2, application_name="Slack")]
    )
    assert controller.state is CallState.IDLE
    assert not controller.is_call_detected()


def test_call_ignore_list_filters_default_apps() -> None:
    """Default Call Ignore List excludes OBS and dictation tools case-insensitively."""
    clock = FakeClock()
    cfg = InMemoryConfig()
    controller = CallController(config_store=cfg, monotonic_clock=clock)

    controller.handle_stream_events(
        [
            FakeStreamEvent(
                type_="stream_started",
                stream_id=20,
                application_name="OBS Studio",
                node_name="obs",
            ),
            FakeStreamEvent(
                type_="stream_started",
                stream_id=21,
                application_name="nerd-dictation",
                node_name="python3",
            ),
        ]
    )
    clock.advance(5.0)
    controller.tick()

    assert controller.state is CallState.IDLE
    assert not controller.is_call_detected()
    assert controller.snapshot().active_streams == ()


def test_call_ignore_list_persists_user_additions_and_removals() -> None:
    """Adding/removing apps updates the persisted Call Ignore List and filters live streams."""
    clock = FakeClock()
    cfg = InMemoryConfig()
    controller = CallController(config_store=cfg, monotonic_clock=clock)

    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_started", stream_id=30, application_name="Audacity")]
    )
    clock.advance(3.0)
    controller.tick()
    assert controller.state is CallState.CALL_ACTIVE

    # Adding an active app to the Call Ignore List immediately drops it and ends the Call.
    controller.add_ignored_app("Audacity")
    assert "audacity" in [app.lower() for app in controller.ignored_apps]
    assert controller.state is CallState.IDLE
    assert not controller.is_call_detected()

    # Persisted list is honored by a fresh controller instance.
    reloaded = CallController(config_store=cfg, monotonic_clock=clock)
    reloaded.handle_stream_events(
        [FakeStreamEvent(type_="stream_started", stream_id=31, application_name="Audacity")]
    )
    clock.advance(5.0)
    reloaded.tick()
    assert reloaded.state is CallState.IDLE

    # Removing the app allows it to trigger a Call again.
    reloaded.remove_ignored_app("audacity")
    reloaded.handle_stream_events(
        [FakeStreamEvent(type_="stream_started", stream_id=32, application_name="Audacity")]
    )
    clock.advance(3.0)
    reloaded.tick()
    assert reloaded.state is CallState.CALL_ACTIVE


def test_dismiss_prompt_lasts_for_current_call_and_resets_on_new_call() -> None:
    """Dismissing suppresses the prompt for the remainder of the Call, resetting on a new Call."""
    clock = FakeClock()
    controller = CallController(config_store=InMemoryConfig(), monotonic_clock=clock)

    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_started", stream_id=40, application_name="Google Chrome")]
    )
    clock.advance(3.0)
    controller.tick()
    assert controller.snapshot().should_prompt

    # Dismissing hides the prompt while keeping the Call detected.
    snap = controller.dismiss_prompt()
    assert snap.state is CallState.CALL_ACTIVE
    assert snap.call_active
    assert snap.prompt_dismissed
    assert not snap.should_prompt

    # Another stream joining/leaving during the same Call does not re-trigger the prompt.
    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_started", stream_id=41, application_name="Slack")]
    )
    clock.advance(5.0)
    controller.tick()
    assert not controller.snapshot().should_prompt
    assert controller.snapshot().prompt_dismissed

    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_ended", stream_id=40, application_name="Google Chrome")]
    )
    assert not controller.snapshot().should_prompt
    assert controller.snapshot().call_active

    # Ending all streams ends the Call and resets dismissal state.
    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_ended", stream_id=41, application_name="Slack")]
    )
    assert controller.state is CallState.IDLE
    assert not controller.snapshot().prompt_dismissed

    # Starting a new Call after 3s debounce prompts again.
    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_started", stream_id=42, application_name="Zoom")]
    )
    clock.advance(3.0)
    snap = controller.tick()
    assert snap.state is CallState.CALL_ACTIVE
    assert snap.should_prompt
    assert not snap.prompt_dismissed


def test_zero_friction_meeting_autolink_matches_in_progress_and_imminent_meetings() -> None:
    """Auto-linking matches an in-progress or +-10 min Meeting without any dialog."""
    now = datetime(2026, 12, 1, 15, 0, 0, tzinfo=UTC)
    in_progress = {
        "event_id": "evt-standup",
        "title": "Daily Standup",
        "start_time": (now - timedelta(minutes=12)).isoformat(),
        "end_time": (now + timedelta(minutes=18)).isoformat(),
        "hidden": 0,
    }
    imminent = {
        "event_id": "evt-design",
        "title": "Design Review",
        "start_time": (now + timedelta(minutes=8)).isoformat(),
        "end_time": (now + timedelta(minutes=38)).isoformat(),
        "hidden": 0,
    }

    # Prefers in-progress Meeting over imminent Meeting.
    result = resolve_meeting_link([imminent, in_progress], now=now)
    assert result == MeetingLink(
        event_id="evt-standup",
        title="Daily Standup",
        is_impromptu=False,
        meeting=in_progress,
    )

    # Matches imminent Meeting within +10 min when no Meeting is in progress.
    imminent_result = resolve_meeting_link([imminent], now=now)
    assert not imminent_result.is_impromptu
    assert imminent_result.event_id == "evt-design"
    assert imminent_result.title == "Design Review"


def test_zero_friction_meeting_autolink_falls_back_to_impromptu_when_none_match() -> None:
    """Outside +-10 min (or hidden), auto-linking falls back to an impromptu Recording."""
    now = datetime(2026, 12, 1, 15, 0, 0, tzinfo=UTC)
    meetings = [
        {
            "event_id": "evt-too-far",
            "title": "Later Sync",
            "start_time": (now + timedelta(minutes=11)).isoformat(),
            "end_time": (now + timedelta(minutes=41)).isoformat(),
            "hidden": 0,
        },
        {
            "event_id": "evt-ended-earlier",
            "title": "Morning Retro",
            "start_time": (now - timedelta(minutes=60)).isoformat(),
            "end_time": (now - timedelta(minutes=15)).isoformat(),
            "hidden": 0,
        },
        {
            "event_id": "evt-hidden",
            "title": "Hidden Block",
            "start_time": (now - timedelta(minutes=5)).isoformat(),
            "end_time": (now + timedelta(minutes=25)).isoformat(),
            "hidden": 1,
        },
    ]

    controller = CallController(
        config_store=InMemoryConfig(),
        meeting_provider=lambda: meetings,
        wall_clock=lambda: now,
    )
    link = controller.resolve_meeting_link()
    assert link == MeetingLink(event_id=None, title=None, is_impromptu=True, meeting=None)


def test_zero_friction_meeting_autolink_prefers_unlinked_in_progress_meeting() -> None:
    """When two Meetings are in progress, an unlinked Meeting is preferred over an already-linked one."""
    now = datetime(2026, 12, 1, 15, 0, 0, tzinfo=UTC)
    already_linked = {
        "event_id": "evt-linked",
        "title": "Linked Sync",
        "start_time": (now - timedelta(minutes=5)).isoformat(),
        "end_time": (now + timedelta(minutes=25)).isoformat(),
        "recording_id": "rec-123",
    }
    unlinked = {
        "event_id": "evt-unlinked",
        "title": "Unlinked Sync",
        "start_time": (now - timedelta(minutes=10)).isoformat(),
        "end_time": (now + timedelta(minutes=20)).isoformat(),
        "recording_id": None,
    }

    result = resolve_meeting_link([already_linked, unlinked], now=now)
    assert not result.is_impromptu
    assert result.event_id == "evt-unlinked"
    assert result.title == "Unlinked Sync"


def test_auto_stop_countdown_triggers_after_fifteen_seconds() -> None:
    """Closing all non-ignored streams during a Recording starts a 15s Auto-Stop Countdown."""
    clock = FakeClock()
    auto_stop_calls: list[float] = []
    controller = CallController(
        config_store=InMemoryConfig(),
        monotonic_clock=clock,
        on_auto_stop=lambda: auto_stop_calls.append(clock()),
    )

    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_started", stream_id=50, application_name="Google Chrome")]
    )
    clock.advance(3.0)
    controller.tick()
    assert controller.state is CallState.CALL_ACTIVE

    controller.set_recording_active(True)
    assert controller.state is CallState.RECORDING
    assert not controller.snapshot().should_prompt

    # All non-ignored streams close -> start 15s Auto-Stop Countdown.
    snap = controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_ended", stream_id=50, application_name="Google Chrome")]
    )
    assert snap.state is CallState.AUTO_STOP_COUNTDOWN
    assert snap.auto_stop_remaining_seconds == 15.0
    assert auto_stop_calls == []

    # Ignored app opening during countdown must not cancel Auto-Stop Countdown.
    clock.advance(5.0)
    snap = controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_started", stream_id=51, application_name="OBS Studio")]
    )
    assert snap.state is CallState.AUTO_STOP_COUNTDOWN
    assert snap.auto_stop_remaining_seconds == 10.0
    assert auto_stop_calls == []

    # Still waiting just before 15 seconds.
    clock.advance(9.9)
    snap = controller.tick()
    assert snap.state is CallState.AUTO_STOP_COUNTDOWN
    assert snap.auto_stop_remaining_seconds is not None
    assert snap.auto_stop_remaining_seconds > 0.0
    assert auto_stop_calls == []

    # At 15.0 seconds, auto-stop fires once.
    clock.advance(0.1)
    snap = controller.tick()
    assert len(auto_stop_calls) == 1
    assert snap.auto_stop_remaining_seconds == 0.0

    # Additional ticks before recording finishes do not fire duplicate auto-stops.
    clock.advance(5.0)
    controller.tick()
    assert len(auto_stop_calls) == 1

    # Once recording stops, controller returns to IDLE.
    snap = controller.set_recording_active(False)
    assert snap.state is CallState.IDLE
    assert snap.auto_stop_remaining_seconds is None


def test_auto_stop_countdown_cancels_when_call_reconnects() -> None:
    """Re-opening a non-ignored mic stream during the countdown cancels auto-stop."""
    clock = FakeClock()
    auto_stop_calls: list[float] = []
    controller = CallController(
        config_store=InMemoryConfig(),
        monotonic_clock=clock,
        on_auto_stop=lambda: auto_stop_calls.append(clock()),
    )

    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_started", stream_id=60, application_name="Zoom")]
    )
    clock.advance(3.0)
    controller.tick()
    controller.set_recording_active(True)

    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_ended", stream_id=60, application_name="Zoom")]
    )
    clock.advance(10.0)
    assert controller.tick().state is CallState.AUTO_STOP_COUNTDOWN

    # Call reconnects before 15s -> countdown cancels immediately.
    snap = controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_started", stream_id=61, application_name="Zoom")]
    )
    assert snap.state is CallState.RECORDING
    assert snap.auto_stop_remaining_seconds is None

    clock.advance(20.0)
    controller.tick()
    assert controller.state is CallState.RECORDING
    assert auto_stop_calls == []


def test_keep_recording_cancels_auto_stop_countdown() -> None:
    """Explicit 'Keep Recording' cancels the Auto-Stop Countdown and continues recording."""
    clock = FakeClock()
    auto_stop_calls: list[float] = []
    controller = CallController(
        config_store=InMemoryConfig(),
        monotonic_clock=clock,
        on_auto_stop=lambda: auto_stop_calls.append(clock()),
    )

    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_started", stream_id=70, application_name="Slack")]
    )
    clock.advance(3.0)
    controller.tick()
    controller.set_recording_active(True)

    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_ended", stream_id=70, application_name="Slack")]
    )
    clock.advance(7.0)
    assert controller.tick().state is CallState.AUTO_STOP_COUNTDOWN

    snap = controller.keep_recording()
    assert snap.state is CallState.RECORDING
    assert snap.auto_stop_remaining_seconds is None

    clock.advance(30.0)
    controller.tick()
    assert controller.state is CallState.RECORDING
    assert auto_stop_calls == []


def test_notification_worker_keeps_pre_meeting_toast_and_suppresses_reminder_during_call(
    monkeypatch,
) -> None:
    """NotificationWorker keeps 5-min pre-meeting toast and suppresses start reminder during a Call."""
    from quinoa.calendar import notification_worker as nw

    now = datetime(2026, 12, 1, 10, 0, 0)
    upcoming_meeting = {
        "event_id": "evt-upcoming",
        "title": "Upcoming Sync",
        "meet_link": "https://meet.google.com/abc-defg-hij",
        "start_time": (now + timedelta(minutes=4)).isoformat(),
        "recording_id": None,
    }
    started_meeting = {
        "event_id": "evt-started",
        "title": "Started Standup",
        "meet_link": "https://meet.google.com/xyz-uvwx-yz",
        "start_time": (now - timedelta(minutes=3)).isoformat(),
        "recording_id": None,
    }

    class FakeDb:
        def get_todays_calendar_events(self) -> list[dict[str, str | None]]:
            return [upcoming_meeting, started_meeting]

    monkeypatch.setattr(nw, "get_now", lambda: now)
    monkeypatch.setattr(nw, "config", InMemoryConfig())

    clock = FakeClock()
    worker = nw.NotificationWorker(FakeDb())  # type: ignore[arg-type]
    controller = CallController(
        config_store=InMemoryConfig(),
        monotonic_clock=clock,
        on_call_detected_changed=worker.set_call_detected,
    )

    upcoming_emitted: list[tuple[str, str, int]] = []
    reminders_emitted: list[tuple[str, str]] = []
    worker.notify.connect(lambda t, m, d: upcoming_emitted.append((t, m, d)))
    worker.recording_reminder.connect(lambda eid, t: reminders_emitted.append((eid, t)))

    # Activate a Call (3s debounce).
    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_started", stream_id=80, application_name="Google Chrome")]
    )
    clock.advance(3.0)
    controller.tick()
    assert controller.is_call_detected()

    # Check notifications while Call is active:
    # - 5-min pre-meeting toast MUST still fire.
    # - 'Meeting started' recording reminder MUST be suppressed.
    worker._check_notifications()
    assert len(upcoming_emitted) == 1
    assert "Upcoming Sync" in upcoming_emitted[0][0]
    assert reminders_emitted == []

    # When the Call ends without recording, the reminder is no longer suppressed.
    controller.handle_stream_events(
        [FakeStreamEvent(type_="stream_ended", stream_id=80, application_name="Google Chrome")]
    )
    assert not controller.is_call_detected()

    worker._check_notifications()
    assert reminders_emitted == [("evt-started", "Started Standup")]


def test_notification_worker_respects_call_detected_provider(monkeypatch) -> None:
    """NotificationWorker also suppresses reminders when call_detected_provider returns True."""
    from quinoa.calendar import notification_worker as nw

    now = datetime(2026, 12, 1, 10, 0, 0)
    started_meeting = {
        "event_id": "evt-provider",
        "title": "Provider Sync",
        "meet_link": "https://meet.google.com/aaa-bbbb-ccc",
        "start_time": (now - timedelta(minutes=4)).isoformat(),
        "recording_id": None,
    }

    class FakeDb:
        def get_todays_calendar_events(self) -> list[dict[str, str | None]]:
            return [started_meeting]

    monkeypatch.setattr(nw, "get_now", lambda: now)
    monkeypatch.setattr(nw, "config", InMemoryConfig())

    call_active = True
    worker = nw.NotificationWorker(
        FakeDb(),  # type: ignore[arg-type]
        call_detected_provider=lambda: call_active,
    )
    reminders: list[tuple[str, str]] = []
    worker.recording_reminder.connect(lambda eid, t: reminders.append((eid, t)))

    worker._check_notifications()
    assert reminders == []

    call_active = False
    worker._check_notifications()
    assert reminders == [("evt-provider", "Provider Sync")]


def test_call_controller_polls_real_quinoa_audio_mock_monitor() -> None:
    """CallController.poll() consumes quinoa_audio.DeviceMonitor.poll_stream_events() end-to-end."""
    import quinoa_audio

    clock = FakeClock()
    auto_stop_fired = False

    def _on_auto_stop() -> None:
        nonlocal auto_stop_fired
        auto_stop_fired = True

    controller = CallController(
        config_store=InMemoryConfig(),
        monotonic_clock=clock,
        on_auto_stop=_on_auto_stop,
    )
    monitor = quinoa_audio.subscribe_device_changes()
    try:
        # Ignored app (OBS) is filtered out even via the real Rust mock monitor.
        monitor.inject_stream_started(901, application_name="OBS Studio", node_name="obs")
        controller.poll(monitor)
        clock.advance(4.0)
        assert controller.poll(monitor).state is CallState.IDLE

        # External Call app activates after 3s debounce.
        monitor.inject_stream_started(
            902,
            application_name="Google Chrome",
            node_name="Chromium input",
            media_name="Google Meet",
        )
        assert controller.poll(monitor).state is CallState.DEBOUNCING
        clock.advance(3.0)
        snap = controller.poll(monitor)
        assert snap.state is CallState.CALL_ACTIVE
        assert snap.primary_app_name == "Google Chrome"

        # Recording starts, then external stream closes -> 15s Auto-Stop Countdown -> triggers.
        controller.set_recording_active(True)
        monitor.inject_stream_ended(902)
        snap = controller.poll(monitor)
        assert snap.state is CallState.AUTO_STOP_COUNTDOWN
        assert snap.auto_stop_remaining_seconds == 15.0

        clock.advance(15.0)
        controller.poll(monitor)
        assert auto_stop_fired
    finally:
        monitor.stop()
