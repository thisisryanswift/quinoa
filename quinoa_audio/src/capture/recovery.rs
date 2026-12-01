use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::Instant;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TrackKind {
    Mic,
    System,
}

impl TrackKind {
    pub fn as_str(self) -> &'static str {
        match self {
            TrackKind::Mic => "mic",
            TrackKind::System => "system",
        }
    }

    #[cfg(not(feature = "real-audio"))]
    pub fn parse(s: &str) -> Result<Self, String> {
        match s {
            "mic" => Ok(TrackKind::Mic),
            "system" => Ok(TrackKind::System),
            other => Err(format!(
                "Invalid track '{}': expected 'mic' or 'system'",
                other
            )),
        }
    }
}

/// Routing policy for the microphone track (ADR 0002).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum MicRoutingMode {
    /// Track PipeWire's current default source dynamically.
    FollowSystemDefault,
    /// Pin capture to an explicitly chosen microphone device ID.
    Manual(String),
}

impl MicRoutingMode {
    pub fn from_device_id(mic_device_id: Option<&str>) -> Self {
        match mic_device_id.map(str::trim).filter(|id| !id.is_empty()) {
            Some(id) => MicRoutingMode::Manual(id.to_string()),
            None => MicRoutingMode::FollowSystemDefault,
        }
    }

    pub fn is_follow_system_default(&self) -> bool {
        matches!(self, MicRoutingMode::FollowSystemDefault)
    }

    pub fn target_object(&self) -> Option<&str> {
        match self {
            MicRoutingMode::FollowSystemDefault => None,
            MicRoutingMode::Manual(id) => Some(id.as_str()),
        }
    }
}

/// Build the PipeWire stream properties for Quinoa's microphone capture stream.
///
/// Always includes explicit self-identification (`node.name`, `application.name`,
/// `application.process.id`) so PipeWire Call detection excludes Quinoa's own
/// capture stream. When `MicRoutingMode::Manual` is active, sets `target.object`
/// and `node.dont-reconnect = "true"` so WirePlumber will not silently fall back
/// to another microphone if the pinned device disappears.
#[cfg_attr(not(feature = "real-audio"), allow(dead_code))]
pub fn build_mic_stream_properties(
    routing: &MicRoutingMode,
    pid: u32,
) -> Vec<(&'static str, String)> {
    let mut props = vec![
        ("media.type", "Audio".to_string()),
        ("media.category", "Capture".to_string()),
        ("media.role", "Communication".to_string()),
        ("node.name", "quinoa-mic".to_string()),
        ("application.name", "Quinoa".to_string()),
        ("application.process.id", pid.to_string()),
    ];
    if let MicRoutingMode::Manual(id) = routing {
        props.push(("target.object", id.clone()));
        props.push(("node.dont-reconnect", "true".to_string()));
        props.push(("node.dont-fallback", "true".to_string()));
    }
    props
}

/// Build the PipeWire stream properties for Quinoa's system-audio capture stream.
///
/// Always includes explicit self-identification (`node.name`, `application.name`,
/// `application.process.id`) and `stream.capture.sink = "true"`.
#[cfg_attr(not(feature = "real-audio"), allow(dead_code))]
pub fn build_system_stream_properties(pid: u32) -> Vec<(&'static str, String)> {
    vec![
        ("media.type", "Audio".to_string()),
        ("media.category", "Capture".to_string()),
        ("media.role", "Music".to_string()),
        ("stream.capture.sink", "true".to_string()),
        ("node.name", "quinoa-sys".to_string()),
        ("application.name", "Quinoa".to_string()),
        ("application.process.id", pid.to_string()),
    ]
}

/// Restore the shared `follow_system_default` flag to match the active routing
/// mode when an attempted mic switch fails.
pub fn sync_follow_system_default(routing: &MicRoutingMode, follow_system_default: &AtomicBool) {
    follow_system_default.store(routing.is_follow_system_default(), Ordering::Release);
}

