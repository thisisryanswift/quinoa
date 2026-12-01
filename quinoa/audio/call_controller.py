"""Call lifecycle state machine, Call Ignore List, and zero-friction Meeting auto-linking.

Implements the Python side of PipeWire active-mic Call detection (ADR 0001) using
canonical domain terms from GLOSSARY.md.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Protocol

from quinoa.config import config as default_config
from quinoa.constants import (
    AUTO_STOP_COUNTDOWN_SECONDS,
    CALL_DEBOUNCE_SECONDS,
    DEFAULT_CALL_IGNORE_LIST,
    MEETING_AUTOLINK_WINDOW_MINUTES,
)
from quinoa.datetime_utils import parse_timestamp, utc_now

logger = logging.getLogger("quinoa")

CALL_IGNORE_LIST_CONFIG_KEY = "call_ignore_list"


class StreamEventLike(Protocol):
    """Structural interface matching ``quinoa_audio.StreamEvent``."""

    @property
    def type_(self) -> str: ...

    @property
    def stream_id(self) -> int: ...

    @property
    def application_name(self) -> str | None: ...

    @property
    def node_name(self) -> str | None: ...

    @property
    def media_name(self) -> str | None: ...


class StreamMonitorLike(Protocol):
    """Structural interface matching ``quinoa_audio.DeviceMonitor`` stream polling."""

    def poll_stream_events(self) -> Sequence[StreamEventLike]: ...


class ConfigStore(Protocol):
    """Minimal config persistence interface for dependency injection."""

    def get(self, key: str, default: Any = None) -> Any: ...

    def set(self, key: str, value: Any) -> None: ...


class CallState(Enum):
    """Lifecycle states for Call detection and Recording Auto-Stop Countdown."""

    IDLE = "idle"
    DEBOUNCING = "debouncing"
    CALL_ACTIVE = "call_active"
    RECORDING = "recording"
    AUTO_STOP_COUNTDOWN = "auto_stop_countdown"


@dataclass(frozen=True)
class CallStream:
    """An external PipeWire input stream contributing to a Call."""

    stream_id: int
    application_name: str | None = None
    node_name: str | None = None
    media_name: str | None = None

    @property
    def display_name(self) -> str:
        """Human-friendly application label for the stream."""
        for candidate in (self.application_name, self.node_name, self.media_name):
            if candidate and candidate.strip():
                return candidate.strip()
        return f"Stream {self.stream_id}"


# Backwards-compatibility alias for UI/tests migrating to GLOSSARY.md terminology.
ActiveStream = CallStream


@dataclass(frozen=True)
class MeetingLink:
    """Zero-friction Meeting auto-linking result for a Recording."""

    event_id: str | None
    title: str | None
    is_impromptu: bool
    meeting: dict[str, Any] | None = None


def _parse_optional_timestamp(raw: Any) -> datetime | None:
    if raw is None or not isinstance(raw, (str, datetime)):
        return None
    try:
        return parse_timestamp(raw)
    except (ValueError, TypeError):
        return None


def _has_linked_recording(meeting: Mapping[str, Any]) -> bool:
    rec_id = meeting.get("recording_id")
    if rec_id is None:
        rec_id = meeting.get("rec_id")
    return bool(rec_id)


def resolve_meeting_link(
    meetings: Iterable[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    window_minutes: int = MEETING_AUTOLINK_WINDOW_MINUTES,
) -> MeetingLink:
    """Match an active or imminent calendar Meeting without prompting the user.

    Matches a non-hidden Meeting that is either:
    - Currently in progress (``start_time <= now <= end_time``), or
    - Starting within ``±window_minutes`` of ``now`` (default ±10 minutes).

    Ranking prefers unlinked Meetings over already-linked ones, then solidly
    in-progress or imminent-starting-soon (within 5 minutes) Meetings ordered
    by proximity to ``start_time``, then further-out imminent Meetings, then
    in-progress Meetings near their end, and finally recently ended Meetings.
    Falls back to an impromptu Recording when no Meeting matches.
    """
    now_utc = parse_timestamp(now) if now is not None else utc_now()
    window = timedelta(minutes=window_minutes)
    imminent_priority_window = timedelta(minutes=min(5, window_minutes))
    candidates: list[tuple[tuple[int, int, float], Mapping[str, Any]]] = []

    for meeting in meetings:
        if meeting.get("hidden"):
            continue
        start_dt = _parse_optional_timestamp(meeting.get("start_time"))
        if start_dt is None:
            continue
        end_dt = _parse_optional_timestamp(meeting.get("end_time"))

        in_progress = end_dt is not None and start_dt <= now_utc <= end_dt
        within_window = abs(start_dt - now_utc) <= window

        if not (in_progress or within_window):
            continue

        if in_progress and end_dt is not None:
            remaining = end_dt - now_utc
            elapsed = now_utc - start_dt
            ending_soon = remaining <= imminent_priority_window and elapsed > remaining
            tier = 2 if ending_soon else 0
        elif start_dt >= now_utc:
            tier = 0 if (start_dt - now_utc) <= imminent_priority_window else 1
        else:
            # Recently started within -window_minutes (either no end_time or just ended)
            tier = 3

        linked_rank = 1 if _has_linked_recording(meeting) else 0
        distance_seconds = abs((start_dt - now_utc).total_seconds())
        candidates.append(((linked_rank, tier, distance_seconds), meeting))

    if not candidates:
        return MeetingLink(event_id=None, title=None, is_impromptu=True, meeting=None)

    candidates.sort(key=lambda item: item[0])
    best = dict(candidates[0][1])
    raw_event_id = best.get("event_id")
    raw_title = best.get("title")
    event_id = str(raw_event_id) if raw_event_id else None
    title = str(raw_title) if raw_title else None
    return MeetingLink(
        event_id=event_id,
        title=title,
        is_impromptu=False,
        meeting=best,
    )


@dataclass(frozen=True, init=False)
class CallStatus:
    """Immutable snapshot of the Call lifecycle controller state."""

    state: CallState
    call_active: bool
    should_prompt: bool
    prompt_dismissed: bool
    call_streams: tuple[CallStream, ...]
    primary_app_name: str | None
    auto_stop_remaining_seconds: float | None = None

    def __init__(
        self,
        state: CallState,
        call_active: bool,
        should_prompt: bool,
        prompt_dismissed: bool,
        call_streams: tuple[CallStream, ...] | None = None,
        primary_app_name: str | None = None,
        auto_stop_remaining_seconds: float | None = None,
        *,
        active_streams: tuple[CallStream, ...] | None = None,
    ) -> None:
        resolved_streams = (
            call_streams
            if call_streams is not None
            else (active_streams if active_streams is not None else ())
        )
        object.__setattr__(self, "state", state)
        object.__setattr__(self, "call_active", call_active)
        object.__setattr__(self, "should_prompt", should_prompt)
        object.__setattr__(self, "prompt_dismissed", prompt_dismissed)
        object.__setattr__(self, "call_streams", resolved_streams)
        object.__setattr__(self, "primary_app_name", primary_app_name)
        object.__setattr__(self, "auto_stop_remaining_seconds", auto_stop_remaining_seconds)

    @property
    def active_streams(self) -> tuple[CallStream, ...]:
        """Backwards-compatible alias for ``call_streams``."""
        return self.call_streams


class CallController:
    """State machine managing Call detection, dismissal, Meeting auto-linking, and Auto-Stop."""

    def __init__(
        self,
        *,
        config_store: ConfigStore | None = None,
        monotonic_clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = utc_now,
        meeting_provider: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
        debounce_seconds: float = CALL_DEBOUNCE_SECONDS,
        auto_stop_countdown_seconds: float = AUTO_STOP_COUNTDOWN_SECONDS,
        meeting_window_minutes: int = MEETING_AUTOLINK_WINDOW_MINUTES,
        on_auto_stop: Callable[[], None] | None = None,
        on_call_detected_changed: Callable[[bool], None] | None = None,
    ) -> None:
        self._config: ConfigStore = config_store if config_store is not None else default_config
        self._monotonic = monotonic_clock
        self._wall_clock = wall_clock
        self._meeting_provider = meeting_provider
        self._debounce_seconds = debounce_seconds
        self._auto_stop_countdown_seconds = auto_stop_countdown_seconds
        self._meeting_window_minutes = meeting_window_minutes
        self._on_auto_stop = on_auto_stop
        self._on_call_detected_changed = on_call_detected_changed

        self._state: CallState = CallState.IDLE
        self._observed_streams: dict[int, CallStream] = {}
        self._call_streams: dict[int, CallStream] = {}
        self._debounce_started_at: float | None = None
        self._auto_stop_started_at: float | None = None
        self._auto_stop_triggered: bool = False
        self._prompt_dismissed: bool = False
        self._is_recording: bool = False
        self._call_was_active_during_recording: bool = False
        self._last_call_detected: bool = False

    @property
    def state(self) -> CallState:
        """Current Call lifecycle state."""
        return self._state

    @property
    def ignored_apps(self) -> tuple[str, ...]:
        """Current persisted Call Ignore List entries."""
        raw = self._config.get(CALL_IGNORE_LIST_CONFIG_KEY, None)
        if raw is None:
            return DEFAULT_CALL_IGNORE_LIST
        if not isinstance(raw, (list, tuple, set)):
            return DEFAULT_CALL_IGNORE_LIST
        entries: list[str] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, str):
                continue
            cleaned = item.strip()
            normalized = cleaned.lower()
            if cleaned and normalized not in seen:
                seen.add(normalized)
                entries.append(cleaned)
        return tuple(entries)

    def is_stream_ignored(self, stream: CallStream | StreamEventLike) -> bool:
        """Return True if the stream matches an entry on the Call Ignore List."""
        ignored = {entry.strip().lower() for entry in self.ignored_apps if entry.strip()}
        if not ignored:
            return False
        for candidate in (stream.application_name, stream.node_name, stream.media_name):
            if candidate and candidate.strip().lower() in ignored:
                return True
        return False

    def set_ignore_list(self, app_names: Iterable[str]) -> CallStatus:
        """Replace the persisted Call Ignore List and immediately reconcile observed streams."""
        entries: list[str] = []
        seen: set[str] = set()
        for item in app_names:
            cleaned = item.strip()
            normalized = cleaned.lower()
            if cleaned and normalized not in seen:
                seen.add(normalized)
                entries.append(cleaned)
        self._config.set(CALL_IGNORE_LIST_CONFIG_KEY, entries)
        logger.info("Updated Call Ignore List (%d entries)", len(entries))
        return self.reconcile_ignore_list()

    def reconcile_ignore_list(self) -> CallStatus:
        """Re-evaluate all currently observed streams against the Call Ignore List."""
        to_remove = [
            stream_id
            for stream_id, stream in self._call_streams.items()
            if self.is_stream_ignored(stream)
        ]
        for stream_id in to_remove:
            self._remove_eligible_stream(stream_id)

        for stream_id, stream in self._observed_streams.items():
            if stream_id not in self._call_streams and not self.is_stream_ignored(stream):
                self._add_eligible_stream(stream)

        return self.tick()

    def add_ignored_app(self, app_name: str) -> CallStatus:
        """Persist an application name to the Call Ignore List and re-evaluate observed streams."""
        cleaned = app_name.strip()
        if not cleaned:
            return self.snapshot()

        current = list(self.ignored_apps)
        if cleaned.lower() not in {entry.lower() for entry in current}:
            current.append(cleaned)
            self._config.set(CALL_IGNORE_LIST_CONFIG_KEY, current)
            logger.info("Added '%s' to Call Ignore List", cleaned)

        return self.reconcile_ignore_list()

    def remove_ignored_app(self, app_name: str) -> CallStatus:
        """Remove an application name from the persisted Call Ignore List and re-evaluate streams."""
        target = app_name.strip().lower()
        if not target:
            return self.snapshot()
        updated = [entry for entry in self.ignored_apps if entry.lower() != target]
        self._config.set(CALL_IGNORE_LIST_CONFIG_KEY, updated)
        logger.info("Removed '%s' from Call Ignore List", app_name.strip())
        return self.reconcile_ignore_list()

    def is_call_detected(self) -> bool:
        """Return True when a debounced Call is currently active."""
        return self._state is CallState.CALL_ACTIVE or (
            self._state is CallState.RECORDING
            and self._call_was_active_during_recording
            and bool(self._call_streams)
        )

    def _auto_stop_remaining(self) -> float | None:
        if self._state is not CallState.AUTO_STOP_COUNTDOWN or self._auto_stop_started_at is None:
            return None
        elapsed = self._monotonic() - self._auto_stop_started_at
        return max(0.0, self._auto_stop_countdown_seconds - elapsed)

    def _notify_call_detected_if_changed(self) -> None:
        current = self.is_call_detected()
        if current != self._last_call_detected:
            self._last_call_detected = current
            if self._on_call_detected_changed is not None:
                self._on_call_detected_changed(current)

    def snapshot(self) -> CallStatus:
        """Return an immutable snapshot of the current Call lifecycle state."""
        streams = tuple(self._call_streams.values())
        primary_app = streams[0].display_name if streams else None
        call_active = self.is_call_detected()
        should_prompt = self._state is CallState.CALL_ACTIVE and not self._prompt_dismissed
        return CallStatus(
            state=self._state,
            call_active=call_active,
            should_prompt=should_prompt,
            prompt_dismissed=self._prompt_dismissed,
            call_streams=streams,
            primary_app_name=primary_app,
            auto_stop_remaining_seconds=self._auto_stop_remaining(),
        )

    def set_recording_active(self, is_recording: bool) -> CallStatus:
        """Update whether a Quinoa Recording is currently in progress."""
        self._is_recording = is_recording
        if is_recording:
            was_call_active = self._state is CallState.CALL_ACTIVE
            self._call_was_active_during_recording = was_call_active
            if was_call_active:
                self._debounce_started_at = None
            elif self._call_streams and self._debounce_started_at is None:
                self._debounce_started_at = self._monotonic()
            elif not self._call_streams:
                self._debounce_started_at = None
            self._auto_stop_started_at = None
            self._auto_stop_triggered = False
            self._state = CallState.RECORDING
        else:
            had_debounced_call = self._call_was_active_during_recording
            self._call_was_active_during_recording = False
            self._auto_stop_started_at = None
            self._auto_stop_triggered = False
            if self._call_streams:
                if had_debounced_call or self._debounce_started_at is None:
                    # Recording stopped while a Call is still active; do not re-nag for this Call.
                    self._state = CallState.CALL_ACTIVE
                    self._prompt_dismissed = True
                else:
                    # Stream was still debouncing when Recording stopped; finish debounce normally.
                    self._state = CallState.DEBOUNCING
            else:
                self._debounce_started_at = None
                self._state = CallState.IDLE
                self._prompt_dismissed = False
        self._notify_call_detected_if_changed()
        return self.snapshot()

    def keep_recording(self) -> CallStatus:
        """Cancel an active Auto-Stop Countdown and keep the Recording running."""
        if self._state is CallState.AUTO_STOP_COUNTDOWN:
            self._auto_stop_started_at = None
            self._auto_stop_triggered = False
            self._state = CallState.RECORDING
            logger.info("Auto-Stop Countdown cancelled by user (Keep Recording)")
        self._notify_call_detected_if_changed()
        return self.snapshot()

    def resolve_meeting_link(
        self,
        meetings: Iterable[Mapping[str, Any]] | None = None,
    ) -> MeetingLink:
        """Resolve an active/imminent Meeting for zero-friction Recording start, or impromptu."""
        source = (
            meetings
            if meetings is not None
            else (self._meeting_provider() if self._meeting_provider is not None else ())
        )
        return resolve_meeting_link(
            source,
            now=self._wall_clock(),
            window_minutes=self._meeting_window_minutes,
        )

    def dismiss_prompt(self) -> CallStatus:
        """Dismiss the Hover Pill prompt for the remainder of the current Call."""
        if self._state is CallState.CALL_ACTIVE:
            self._prompt_dismissed = True
            logger.info("Call prompt dismissed for remainder of current Call")
        return self.snapshot()

    def poll(self, monitor: StreamMonitorLike | None) -> CallStatus:
        """Poll ``monitor.poll_stream_events()`` (if present) and advance timers."""
        if monitor is None:
            return self.tick()
        return self.handle_stream_events(monitor.poll_stream_events())

    def handle_stream_events(self, events: Iterable[StreamEventLike]) -> CallStatus:
        """Process PipeWire stream events and update the Call lifecycle state."""
        for event in events:
            if event.type_ == "stream_started":
                self._on_stream_started(event)
            elif event.type_ == "stream_ended":
                self._on_stream_ended(event.stream_id)
        return self.tick()

    def tick(self) -> CallStatus:
        """Advance time-dependent transitions (debounce and Auto-Stop Countdown)."""
        now = self._monotonic()
        if self._state is CallState.DEBOUNCING:
            if not self._call_streams:
                self._state = CallState.IDLE
                self._debounce_started_at = None
            elif (
                self._debounce_started_at is not None
                and (now - self._debounce_started_at) >= self._debounce_seconds
            ):
                self._state = CallState.CALL_ACTIVE
                self._debounce_started_at = None
                logger.info(
                    "Call detected (app=%s, call_streams=%d)",
                    self.snapshot().primary_app_name,
                    len(self._call_streams),
                )
        elif (
            self._state is CallState.RECORDING
            and not self._call_was_active_during_recording
            and self._call_streams
            and self._debounce_started_at is not None
            and (now - self._debounce_started_at) >= self._debounce_seconds
        ):
            self._call_was_active_during_recording = True
            self._debounce_started_at = None
            logger.info(
                "Call detected during Recording (app=%s, call_streams=%d)",
                self.snapshot().primary_app_name,
                len(self._call_streams),
            )
        elif (
            self._state is CallState.AUTO_STOP_COUNTDOWN
            and not self._auto_stop_triggered
            and self._auto_stop_started_at is not None
            and (now - self._auto_stop_started_at) >= self._auto_stop_countdown_seconds
        ):
            self._auto_stop_triggered = True
            logger.info("Auto-Stop Countdown elapsed; stopping Recording")
            if self._on_auto_stop is not None:
                self._on_auto_stop()

        self._notify_call_detected_if_changed()
        return self.snapshot()

    def _on_stream_started(self, event: StreamEventLike) -> None:
        stream = CallStream(
            stream_id=event.stream_id,
            application_name=event.application_name,
            node_name=event.node_name,
            media_name=event.media_name,
        )
        self._observed_streams[event.stream_id] = stream

        if self.is_stream_ignored(stream):
            logger.debug(
                "Ignoring mic stream %d (%s) via Call Ignore List",
                event.stream_id,
                event.application_name or event.node_name,
            )
            if event.stream_id in self._call_streams:
                self._remove_eligible_stream(event.stream_id)
            return

        self._add_eligible_stream(stream)

    def _add_eligible_stream(self, stream: CallStream) -> None:
        was_empty = not self._call_streams
        self._call_streams[stream.stream_id] = stream

        if self._state is CallState.AUTO_STOP_COUNTDOWN:
            # Non-ignored external mic stream re-opened during countdown: cancel auto-stop.
            self._auto_stop_started_at = None
            self._auto_stop_triggered = False
            self._call_was_active_during_recording = True
            self._state = CallState.RECORDING
            logger.info(
                "Call reconnected (%s); cancelled Auto-Stop Countdown",
                stream.display_name,
            )
        elif self._state is CallState.IDLE and was_empty:
            self._state = CallState.DEBOUNCING
            self._debounce_started_at = self._monotonic()
        elif (
            self._state is CallState.RECORDING
            and not self._call_was_active_during_recording
            and was_empty
        ):
            self._debounce_started_at = self._monotonic()

    def _on_stream_ended(self, stream_id: int) -> None:
        self._observed_streams.pop(stream_id, None)
        self._remove_eligible_stream(stream_id)

    def _remove_eligible_stream(self, stream_id: int) -> None:
        if stream_id not in self._call_streams:
            return
        del self._call_streams[stream_id]

        if not self._call_streams:
            self._debounce_started_at = None
            if (
                self._is_recording
                and self._state is CallState.RECORDING
                and self._call_was_active_during_recording
            ):
                self._state = CallState.AUTO_STOP_COUNTDOWN
                self._auto_stop_started_at = self._monotonic()
                self._auto_stop_triggered = False
                logger.info(
                    "Call ended during Recording; starting %.0fs Auto-Stop Countdown",
                    self._auto_stop_countdown_seconds,
                )
            elif not self._is_recording:
                self._prompt_dismissed = False
                self._state = CallState.IDLE