/// Lock-free counters updated by the realtime capture callback and drained on
/// each recovery tick to account for dropped buffers without silently drifting.
#[cfg_attr(not(feature = "real-audio"), allow(dead_code))]
#[derive(Debug)]
pub struct StreamCounters {
    corrupted: AtomicUsize,
    unmapped: AtomicUsize,
    misaligned: AtomicUsize,
    dropped: AtomicUsize,
    dropped_frames: AtomicUsize,
    switch_gaps: AtomicUsize,
    frames_written: AtomicUsize,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct StreamCountersSnapshot {
    pub corrupted: usize,
    pub unmapped: usize,
    pub misaligned: usize,
    pub dropped: usize,
    pub dropped_frames: usize,
    pub switch_gaps: usize,
    pub frames_written: usize,
}

impl StreamCountersSnapshot {
    pub fn has_loss(&self) -> bool {
        self.corrupted > 0
            || self.unmapped > 0
            || self.misaligned > 0
            || self.dropped > 0
            || self.dropped_frames > 0
            || self.switch_gaps > 0
    }
}

#[cfg_attr(not(feature = "real-audio"), allow(dead_code))]
impl StreamCounters {
    pub fn new() -> Self {
        Self {
            corrupted: AtomicUsize::new(0),
            unmapped: AtomicUsize::new(0),
            misaligned: AtomicUsize::new(0),
            dropped: AtomicUsize::new(0),
            dropped_frames: AtomicUsize::new(0),
            switch_gaps: AtomicUsize::new(0),
            frames_written: AtomicUsize::new(0),
        }
    }

    pub fn record_corrupted(&self, n: usize) {
        self.corrupted.fetch_add(n, Ordering::Release);
    }

    pub fn record_unmapped(&self, n: usize) {
        self.unmapped.fetch_add(n, Ordering::Release);
    }

    pub fn record_misaligned(&self, n: usize) {
        self.misaligned.fetch_add(n, Ordering::Release);
    }

    pub fn record_dropped_frames(&self, frames: usize) {
        self.dropped.fetch_add(1, Ordering::Release);
        if frames > 0 {
            self.dropped_frames.fetch_add(frames, Ordering::Release);
        }
    }

    pub fn record_switch_gap(&self, n: usize) {
        self.switch_gaps.fetch_add(n, Ordering::Release);
    }

    pub fn record_written_frames(&self, frames: usize) {
        if frames > 0 {
            self.frames_written.fetch_add(frames, Ordering::Release);
        }
    }

    pub fn take_delta(&self) -> StreamCountersSnapshot {
        StreamCountersSnapshot {
            corrupted: self.corrupted.swap(0, Ordering::Acquire),
            unmapped: self.unmapped.swap(0, Ordering::Acquire),
            misaligned: self.misaligned.swap(0, Ordering::Acquire),
            dropped: self.dropped.swap(0, Ordering::Acquire),
            dropped_frames: self.dropped_frames.swap(0, Ordering::Acquire),
            switch_gaps: self.switch_gaps.swap(0, Ordering::Acquire),
            frames_written: self.frames_written.swap(0, Ordering::Acquire),
        }
    }
}

impl Default for StreamCounters {
    fn default() -> Self {
        Self::new()
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SilenceSendError {
    #[cfg_attr(not(feature = "real-audio"), allow(dead_code))]
    Full,
    Disconnected,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct TickOutcome {
    pub reattached: bool,
    pub flushed_frames: usize,
    pub backpressure: bool,
    pub channel_disconnected: bool,
}

/// Shared production recovery and silence-padding coordinator for a single audio track.
///
/// Guarantees:
/// 1. **Ordering**: `silence_gate` is closed (`true`) immediately on disconnect and
///    is only opened (`false`) *after* all accumulated silence frames have been
///    accepted by the encoder FIFO channel. Resumed live audio can never land
///    ahead of dropout silence.
/// 2. **Backpressure safety**: If sending `WriteSilence` fails with `Full`, pending
///    silence frames are retained (never dropped) and retried on subsequent ticks.
/// 3. **Short gaps (<100ms)**: Transition callbacks timestamp disconnect/reconnect
///    directly without waiting for a 100ms timer poll.
/// 4. **Loss accounting**: Dropped-buffer frame counts from `StreamCounters` are
///    padded as silence so dual tracks stay aligned under transient load.
#[derive(Debug)]
pub struct TrackRecoveryController {
    sample_rate: u32,
    connected: bool,
    reconnecting: bool,
    last_padded_at: Option<Instant>,
    remainder_nanos: u128,
    pending_silence_frames: usize,
    silence_gate: Arc<AtomicBool>,
}

impl TrackRecoveryController {
    pub fn new(sample_rate: u32) -> Self {
        Self {
            sample_rate,
            connected: true,
            reconnecting: false,
            last_padded_at: None,
            remainder_nanos: 0,
            pending_silence_frames: 0,
            silence_gate: Arc::new(AtomicBool::new(false)),
        }
    }

    pub fn is_connected(&self) -> bool {
        self.connected
    }

    #[cfg_attr(not(feature = "real-audio"), allow(dead_code))]
    pub fn silence_gate(&self) -> Arc<AtomicBool> {
        self.silence_gate.clone()
    }

    #[cfg(test)]
    pub fn is_capture_gated(&self) -> bool {
        self.silence_gate.load(Ordering::Acquire)
    }

    #[cfg(test)]
    pub fn pending_silence_frames(&self) -> usize {
        self.pending_silence_frames
    }

    /// Record a stream disconnect at `now`. Closes `silence_gate` immediately so
    /// live audio cannot race ahead of silence padding when the stream returns.
    /// Returns `true` if the track transitioned from connected to disconnected.
    pub fn on_stream_disconnected(&mut self, now: Instant) -> bool {
        self.silence_gate.store(true, Ordering::Release);
        if !self.connected {
            self.reconnecting = false;
            return false;
        }
        self.connected = false;
        self.reconnecting = false;
        self.last_padded_at = Some(now);
        self.remainder_nanos = 0;
        true
    }

    /// Accumulate elapsed silence frames into `pending_silence_frames` without
    /// discarding previously queued frames. When paused, advances the clock
    /// without adding new frames.
    fn accumulate_silence(&mut self, now: Instant, is_paused: bool) -> usize {
        if self.connected {
            return self.pending_silence_frames;
        }
        let last = self.last_padded_at.replace(now).unwrap_or(now);
        if is_paused {
            return self.pending_silence_frames;
        }
        let elapsed_nanos = now.saturating_duration_since(last).as_nanos();
        let total = elapsed_nanos
            .saturating_mul(self.sample_rate as u128)
            .saturating_add(self.remainder_nanos);
        let frames = (total / 1_000_000_000) as usize;
        self.remainder_nanos = total % 1_000_000_000;
        self.pending_silence_frames = self.pending_silence_frames.saturating_add(frames);
        self.pending_silence_frames
    }

    fn try_flush_pending<F>(&mut self, mut send_silence: F) -> Result<usize, SilenceSendError>
    where
        F: FnMut(usize) -> Result<(), SilenceSendError>,
    {
        let frames = self.pending_silence_frames;
        if frames == 0 {
            return Ok(0);
        }
        send_silence(frames)?;
        self.pending_silence_frames = 0;
        Ok(frames)
    }

    /// Handle a stream transitioning back to `Streaming` at `now`.
    ///
    /// Flushes all pending silence frames *before* opening `silence_gate`.
    /// If `send_silence` returns `Full`, the track remains disconnected and gated
    /// with `reconnecting = true` so the next tick retries without losing frames.
    pub fn on_stream_connected<F>(
        &mut self,
        now: Instant,
        is_paused: bool,
        send_silence: F,
    ) -> Result<(bool, usize), SilenceSendError>
    where
        F: FnMut(usize) -> Result<(), SilenceSendError>,
    {
        if self.connected && self.pending_silence_frames == 0 {
            self.silence_gate.store(false, Ordering::Release);
            return Ok((false, 0));
        }
        self.reconnecting = true;
        self.accumulate_silence(now, is_paused);
        let flushed = self.try_flush_pending(send_silence)?;

        let was_disconnected = !self.connected;
        self.connected = true;
        self.reconnecting = false;
        self.last_padded_at = None;
        self.remainder_nanos = 0;
        // Open the capture gate ONLY after WriteSilence has been accepted into
        // the encoder FIFO channel.
        self.silence_gate.store(false, Ordering::Release);
        Ok((was_disconnected, flushed))
    }

    /// Periodic tick handler: absorbs dropped-buffer loss counters, pads ongoing
    /// disconnect silence, and retries any backpressured reconnect flush.
    pub fn on_tick<F>(
        &mut self,
        now: Instant,
        is_paused: bool,
        loss: StreamCountersSnapshot,
        send_silence: F,
    ) -> TickOutcome
    where
        F: FnMut(usize) -> Result<(), SilenceSendError>,
    {
        if loss.has_loss() && loss.dropped_frames > 0 && !is_paused {
            self.pending_silence_frames = self
                .pending_silence_frames
                .saturating_add(loss.dropped_frames);
        }

        if self.reconnecting {
            return match self.on_stream_connected(now, is_paused, send_silence) {
                Ok((reattached, flushed_frames)) => TickOutcome {
                    reattached,
                    flushed_frames,
                    backpressure: false,
                    channel_disconnected: false,
                },
                Err(SilenceSendError::Full) => TickOutcome {
                    backpressure: true,
                    ..Default::default()
                },
                Err(SilenceSendError::Disconnected) => TickOutcome {
                    channel_disconnected: true,
                    ..Default::default()
                },
            };
        }

        if !self.connected {
            self.accumulate_silence(now, is_paused);
        }

        match self.try_flush_pending(send_silence) {
            Ok(flushed_frames) => TickOutcome {
                flushed_frames,
                ..Default::default()
            },
            Err(SilenceSendError::Full) => TickOutcome {
                backpressure: true,
                ..Default::default()
            },
            Err(SilenceSendError::Disconnected) => TickOutcome {
                channel_disconnected: true,
                ..Default::default()
            },
        }
    }

    /// Flush any elapsed silence up to pause time before pausing.
    pub fn on_pause<F>(&mut self, now: Instant, send_silence: F) -> Result<usize, SilenceSendError>
    where
        F: FnMut(usize) -> Result<(), SilenceSendError>,
    {
        self.accumulate_silence(now, false);
        self.try_flush_pending(send_silence)
    }

    /// Advance the recovery clock across the paused interval without adding
    /// silence frames (preserving any pre-pause unflushed frames).
    pub fn on_resume(&mut self, now: Instant) {
        let _ = self.accumulate_silence(now, true);
    }

    /// Flush any remaining silence up to session stop time.
    pub fn on_stop<F>(
        &mut self,
        now: Instant,
        is_paused: bool,
        send_silence: F,
    ) -> Result<usize, SilenceSendError>
    where
        F: FnMut(usize) -> Result<(), SilenceSendError>,
    {
        self.accumulate_silence(now, is_paused);
        self.try_flush_pending(send_silence)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;
    use std::time::Duration;

    #[test]
    fn test_mic_stream_properties_follow_default_includes_self_id_and_allows_reconnect() {
        let props: HashMap<_, _> =
            build_mic_stream_properties(&MicRoutingMode::FollowSystemDefault, 4242)
                .into_iter()
                .collect();

        assert_eq!(
            props.get("node.name").map(String::as_str),
            Some("quinoa-mic")
        );
        assert_eq!(
            props.get("application.name").map(String::as_str),
            Some("Quinoa")
        );
        assert_eq!(
            props.get("application.process.id").map(String::as_str),
            Some("4242")
        );
        assert_eq!(props.get("media.type").map(String::as_str), Some("Audio"));
        assert_eq!(
            props.get("media.category").map(String::as_str),
            Some("Capture")
        );
        assert_eq!(
            props.get("media.role").map(String::as_str),
            Some("Communication")
        );
        assert!(!props.contains_key("target.object"));
        assert!(!props.contains_key("node.dont-reconnect"));
    }

    #[test]
    fn test_mic_stream_properties_manual_sets_target_and_no_fallback_policy() {
        let props: HashMap<_, _> = build_mic_stream_properties(
            &MicRoutingMode::Manual("alsa_input.usb-Blue_Yeti".to_string()),
            9999,
        )
        .into_iter()
        .collect();

        assert_eq!(
            props.get("node.name").map(String::as_str),
            Some("quinoa-mic")
        );
        assert_eq!(
            props.get("application.name").map(String::as_str),
            Some("Quinoa")
        );
        assert_eq!(
            props.get("application.process.id").map(String::as_str),
            Some("9999")
        );
        assert_eq!(
            props.get("target.object").map(String::as_str),
            Some("alsa_input.usb-Blue_Yeti")
        );
        assert_eq!(
            props.get("node.dont-reconnect").map(String::as_str),
            Some("true")
        );
        assert_eq!(
            props.get("node.dont-fallback").map(String::as_str),
            Some("true")
        );
    }

    #[test]
    fn test_system_stream_properties_includes_self_id_and_capture_sink() {
        let props: HashMap<_, _> = build_system_stream_properties(1337).into_iter().collect();

        assert_eq!(
            props.get("node.name").map(String::as_str),
            Some("quinoa-sys")
        );
        assert_eq!(
            props.get("application.name").map(String::as_str),
            Some("Quinoa")
        );
        assert_eq!(
            props.get("application.process.id").map(String::as_str),
            Some("1337")
        );
        assert_eq!(
            props.get("stream.capture.sink").map(String::as_str),
            Some("true")
        );
    }

    #[test]
    fn test_callback_ordering_silence_flushed_strictly_before_live_audio_resumes() {
        #[derive(Debug, PartialEq, Eq)]
        enum EncOp {
            Live(usize),
            Silence(usize),
        }

        let mut controller = TrackRecoveryController::new(48_000);
        let gate = controller.silence_gate();
        let mut encoder_log: Vec<EncOp> = Vec::new();
        let t0 = Instant::now();

        // Live audio flows while gate is open.
        assert!(!gate.load(Ordering::Acquire));
        encoder_log.push(EncOp::Live(480));

        // Disconnect closes the gate immediately.
        assert!(controller.on_stream_disconnected(t0));
        assert!(gate.load(Ordering::Acquire));

        // Simulated RT process callback arriving before reconnect flush is blocked.
        if !gate.load(Ordering::Acquire) {
            encoder_log.push(EncOp::Live(480));
        }
        assert_eq!(encoder_log, vec![EncOp::Live(480)]);

        // Stream reconnects 60ms later: silence is pushed BEFORE gate opens.
        let t1 = t0 + Duration::from_millis(60);
        let (reattached, flushed) = controller
            .on_stream_connected(t1, false, |frames| {
                // Gate MUST still be closed while WriteSilence is being enqueued!
                assert!(gate.load(Ordering::Acquire));
                encoder_log.push(EncOp::Silence(frames));
                Ok(())
            })
            .unwrap();
        assert!(reattached);
        assert_eq!(flushed, 2880);
        assert!(!gate.load(Ordering::Acquire));

        // Now resumed live audio flows strictly after silence.
        if !gate.load(Ordering::Acquire) {
            encoder_log.push(EncOp::Live(480));
        }

        assert_eq!(
            encoder_log,
            vec![EncOp::Live(480), EncOp::Silence(2880), EncOp::Live(480)]
        );
    }

    #[test]
    fn test_short_gap_under_100ms_is_padded_without_waiting_for_timer() {
        let mut controller = TrackRecoveryController::new(48_000);
        let t0 = Instant::now();
        let mut sent = Vec::new();

        // Disconnect and reconnect after only 25ms (well under 100ms timer interval).
        assert!(controller.on_stream_disconnected(t0));
        let (reattached, flushed) = controller
            .on_stream_connected(t0 + Duration::from_millis(25), false, |frames| {
                sent.push(frames);
                Ok(())
            })
            .unwrap();

        assert!(reattached);
        assert_eq!(flushed, 1200); // 25ms @ 48kHz
        assert_eq!(sent, vec![1200]);
        assert!(controller.is_connected());
        assert!(!controller.is_capture_gated());
    }

    #[test]
    fn test_backpressure_retains_pending_silence_and_retries_before_opening_gate() {
        let mut controller = TrackRecoveryController::new(48_000);
        let t0 = Instant::now();
        assert!(controller.on_stream_disconnected(t0));

        // Tick at +100ms hits Full queue -> 4800 frames must NOT be dropped.
        let t1 = t0 + Duration::from_millis(100);
        let outcome1 = controller.on_tick(t1, false, StreamCountersSnapshot::default(), |_| {
            Err(SilenceSendError::Full)
        });
        assert!(outcome1.backpressure);
        assert_eq!(outcome1.flushed_frames, 0);
        assert_eq!(controller.pending_silence_frames(), 4800);
        assert!(controller.is_capture_gated());

        // Stream reconnects at +150ms, still hits Full queue -> gate stays closed,
        // pending silence grows to 7200 frames (150ms).
        let t2 = t0 + Duration::from_millis(150);
        let err = controller
            .on_stream_connected(t2, false, |_| Err(SilenceSendError::Full))
            .unwrap_err();
        assert_eq!(err, SilenceSendError::Full);
        assert!(!controller.is_connected());
        assert!(controller.is_capture_gated());
        assert_eq!(controller.pending_silence_frames(), 7200);

        // Next tick at +170ms succeeds -> flushes all 8160 frames (170ms) and opens gate.
        let t3 = t0 + Duration::from_millis(170);
        let mut sent = Vec::new();
        let outcome2 = controller.on_tick(t3, false, StreamCountersSnapshot::default(), |frames| {
            sent.push(frames);
            Ok(())
        });
        assert!(outcome2.reattached);
        assert_eq!(outcome2.flushed_frames, 8160);
        assert!(!outcome2.backpressure);
        assert_eq!(sent, vec![8160]);
        assert!(controller.is_connected());
        assert!(!controller.is_capture_gated());
        assert_eq!(controller.pending_silence_frames(), 0);
    }

    #[test]
    fn test_dropped_buffer_loss_accounting_pads_silence_and_reports_has_loss() {
        let counters = StreamCounters::new();
        assert!(!counters.take_delta().has_loss());

        counters.record_dropped_frames(512);
        counters.record_dropped_frames(256);
        counters.record_switch_gap(1);
        counters.record_corrupted(1);
        counters.record_unmapped(1);
        counters.record_misaligned(1);

        let delta = counters.take_delta();
        assert!(delta.has_loss());
        assert_eq!(delta.dropped, 2);
        assert_eq!(delta.dropped_frames, 768);
        assert_eq!(delta.switch_gaps, 1);
        assert_eq!(delta.corrupted, 1);
        assert_eq!(delta.unmapped, 1);
        assert_eq!(delta.misaligned, 1);

        // Next delta is zeroed.
        assert!(!counters.take_delta().has_loss());

        // Connected track pads the 768 dropped frames as silence (with backpressure retry).
        let mut controller = TrackRecoveryController::new(48_000);
        let t0 = Instant::now();
        let bp = controller.on_tick(t0, false, delta, |_| Err(SilenceSendError::Full));
        assert!(bp.backpressure);
        assert_eq!(controller.pending_silence_frames(), 768);

        let mut sent = Vec::new();
        let ok = controller.on_tick(
            t0 + Duration::from_millis(100),
            false,
            StreamCountersSnapshot::default(),
            |frames| {
                sent.push(frames);
                Ok(())
            },
        );
        assert_eq!(ok.flushed_frames, 768);
        assert_eq!(sent, vec![768]);
        assert_eq!(controller.pending_silence_frames(), 0);
    }

    #[test]
    fn test_dual_track_alignment_across_mic_dropout_and_daemon_reconnect() {
        let mut mic = TrackRecoveryController::new(48_000);
        let mut sys = TrackRecoveryController::new(48_000);
        let mut mic_total_frames = 0usize;
        let mut sys_total_frames = 0usize;
        let t0 = Instant::now();

        // Phase 1: 100ms live on both tracks (4800 frames each).
        mic_total_frames += 4800;
        sys_total_frames += 4800;

        // Phase 2: Mic drops out for 135ms while system stays live.
        let t1 = t0 + Duration::from_millis(100);
        assert!(mic.on_stream_disconnected(t1));
        // System records 135ms of live audio (6480 frames).
        sys_total_frames += 6480;
        // Mic ticks at +100ms, then reconnects at +135ms.
        let t1_tick = t1 + Duration::from_millis(100);
        let o1 = mic.on_tick(t1_tick, false, StreamCountersSnapshot::default(), |f| {
            mic_total_frames += f;
            Ok(())
        });
        assert_eq!(o1.flushed_frames, 4800);
        let t2 = t1 + Duration::from_millis(135);
        let (reattached, flush) = mic
            .on_stream_connected(t2, false, |f| {
                mic_total_frames += f;
                Ok(())
            })
            .unwrap();
        assert!(reattached);
        assert_eq!(flush, 1680);
        assert_eq!(mic_total_frames, sys_total_frames);

        // Phase 3: PipeWire daemon crashes for 250ms -> BOTH tracks pad silence.
        assert!(mic.on_stream_disconnected(t2));
        assert!(sys.on_stream_disconnected(t2));
        for step in [100u64, 200u64] {
            let tick_at = t2 + Duration::from_millis(step);
            mic.on_tick(tick_at, false, StreamCountersSnapshot::default(), |f| {
                mic_total_frames += f;
                Ok(())
            });
            sys.on_tick(tick_at, false, StreamCountersSnapshot::default(), |f| {
                sys_total_frames += f;
                Ok(())
            });
        }
        let t3 = t2 + Duration::from_millis(250);
        mic.on_stream_connected(t3, false, |f| {
            mic_total_frames += f;
            Ok(())
        })
        .unwrap();
        sys.on_stream_connected(t3, false, |f| {
            sys_total_frames += f;
            Ok(())
        })
        .unwrap();

        // Total duration on both tracks is identical: 485ms = 23280 frames @ 48kHz.
        assert_eq!(mic_total_frames, 23_280);
        assert_eq!(sys_total_frames, 23_280);
    }

    #[test]
    fn test_pause_and_resume_preserves_pre_pause_pending_silence() {
        let mut controller = TrackRecoveryController::new(48_000);
        let t0 = Instant::now();
        assert!(controller.on_stream_disconnected(t0));

        // Pause at +50ms while queue is full -> 2400 frames retained.
        let t1 = t0 + Duration::from_millis(50);
        assert_eq!(
            controller.on_pause(t1, |_| Err(SilenceSendError::Full)),
            Err(SilenceSendError::Full)
        );
        assert_eq!(controller.pending_silence_frames(), 2400);

        // Resume at +250ms -> 200ms paused interval adds 0 frames, pre-pause 2400 kept.
        let t2 = t1 + Duration::from_millis(200);
        controller.on_resume(t2);
        assert_eq!(controller.pending_silence_frames(), 2400);

        // Reconnect at +300ms -> flushes 2400 (pre-pause) + 2400 (50ms post-resume) = 4800.
        let t3 = t2 + Duration::from_millis(50);
        let (reattached, flushed) = controller
            .on_stream_connected(t3, false, |_| Ok(()))
            .unwrap();
        assert!(reattached);
        assert_eq!(flushed, 4800);
    }

    #[test]
    fn test_sync_follow_system_default_reverts_on_switch_failure() {
        let flag = AtomicBool::new(false);
        // Active routing remained FollowSystemDefault when manual switch failed.
        sync_follow_system_default(&MicRoutingMode::FollowSystemDefault, &flag);
        assert!(flag.load(Ordering::Acquire));

        // Active routing remained Manual when switch to default failed.
        sync_follow_system_default(&MicRoutingMode::Manual("usb_mic".to_string()), &flag);
        assert!(!flag.load(Ordering::Acquire));
    }
}
