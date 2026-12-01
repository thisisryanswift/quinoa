use pyo3::prelude::*;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{channel, Receiver as StdReceiver, Sender as StdSender};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

#[cfg(feature = "real-audio")]
use std::sync::atomic::{AtomicU32, AtomicU64, AtomicU8};

use crate::capture::encoder::AudioEncoder;
#[cfg(feature = "real-audio")]
pub use crate::capture::recovery::{
    build_mic_stream_properties, build_system_stream_properties, StreamCounters,
};
pub use crate::capture::recovery::{
    sync_follow_system_default, MicRoutingMode, SilenceSendError, StreamCountersSnapshot,
    TrackKind, TrackRecoveryController,
};
#[cfg(feature = "real-audio")]
use crossbeam_channel::TrySendError;
use crossbeam_channel::{bounded, Sender as AudioSender};
use crossbeam_queue::ArrayQueue;
#[cfg(feature = "real-audio")]
use pipewire as pw;
#[cfg(feature = "real-audio")]
use pw::spa::param::format::{MediaSubtype, MediaType};
#[cfg(feature = "real-audio")]
use pw::spa::param::format_utils;
#[cfg(feature = "real-audio")]
use pw::spa::pod::Pod;

#[cfg(feature = "real-audio")]
fn try_send_silence(
    tx: &AudioSender<EncoderMessage>,
    frames: usize,
) -> Result<(), SilenceSendError> {
    match tx.try_send(EncoderMessage::WriteSilence { frames }) {
        Ok(()) => Ok(()),
        Err(TrySendError::Full(_)) => Err(SilenceSendError::Full),
        Err(TrySendError::Disconnected(_)) => Err(SilenceSendError::Disconnected),
    }
}

fn send_silence_blocking(
    tx: &AudioSender<EncoderMessage>,
    frames: usize,
) -> Result<(), SilenceSendError> {
    tx.send(EncoderMessage::WriteSilence { frames })
        .map_err(|_| SilenceSendError::Disconnected)
}

#[derive(Clone, Debug)]
#[pyclass]
pub struct AudioEvent {
    #[pyo3(get)]
    pub type_: String,
    #[pyo3(get)]
    pub mic_level: Option<f32>,
    #[pyo3(get)]
    pub system_level: Option<f32>,
    #[pyo3(get)]
    pub message: Option<String>,
    #[pyo3(get)]
    pub device_id: Option<String>,
    #[pyo3(get)]
    pub track: Option<String>,
    #[pyo3(get)]
    pub connected: Option<bool>,
}

#[allow(dead_code)]
pub enum InternalAudioEvent {
    Started,
    Stopped,
    Paused,
    Resumed,
    Error(String),
    Levels {
        mic: f32,
        system: f32,
    },
    DeviceLost(String),
    PipeWireDisconnected,
    MicSwitched(Option<String>),
    MicSwitchFailed {
        requested: String,
        fallback: Option<String>,
    },
    TrackDisconnected {
        track: TrackKind,
        device_id: Option<String>,
        reason: Option<String>,
    },
    TrackConnected {
        track: TrackKind,
        device_id: Option<String>,
    },
}

impl From<InternalAudioEvent> for AudioEvent {
    fn from(event: InternalAudioEvent) -> Self {
        match event {
            InternalAudioEvent::Started => AudioEvent {
                type_: "started".to_string(),
                mic_level: None,
                system_level: None,
                message: None,
                device_id: None,
                track: None,
                connected: None,
            },
            InternalAudioEvent::Stopped => AudioEvent {
                type_: "stopped".to_string(),
                mic_level: None,
                system_level: None,
                message: None,
                device_id: None,
                track: None,
                connected: None,
            },
            InternalAudioEvent::Paused => AudioEvent {
                type_: "paused".to_string(),
                mic_level: None,
                system_level: None,
                message: None,
                device_id: None,
                track: None,
                connected: None,
            },
            InternalAudioEvent::Resumed => AudioEvent {
                type_: "resumed".to_string(),
                mic_level: None,
                system_level: None,
                message: None,
                device_id: None,
                track: None,
                connected: None,
            },
            InternalAudioEvent::Error(msg) => AudioEvent {
                type_: "error".to_string(),
                mic_level: None,
                system_level: None,
                message: Some(msg),
                device_id: None,
                track: None,
                connected: None,
            },
            InternalAudioEvent::Levels { mic, system } => AudioEvent {
                type_: "levels".to_string(),
                mic_level: Some(mic),
                system_level: Some(system),
                message: None,
                device_id: None,
                track: None,
                connected: None,
            },
            InternalAudioEvent::DeviceLost(id) => AudioEvent {
                type_: "device_lost".to_string(),
                mic_level: None,
                system_level: None,
                message: None,
                device_id: Some(id),
                track: None,
                connected: None,
            },
            InternalAudioEvent::PipeWireDisconnected => AudioEvent {
                type_: "pipewire_disconnected".to_string(),
                mic_level: None,
                system_level: None,
                message: None,
                device_id: None,
                track: None,
                connected: None,
            },
            InternalAudioEvent::MicSwitched(id) => AudioEvent {
                type_: "mic_switched".to_string(),
                mic_level: None,
                system_level: None,
                message: None,
                device_id: id,
                track: None,
                connected: None,
            },
            InternalAudioEvent::MicSwitchFailed {
                requested,
                fallback,
            } => AudioEvent {
                type_: "mic_switch_failed".to_string(),
                mic_level: None,
                system_level: None,
                message: Some(format!(
                    "Failed to switch to {}. Fallback: {:?}",
                    requested, fallback
                )),
                device_id: fallback,
                track: None,
                connected: None,
            },
            InternalAudioEvent::TrackDisconnected {
                track,
                device_id,
                reason,
            } => AudioEvent {
                type_: "track_disconnected".to_string(),
                mic_level: None,
                system_level: None,
                message: reason,
                device_id,
                track: Some(track.as_str().to_string()),
                connected: Some(false),
            },
            InternalAudioEvent::TrackConnected { track, device_id } => AudioEvent {
                type_: "track_connected".to_string(),
                mic_level: None,
                system_level: None,
                message: None,
                device_id,
                track: Some(track.as_str().to_string()),
                connected: Some(true),
            },
        }
    }
}

#[derive(Clone, Debug)]
#[pyclass]
pub struct RecordingConfig {
    #[pyo3(get, set)]
    pub mic_device_id: Option<String>,
    #[pyo3(get, set)]
    pub system_audio: bool,
    #[pyo3(get, set)]
    pub output_dir: String,
    #[pyo3(get, set)]
    pub sample_rate: u32,
    #[pyo3(get, set)]
    pub mic_channels: u16,
    #[pyo3(get, set)]
    pub system_channels: u16,
}

#[pymethods]
impl RecordingConfig {
    #[new]
    #[pyo3(signature = (output_dir, mic_device_id=None, system_audio=false, sample_rate=None, mic_channels=None, system_channels=None))]
    fn new(
        output_dir: String,
        mic_device_id: Option<String>,
        system_audio: bool,
        sample_rate: Option<u32>,
        mic_channels: Option<u16>,
        system_channels: Option<u16>,
    ) -> Self {
        RecordingConfig {
            mic_device_id,
            system_audio,
            output_dir,
            sample_rate: sample_rate.unwrap_or(48000),
            mic_channels: mic_channels.unwrap_or(1),
            system_channels: system_channels.unwrap_or(2),
        }
    }
}

enum AudioCommand {
    Stop,
    Pause,
    Resume,
    SwitchMic(Option<String>),
    #[cfg(not(feature = "real-audio"))]
    SimulateNextMicSwitchFailure,
    #[cfg(not(feature = "real-audio"))]
    SimulateTrackDropout {
        track: TrackKind,
        reason: Option<String>,
    },
    #[cfg(not(feature = "real-audio"))]
    SimulateTrackReattach {
        track: TrackKind,
        device_id: Option<String>,
    },
    #[cfg(not(feature = "real-audio"))]
    SimulateDefaultDeviceChange {
        track: TrackKind,
        device_id: String,
    },
}

#[pyclass]
pub struct RecordingSession {
    command_tx: Option<StdSender<AudioCommand>>,
    event_rx: Option<Mutex<StdReceiver<InternalAudioEvent>>>,
    thread_handle: Option<thread::JoinHandle<Result<(), String>>>,
    pending_events: Vec<InternalAudioEvent>,
    follow_system_default: Arc<AtomicBool>,
}

impl RecordingSession {
    /// Synchronous cleanup seam used by `stop` (which releases the GIL) and by tests.
    fn shutdown_sync(&mut self) -> Option<String> {
        if let Some(tx) = self.command_tx.take() {
            let _ = tx.send(AudioCommand::Stop);
        }

        let thread_result = self.thread_handle.take().map(|handle| handle.join());

        let mut event_error: Option<String> = None;
        if let Some(rx_mutex) = self.event_rx.take() {
            let rx = rx_mutex.into_inner().unwrap_or_else(|e| e.into_inner());
            while let Ok(event) = rx.try_recv() {
                if let InternalAudioEvent::Error(msg) = event {
                    // Keep only the first error to return from stop. Do not also
                    // surface it through poll_events so callers don't get the same
                    // error twice.
                    if event_error.is_none() {
                        event_error = Some(msg);
                    }
                } else {
                    // Preserve non-error terminal/events such as Stopped so they
                    // remain pollable after stop returns.
                    self.pending_events.push(event);
                }
            }
        }

        match thread_result {
            Some(Ok(Ok(()))) => event_error,
            Some(Ok(Err(e))) => Some(e),
            Some(Err(_)) => Some("audio thread panicked".to_string()),
            None => event_error,
        }
    }
}

#[pymethods]
impl RecordingSession {
    fn stop(&mut self, py: Python<'_>) -> PyResult<()> {
        // Release the GIL while joining the audio thread so Python is not blocked.
        let err = py.allow_threads(|| self.shutdown_sync());
        match err {
            Some(msg) => Err(pyo3::exceptions::PyRuntimeError::new_err(msg)),
            None => Ok(()),
        }
    }

    fn pause(&self) -> PyResult<()> {
        if let Some(tx) = &self.command_tx {
            tx.send(AudioCommand::Pause).map_err(|e| {
                pyo3::exceptions::PyRuntimeError::new_err(format!(
                    "Failed to send pause command: {}",
                    e
                ))
            })?;
        }
        Ok(())
    }

    fn resume(&self) -> PyResult<()> {
        if let Some(tx) = &self.command_tx {
            tx.send(AudioCommand::Resume).map_err(|e| {
                pyo3::exceptions::PyRuntimeError::new_err(format!(
                    "Failed to send resume command: {}",
                    e
                ))
            })?;
        }
        Ok(())
    }

    fn poll_events(&mut self) -> PyResult<Vec<AudioEvent>> {
        let mut events: Vec<AudioEvent> = self
            .pending_events
            .drain(..)
            .map(AudioEvent::from)
            .collect();
        if let Some(rx_mutex) = &self.event_rx {
            if let Ok(rx) = rx_mutex.lock() {
                while let Ok(internal_event) = rx.try_recv() {
                    events.push(AudioEvent::from(internal_event));
                }
            }
        }
        Ok(events)
    }

    #[pyo3(signature = (new_device_id=None))]
    fn switch_mic(&self, new_device_id: Option<String>) -> PyResult<()> {
        let mode = MicRoutingMode::from_device_id(new_device_id.as_deref());
        if let Some(tx) = &self.command_tx {
            tx.send(AudioCommand::SwitchMic(
                mode.target_object().map(str::to_string),
            ))
            .map_err(|e| {
                pyo3::exceptions::PyRuntimeError::new_err(format!(
                    "Failed to send switch_mic command: {}",
                    e
                ))
            })?;
            self.follow_system_default
                .store(mode.is_follow_system_default(), Ordering::Release);
        }
        Ok(())
    }

    fn is_follow_system_default(&self) -> bool {
        self.follow_system_default.load(Ordering::Acquire)
    }

    #[cfg(not(feature = "real-audio"))]
    fn simulate_next_mic_switch_failure(&self) -> PyResult<()> {
        if let Some(tx) = &self.command_tx {
            tx.send(AudioCommand::SimulateNextMicSwitchFailure)
                .map_err(|e| {
                    pyo3::exceptions::PyRuntimeError::new_err(format!(
                        "Failed to send simulate_next_mic_switch_failure command: {}",
                        e
                    ))
                })?;
        }
        Ok(())
    }

    #[cfg(not(feature = "real-audio"))]
    #[pyo3(signature = (track, reason=None))]
    fn simulate_track_dropout(&self, track: String, reason: Option<String>) -> PyResult<()> {
        let track = TrackKind::parse(&track).map_err(pyo3::exceptions::PyValueError::new_err)?;
        if let Some(tx) = &self.command_tx {
            tx.send(AudioCommand::SimulateTrackDropout { track, reason })
                .map_err(|e| {
                    pyo3::exceptions::PyRuntimeError::new_err(format!(
                        "Failed to send simulate_track_dropout command: {}",
                        e
                    ))
                })?;
        }
        Ok(())
    }

    #[cfg(not(feature = "real-audio"))]
    #[pyo3(signature = (track, device_id=None))]
    fn simulate_track_reattach(&self, track: String, device_id: Option<String>) -> PyResult<()> {
        let track = TrackKind::parse(&track).map_err(pyo3::exceptions::PyValueError::new_err)?;
        if let Some(tx) = &self.command_tx {
            tx.send(AudioCommand::SimulateTrackReattach { track, device_id })
                .map_err(|e| {
                    pyo3::exceptions::PyRuntimeError::new_err(format!(
                        "Failed to send simulate_track_reattach command: {}",
                        e
                    ))
                })?;
        }
        Ok(())
    }

    #[cfg(not(feature = "real-audio"))]
    fn simulate_default_device_change(&self, track: String, new_device_id: String) -> PyResult<()> {
        let track = TrackKind::parse(&track).map_err(pyo3::exceptions::PyValueError::new_err)?;
        if let Some(tx) = &self.command_tx {
            tx.send(AudioCommand::SimulateDefaultDeviceChange {
                track,
                device_id: new_device_id,
            })
            .map_err(|e| {
                pyo3::exceptions::PyRuntimeError::new_err(format!(
                    "Failed to send simulate_default_device_change command: {}",
                    e
                ))
            })?;
        }
        Ok(())
    }
}

impl Drop for RecordingSession {
    fn drop(&mut self) {
        // Do not synchronously join while Python may hold the GIL. Move the
        // remaining resources into a short-lived finalizer thread that sends the
        // stop signal and joins the audio thread. The recording is never
        // detached without a stop signal.
        let command_tx = self.command_tx.take();
        let thread_handle = self.thread_handle.take();
        let event_rx = self.event_rx.take();
        if command_tx.is_some() || thread_handle.is_some() {
            std::thread::spawn(move || {
                if let Some(tx) = command_tx {
                    let _ = tx.send(AudioCommand::Stop);
                }
                if let Some(handle) = thread_handle {
                    let _ = handle.join();
                }
                drop(event_rx);
            });
        }
    }
}

#[cfg(not(feature = "real-audio"))]
fn run_mock_audio_thread(
    config: RecordingConfig,
    command_rx: StdReceiver<AudioCommand>,
    event_tx: StdSender<InternalAudioEvent>,
    follow_system_default: Arc<AtomicBool>,
) -> Result<(), String> {
    let output_dir = PathBuf::from(&config.output_dir);
    if !output_dir.exists() {
        std::fs::create_dir_all(&output_dir)
            .map_err(|e| format!("Failed to create output dir: {:?}", e))?;
    }

    let mic_worker = EncoderWorker::new(output_dir.join("microphone.wav"));
    let sys_worker = if config.system_audio {
        Some(EncoderWorker::new(output_dir.join("system.wav")))
    } else {
        None
    };

    let mic_ack = Arc::new(AtomicBool::new(false));
    mic_worker
        .tx
        .send(EncoderMessage::Init {
            sample_rate: config.sample_rate,
            channels: config.mic_channels,
            format_accepted: mic_ack,
        })
        .map_err(|e| format!("Failed to initialize mock mic encoder: {}", e))?;

    if let Some(ref sys) = sys_worker {
        let sys_ack = Arc::new(AtomicBool::new(false));
        sys.tx
            .send(EncoderMessage::Init {
                sample_rate: config.sample_rate,
                channels: config.system_channels,
                format_accepted: sys_ack,
            })
            .map_err(|e| format!("Failed to initialize mock system encoder: {}", e))?;
    }

    let mut mic_routing = MicRoutingMode::from_device_id(config.mic_device_id.as_deref());
    follow_system_default.store(mic_routing.is_follow_system_default(), Ordering::Release);

    let mut active_mic_device = match &mic_routing {
        MicRoutingMode::FollowSystemDefault => "mock_mic_1".to_string(),
        MicRoutingMode::Manual(id) => id.clone(),
    };
    let mut active_sys_device = "mock_speaker_1.monitor".to_string();

    let mut mic_recovery = TrackRecoveryController::new(config.sample_rate);
    let mut sys_recovery = TrackRecoveryController::new(config.sample_rate);
    let mut fail_next_mic_switch = false;

    let _ = event_tx.send(InternalAudioEvent::Started);
    let _ = event_tx.send(InternalAudioEvent::TrackConnected {
        track: TrackKind::Mic,
        device_id: Some(active_mic_device.clone()),
    });
    if sys_worker.is_some() {
        let _ = event_tx.send(InternalAudioEvent::TrackConnected {
            track: TrackKind::System,
            device_id: Some(active_sys_device.clone()),
        });
    }

    let mut is_paused = false;
    let tick_duration = Duration::from_millis(50);
    let mut last_tick = Instant::now();
    let mut mic_connected_rem_nanos: u128 = 0;
    let mut sys_connected_rem_nanos: u128 = 0;

    let write_connected_frames = |worker: &EncoderWorker,
                                  elapsed_nanos: u128,
                                  rem_nanos: &mut u128,
                                  sample_rate: u32,
                                  channels: u16,
                                  amplitude: i16|
     -> Result<(), String> {
        let total = elapsed_nanos
            .saturating_mul(sample_rate as u128)
            .saturating_add(*rem_nanos);
        let frames = (total / 1_000_000_000) as usize;
        *rem_nanos = total % 1_000_000_000;
        if frames == 0 {
            return Ok(());
        }
        let samples = vec![amplitude; frames * (channels as usize)];
        worker
            .tx
            .send(EncoderMessage::Write(samples))
            .map_err(|e| format!("Failed to write mock audio frames: {}", e))
    };

    let flush_connected_up_to = |now: Instant,
                                 last_tick: &mut Instant,
                                 is_paused: bool,
                                 mic_recovery: &TrackRecoveryController,
                                 sys_recovery: &TrackRecoveryController,
                                 mic_rem: &mut u128,
                                 sys_rem: &mut u128|
     -> Result<(), String> {
        let elapsed_nanos = now.saturating_duration_since(*last_tick).as_nanos();
        *last_tick = now;
        if is_paused || elapsed_nanos == 0 {
            return Ok(());
        }
        if mic_recovery.is_connected() {
            write_connected_frames(
                &mic_worker,
                elapsed_nanos,
                mic_rem,
                config.sample_rate,
                config.mic_channels,
                1200,
            )?;
        }
        if let Some(ref sys) = sys_worker {
            if sys_recovery.is_connected() {
                write_connected_frames(
                    sys,
                    elapsed_nanos,
                    sys_rem,
                    config.sample_rate,
                    config.system_channels,
                    2400,
                )?;
            }
        }
        Ok(())
    };

    let loop_result: Result<(), String> = loop {
        match command_rx.recv_timeout(tick_duration) {
            Ok(AudioCommand::Stop) | Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => {
                // Flush any connected frames and pending silence up to stop time so
                // WAV duration matches wall clock on both tracks.
                let now = Instant::now();
                let _ = flush_connected_up_to(
                    now,
                    &mut last_tick,
                    is_paused,
                    &mic_recovery,
                    &sys_recovery,
                    &mut mic_connected_rem_nanos,
                    &mut sys_connected_rem_nanos,
                );
                let _ = mic_recovery
                    .on_stop(now, is_paused, |f| send_silence_blocking(&mic_worker.tx, f));
                if let Some(ref sys) = sys_worker {
                    let _ =
                        sys_recovery.on_stop(now, is_paused, |f| send_silence_blocking(&sys.tx, f));
                }
                break Ok(());
            }
            Ok(AudioCommand::Pause) => {
                let now = Instant::now();
                if let Err(e) = flush_connected_up_to(
                    now,
                    &mut last_tick,
                    is_paused,
                    &mic_recovery,
                    &sys_recovery,
                    &mut mic_connected_rem_nanos,
                    &mut sys_connected_rem_nanos,
                ) {
                    break Err(e);
                }
                let _ = mic_recovery.on_pause(now, |f| send_silence_blocking(&mic_worker.tx, f));
                if let Some(ref sys) = sys_worker {
                    let _ = sys_recovery.on_pause(now, |f| send_silence_blocking(&sys.tx, f));
                }
                is_paused = true;
                let _ = event_tx.send(InternalAudioEvent::Paused);
            }
            Ok(AudioCommand::Resume) => {
                let now = Instant::now();
                mic_recovery.on_resume(now);
                sys_recovery.on_resume(now);
                is_paused = false;
                last_tick = now;
                let _ = event_tx.send(InternalAudioEvent::Resumed);
            }
            Ok(AudioCommand::SimulateNextMicSwitchFailure) => {
                fail_next_mic_switch = true;
            }
            Ok(AudioCommand::SwitchMic(new_id)) => {
                if fail_next_mic_switch {
                    fail_next_mic_switch = false;
                    sync_follow_system_default(&mic_routing, &follow_system_default);
                    let _ = event_tx.send(InternalAudioEvent::MicSwitchFailed {
                        requested: new_id.unwrap_or_else(|| "default".to_string()),
                        fallback: mic_routing.target_object().map(str::to_string),
                    });
                } else {
                    mic_routing = MicRoutingMode::from_device_id(new_id.as_deref());
                    sync_follow_system_default(&mic_routing, &follow_system_default);
                    active_mic_device = match &mic_routing {
                        MicRoutingMode::FollowSystemDefault => "mock_mic_1".to_string(),
                        MicRoutingMode::Manual(id) => id.clone(),
                    };
                    let _ = event_tx.send(InternalAudioEvent::MicSwitched(
                        mic_routing.target_object().map(str::to_string),
                    ));
                }
            }
            Ok(AudioCommand::SimulateTrackDropout { track, reason }) => {
                let now = Instant::now();
                if let Err(e) = flush_connected_up_to(
                    now,
                    &mut last_tick,
                    is_paused,
                    &mic_recovery,
                    &sys_recovery,
                    &mut mic_connected_rem_nanos,
                    &mut sys_connected_rem_nanos,
                ) {
                    break Err(e);
                }
                match track {
                    TrackKind::Mic => {
                        if mic_recovery.on_stream_disconnected(now) {
                            let _ = event_tx.send(InternalAudioEvent::TrackDisconnected {
                                track: TrackKind::Mic,
                                device_id: Some(active_mic_device.clone()),
                                reason,
                            });
                        }
                    }
                    TrackKind::System => {
                        if sys_worker.is_some() && sys_recovery.on_stream_disconnected(now) {
                            let _ = event_tx.send(InternalAudioEvent::TrackDisconnected {
                                track: TrackKind::System,
                                device_id: Some(active_sys_device.clone()),
                                reason,
                            });
                        }
                    }
                }
            }
            Ok(AudioCommand::SimulateTrackReattach { track, device_id }) => {
                let now = Instant::now();
                if let Err(e) = flush_connected_up_to(
                    now,
                    &mut last_tick,
                    is_paused,
                    &mic_recovery,
                    &sys_recovery,
                    &mut mic_connected_rem_nanos,
                    &mut sys_connected_rem_nanos,
                ) {
                    break Err(e);
                }
                match track {
                    TrackKind::Mic => {
                        if let Some(id) = device_id {
                            if mic_routing.is_follow_system_default() {
                                active_mic_device = id;
                            }
                        }
                        match mic_recovery.on_stream_connected(now, is_paused, |f| {
                            send_silence_blocking(&mic_worker.tx, f)
                        }) {
                            Ok((true, _)) => {
                                let _ = event_tx.send(InternalAudioEvent::TrackConnected {
                                    track: TrackKind::Mic,
                                    device_id: Some(active_mic_device.clone()),
                                });
                            }
                            Ok((false, _)) => {}
                            Err(_) => {
                                break Err("Failed to flush mic silence".to_string());
                            }
                        }
                    }
                    TrackKind::System => {
                        if let Some(ref sys) = sys_worker {
                            if let Some(id) = device_id {
                                active_sys_device = id;
                            }
                            match sys_recovery.on_stream_connected(now, is_paused, |f| {
                                send_silence_blocking(&sys.tx, f)
                            }) {
                                Ok((true, _)) => {
                                    let _ = event_tx.send(InternalAudioEvent::TrackConnected {
                                        track: TrackKind::System,
                                        device_id: Some(active_sys_device.clone()),
                                    });
                                }
                                Ok((false, _)) => {}
                                Err(_) => {
                                    break Err("Failed to flush system silence".to_string());
                                }
                            }
                        }
                    }
                }
            }
            Ok(AudioCommand::SimulateDefaultDeviceChange { track, device_id }) => match track {
                TrackKind::Mic => {
                    if mic_routing.is_follow_system_default() {
                        active_mic_device = device_id.clone();
                        let _ = event_tx.send(InternalAudioEvent::TrackConnected {
                            track: TrackKind::Mic,
                            device_id: Some(device_id),
                        });
                    }
                }
                TrackKind::System => {
                    if sys_worker.is_some() {
                        active_sys_device = device_id.clone();
                        let _ = event_tx.send(InternalAudioEvent::TrackConnected {
                            track: TrackKind::System,
                            device_id: Some(device_id),
                        });
                    }
                }
            },
            Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
                let now = Instant::now();
                if let Err(e) = flush_connected_up_to(
                    now,
                    &mut last_tick,
                    is_paused,
                    &mic_recovery,
                    &sys_recovery,
                    &mut mic_connected_rem_nanos,
                    &mut sys_connected_rem_nanos,
                ) {
                    break Err(e);
                }

                let mic_tick =
                    mic_recovery.on_tick(now, is_paused, StreamCountersSnapshot::default(), |f| {
                        send_silence_blocking(&mic_worker.tx, f)
                    });
                if mic_tick.channel_disconnected {
                    break Err("Failed to pad mic silence".to_string());
                }

                if let Some(ref sys) = sys_worker {
                    let sys_tick = sys_recovery.on_tick(
                        now,
                        is_paused,
                        StreamCountersSnapshot::default(),
                        |f| send_silence_blocking(&sys.tx, f),
                    );
                    if sys_tick.channel_disconnected {
                        break Err("Failed to pad system silence".to_string());
                    }
                }

                let mic_level = if !is_paused && mic_recovery.is_connected() {
                    0.5
                } else {
                    0.0
                };
                let sys_level = if !is_paused && sys_worker.is_some() && sys_recovery.is_connected()
                {
                    0.2
                } else {
                    0.0
                };
                let _ = event_tx.send(InternalAudioEvent::Levels {
                    mic: mic_level,
                    system: sys_level,
                });
            }
        }
    };

    let mic_finalize = mic_worker.finalize();
    let sys_finalize = sys_worker.map(|w| w.finalize());

    let mut finalize_err: Option<String> = None;
    if let Err(e) = mic_finalize {
        finalize_err = Some(e);
    }
    if let Some(Err(e)) = sys_finalize {
        finalize_err = match finalize_err {
            Some(existing) => Some(format!("{}; system: {}", existing, e)),
            None => Some(e),
        };
    }

    match (loop_result, finalize_err) {
        (Ok(()), None) => Ok(()),
        (Ok(()), Some(e)) => Err(e),
        (Err(e), None) => Err(e),
        (Err(e), Some(fe)) => Err(format!("{}; finalize error: {}", e, fe)),
    }
}

pub fn start_recording_impl(config: RecordingConfig) -> PyResult<RecordingSession> {
    let (command_tx, command_rx) = channel();
    let (event_tx, event_rx) = channel();

    let follow_system_default = Arc::new(AtomicBool::new(
        MicRoutingMode::from_device_id(config.mic_device_id.as_deref()).is_follow_system_default(),
    ));
    let follow_for_thread = follow_system_default.clone();
    let config_clone = config.clone();

    let handle = thread::spawn(move || {
        #[cfg(feature = "real-audio")]
        {
            match run_audio_thread(
                config_clone,
                command_rx,
                event_tx.clone(),
                follow_for_thread,
            ) {
                Ok(()) => {
                    let _ = event_tx.send(InternalAudioEvent::Stopped);
                    Ok(())
                }
                Err(e) => {
                    let _ = event_tx.send(InternalAudioEvent::Error(e.clone()));
                    Err(e)
                }
            }
        }
        #[cfg(not(feature = "real-audio"))]
        {
            match run_mock_audio_thread(
                config_clone,
                command_rx,
                event_tx.clone(),
                follow_for_thread,
            ) {
                Ok(()) => {
                    let _ = event_tx.send(InternalAudioEvent::Stopped);
                    Ok(())
                }
                Err(e) => {
                    let _ = event_tx.send(InternalAudioEvent::Error(e.clone()));
                    Err(e)
                }
            }
        }
    });

    Ok(RecordingSession {
        command_tx: Some(command_tx),
        event_rx: Some(Mutex::new(event_rx)),
        thread_handle: Some(handle),
        pending_events: Vec::new(),
        follow_system_default,
    })
}

#[cfg(feature = "real-audio")]
struct SharedLevels {
    mic_level: AtomicU32,
    system_level: AtomicU32,
    mic: StreamCounters,
    sys: StreamCounters,
}

#[cfg(feature = "real-audio")]
impl SharedLevels {
    fn counters(&self, is_mic: bool) -> &StreamCounters {
        if is_mic {
            &self.mic
        } else {
            &self.sys
        }
    }
}

enum EncoderMessage {
    Init {
        sample_rate: u32,
        channels: u16,
        format_accepted: Arc<AtomicBool>,
    },
    Write(Vec<i16>),
    WriteSilence {
        frames: usize,
    },
}

#[cfg(feature = "real-audio")]
struct EncoderWorkerHandle {
    tx: AudioSender<EncoderMessage>,
    pool: Arc<ArrayQueue<Vec<i16>>>,
    failed: Arc<AtomicBool>,
    error_message: Arc<Mutex<Option<String>>>,
}

#[cfg(feature = "real-audio")]
impl Clone for EncoderWorkerHandle {
    fn clone(&self) -> Self {
        Self {
            tx: self.tx.clone(),
            pool: self.pool.clone(),
            failed: self.failed.clone(),
            error_message: self.error_message.clone(),
        }
    }
}

struct EncoderWorker {
    tx: AudioSender<EncoderMessage>,
    #[cfg(feature = "real-audio")]
    pool: Arc<ArrayQueue<Vec<i16>>>,
    #[cfg(feature = "real-audio")]
    failed: Arc<AtomicBool>,
    error_message: Arc<Mutex<Option<String>>>,
    handle: thread::JoinHandle<()>,
}

impl EncoderWorker {
    const POOL_SIZE: usize = 8;
    // Large enough for typical PipeWire buffers (64 KB / 4 bytes per F32LE sample).
    const MAX_SAMPLES: usize = 65536;

    fn new(output_path: PathBuf) -> Self {
        let (tx, rx) = bounded::<EncoderMessage>(Self::POOL_SIZE);
        let pool: Arc<ArrayQueue<Vec<i16>>> = Arc::new(ArrayQueue::new(Self::POOL_SIZE));
        for _ in 0..Self::POOL_SIZE {
            let _ = pool.push(Vec::with_capacity(Self::MAX_SAMPLES));
        }
        let pool_for_thread = pool.clone();
        let current_format: Arc<Mutex<Option<(u32, u16)>>> = Arc::new(Mutex::new(None));
        let current_format_for_thread = current_format.clone();
        let failed: Arc<AtomicBool> = Arc::new(AtomicBool::new(false));
        let failed_for_thread = failed.clone();
        let error_message: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));
        let error_message_for_thread = error_message.clone();

        let handle = thread::spawn(move || {
            let mut encoder: Option<AudioEncoder> = None;
            let mut result: Result<(), String> = Ok(());
            while let Ok(msg) = rx.recv() {
                match msg {
                    EncoderMessage::Init {
                        sample_rate,
                        channels,
                        format_accepted,
                    } => {
                        // The format_accepted flag is only set to true after the
                        // worker has actually accepted (and, if needed, created)
                        // the encoder for this format. This prevents events such
                        // as MicSwitched from being emitted when an Init message
                        // is merely queued.
                        match current_format_for_thread.lock() {
                            Ok(mut fmt) => {
                                if let Some((old_rate, old_ch)) = *fmt {
                                    if old_rate != sample_rate || old_ch != channels {
                                        result = Err(format!(
                                            "Audio format changed from {} Hz/{} ch to {} Hz/{} ch; cannot append to same WAV",
                                            old_rate, old_ch, sample_rate, channels
                                        ));
                                        break;
                                    }
                                }
                                *fmt = Some((sample_rate, channels));
                            }
                            Err(_) => {
                                result = Err("encoder format mutex poisoned".to_string());
                                break;
                            }
                        }
                        if encoder.is_none() {
                            match AudioEncoder::new(&output_path, sample_rate, channels) {
                                Ok(enc) => encoder = Some(enc),
                                Err(e) => {
                                    result = Err(format!("Encoder init failed: {}", e));
                                    break;
                                }
                            }
                        }
                        format_accepted.store(true, Ordering::Release);
                    }
                    EncoderMessage::Write(mut samples) => {
                        if let Some(enc) = encoder.as_ref() {
                            if let Err(e) = enc.write_i16(&samples) {
                                result = Err(format!("Encoder write failed: {}", e));
                                break;
                            }
                        }
                        samples.clear();
                        let _ = pool_for_thread.push(samples);
                    }
                    EncoderMessage::WriteSilence { frames } => {
                        if let Some(enc) = encoder.as_ref() {
                            if let Err(e) = enc.write_silence_frames(frames) {
                                result = Err(format!("Encoder silence write failed: {}", e));
                                break;
                            }
                        }
                    }
                }
            }
            if let Some(enc) = encoder {
                if let Err(e) = enc.finalize() {
                    if result.is_ok() {
                        result = Err(format!("Encoder finalize failed: {}", e));
                    }
                }
            }
            if let Err(e) = result {
                failed_for_thread.store(true, Ordering::Release);
                if let Ok(mut msg) = error_message_for_thread.lock() {
                    *msg = Some(e);
                }
            }
        });

        Self {
            tx,
            #[cfg(feature = "real-audio")]
            pool,
            #[cfg(feature = "real-audio")]
            failed,
            error_message,
            handle,
        }
    }

    #[cfg(feature = "real-audio")]
    fn handle(&self) -> EncoderWorkerHandle {
        EncoderWorkerHandle {
            tx: self.tx.clone(),
            pool: self.pool.clone(),
            failed: self.failed.clone(),
            error_message: self.error_message.clone(),
        }
    }

    fn finalize(self) -> Result<(), String> {
        // Drop the sender so the worker's recv returns and it can finalize the WAV file.
        drop(self.tx);
        let join_result = self.handle.join();
        let worker_error = self.error_message.lock().ok().and_then(|m| m.clone());
        match (join_result, worker_error) {
            (Ok(()), None) => Ok(()),
            (Ok(()), Some(msg)) => Err(msg),
            (Err(e), err) => {
                let panic_msg = if let Some(s) = e.downcast_ref::<String>() {
                    s.clone()
                } else if let Some(s) = e.downcast_ref::<&str>() {
                    (*s).to_string()
                } else {
                    "encoder thread panicked".to_string()
                };
                Err(err.unwrap_or(panic_msg))
            }
        }
    }
}

#[cfg(feature = "real-audio")]
const STREAM_STATE_CONNECTING: u8 = 0;
#[cfg(feature = "real-audio")]
const STREAM_STATE_STREAMING: u8 = 1;
#[cfg(feature = "real-audio")]
const STREAM_STATE_DISCONNECTED: u8 = 2;
#[cfg(feature = "real-audio")]
const STREAM_STATE_ERROR: u8 = 3;

#[cfg(feature = "real-audio")]
struct StreamUserData {
    format: pw::spa::param::audio::AudioInfoRaw,
    encoder_tx: Option<AudioSender<EncoderMessage>>,
    encoder_initialized: AtomicBool,
    negotiated: Arc<AtomicU64>,
    active: Arc<AtomicBool>,
    ready: Arc<AtomicBool>,
    format_error: Arc<AtomicBool>,
    format_accepted: Arc<AtomicBool>,
    stream_state: Arc<AtomicU8>,
    expected_format: (u32, u16),
    buffer_pool: Arc<ArrayQueue<Vec<i16>>>,
    failed: Arc<AtomicBool>,
    levels: Arc<SharedLevels>,
    is_mic: bool,
    is_paused: Arc<AtomicBool>,
    silence_gate: Arc<AtomicBool>,
    recovery: Arc<Mutex<TrackRecoveryController>>,
    event_tx: Option<StdSender<InternalAudioEvent>>,
    device_id: Option<String>,
}

#[cfg(feature = "real-audio")]
impl Default for StreamUserData {
    fn default() -> Self {
        Self {
            format: Default::default(),
            encoder_tx: None,
            encoder_initialized: AtomicBool::new(false),
            negotiated: Arc::new(AtomicU64::new(0)),
            active: Arc::new(AtomicBool::new(false)),
            ready: Arc::new(AtomicBool::new(false)),
            format_error: Arc::new(AtomicBool::new(false)),
            format_accepted: Arc::new(AtomicBool::new(false)),
            stream_state: Arc::new(AtomicU8::new(STREAM_STATE_CONNECTING)),
            expected_format: (0, 0),
            buffer_pool: Arc::new(ArrayQueue::new(EncoderWorker::POOL_SIZE)),
            failed: Arc::new(AtomicBool::new(false)),
            levels: Arc::new(SharedLevels {
                mic_level: AtomicU32::new(0),
                system_level: AtomicU32::new(0),
                mic: StreamCounters::new(),
                sys: StreamCounters::new(),
            }),
            is_mic: false,
            is_paused: Arc::new(AtomicBool::new(false)),
            silence_gate: Arc::new(AtomicBool::new(false)),
            recovery: Arc::new(Mutex::new(TrackRecoveryController::new(48_000))),
            event_tx: None,
            device_id: None,
        }
    }
}

#[cfg(feature = "real-audio")]
fn pack_format(rate: u32, channels: u16) -> u64 {
    ((rate as u64) << 16) | (channels as u64)
}

#[cfg(feature = "real-audio")]
fn unpack_format(packed: u64) -> (u32, u16) {
    let rate = (packed >> 16) as u32;
    let channels = (packed & 0xFFFF) as u16;
    (rate, channels)
}

#[cfg(feature = "real-audio")]
#[allow(dead_code)]
struct AudioStream {
    stream: pw::stream::StreamRc,
    listener: pw::stream::StreamListener<StreamUserData>,
    active: Arc<AtomicBool>,
    ready: Arc<AtomicBool>,
    negotiated: Arc<AtomicU64>,
    format_error: Arc<AtomicBool>,
    format_accepted: Arc<AtomicBool>,
    stream_state: Arc<AtomicU8>,
}

#[cfg(feature = "real-audio")]
#[allow(clippy::too_many_arguments)]
fn create_stream(
    core: pw::core::CoreRc,
    name: &str,
    properties: pw::properties::PropertiesBox,
    worker: &EncoderWorkerHandle,
    levels: Arc<SharedLevels>,
    is_mic: bool,
    is_paused: Arc<AtomicBool>,
    expected_format: (u32, u16),
    recovery: Arc<Mutex<TrackRecoveryController>>,
    event_tx: StdSender<InternalAudioEvent>,
    device_id: Option<String>,
) -> Result<AudioStream, String> {
    use std::mem;

    let stream = pw::stream::StreamRc::new(core, name, properties)
        .map_err(|e| format!("Failed to create stream '{}': {:?}", name, e))?;

    let active = Arc::new(AtomicBool::new(false));
    let ready = Arc::new(AtomicBool::new(false));
    let negotiated = Arc::new(AtomicU64::new(0));
    let format_error = Arc::new(AtomicBool::new(false));
    let format_accepted = Arc::new(AtomicBool::new(false));
    let stream_state = Arc::new(AtomicU8::new(STREAM_STATE_CONNECTING));
    let silence_gate = recovery
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .silence_gate();

    let user_data = StreamUserData {
        format: Default::default(),
        encoder_tx: Some(worker.tx.clone()),
        encoder_initialized: AtomicBool::new(false),
        negotiated: negotiated.clone(),
        active: active.clone(),
        ready: ready.clone(),
        format_error: format_error.clone(),
        format_accepted: format_accepted.clone(),
        stream_state: stream_state.clone(),
        expected_format,
        buffer_pool: worker.pool.clone(),
        failed: worker.failed.clone(),
        levels,
        is_mic,
        is_paused,
        silence_gate,
        recovery,
        event_tx: Some(event_tx),
        device_id,
    };

    let listener = stream
        .add_local_listener_with_user_data(user_data)
        .state_changed(|_, user_data, old, new| {
            let now = Instant::now();
            let paused = user_data.is_paused.load(Ordering::Acquire);
            let is_live = user_data.ready.load(Ordering::Acquire);
            let track = if user_data.is_mic {
                TrackKind::Mic
            } else {
                TrackKind::System
            };

            match new {
                pw::stream::StreamState::Streaming => {
                    user_data
                        .stream_state
                        .store(STREAM_STATE_STREAMING, Ordering::Release);
                    if is_live {
                        if let Some(ref tx) = user_data.encoder_tx {
                            let mut rec =
                                user_data.recovery.lock().unwrap_or_else(|e| e.into_inner());
                            match rec.on_stream_connected(now, paused, |frames| {
                                try_send_silence(tx, frames)
                            }) {
                                Ok((true, _)) => {
                                    if let Some(ref ev_tx) = user_data.event_tx {
                                        let _ = ev_tx.send(InternalAudioEvent::TrackConnected {
                                            track,
                                            device_id: user_data.device_id.clone(),
                                        });
                                    }
                                }
                                Ok((false, _)) | Err(SilenceSendError::Full) => {}
                                Err(SilenceSendError::Disconnected) => {
                                    user_data.failed.store(true, Ordering::Release);
                                }
                            }
                        }
                    }
                }
                pw::stream::StreamState::Error(msg) => {
                    user_data
                        .stream_state
                        .store(STREAM_STATE_ERROR, Ordering::Release);
                    if is_live {
                        let mut rec = user_data.recovery.lock().unwrap_or_else(|e| e.into_inner());
                        if rec.on_stream_disconnected(now) {
                            if let Some(ref ev_tx) = user_data.event_tx {
                                let _ = ev_tx.send(InternalAudioEvent::TrackDisconnected {
                                    track,
                                    device_id: user_data.device_id.clone(),
                                    reason: Some(msg.to_string()),
                                });
                            }
                        }
                    }
                }
                pw::stream::StreamState::Unconnected
                | pw::stream::StreamState::Paused
                | pw::stream::StreamState::Connecting => {
                    if matches!(old, pw::stream::StreamState::Streaming) {
                        user_data
                            .stream_state
                            .store(STREAM_STATE_DISCONNECTED, Ordering::Release);
                        if is_live {
                            let mut rec =
                                user_data.recovery.lock().unwrap_or_else(|e| e.into_inner());
                            if rec.on_stream_disconnected(now) {
                                let reason = if user_data.is_mic {
                                    "microphone stream disconnected"
                                } else {
                                    "system audio stream disconnected"
                                };
                                if let Some(ref ev_tx) = user_data.event_tx {
                                    let _ = ev_tx.send(InternalAudioEvent::TrackDisconnected {
                                        track,
                                        device_id: user_data.device_id.clone(),
                                        reason: Some(reason.to_string()),
                                    });
                                }
                            }
                        }
                    }
                }
            }
        })
        .param_changed(|_, user_data, id, param| {
            // Only handle Format parameter updates. PipeWire frequently clears
            // non-Format params (e.g. Latency, Buffers, Tag) with param=None
            // during Bluetooth/device hotplugs; ignoring non-Format ids first
            // prevents wiping negotiated format and stalling audio capture.
            if id != pw::spa::param::ParamType::Format.as_raw() {
                return;
            }
            // NULL Format param means to clear the negotiated format.
            let Some(param) = param else {
                user_data.negotiated.store(0, Ordering::Release);
                user_data
                    .encoder_initialized
                    .store(false, Ordering::Release);
                return;
            };

            let (media_type, media_subtype) = match format_utils::parse_format(param) {
                Ok(v) => v,
                Err(_) => {
                    user_data.format_error.store(true, Ordering::Release);
                    user_data.negotiated.store(0, Ordering::Release);
                    return;
                }
            };

            // only accept raw audio
            if media_type != MediaType::Audio || media_subtype != MediaSubtype::Raw {
                user_data.format_error.store(true, Ordering::Release);
                user_data.negotiated.store(0, Ordering::Release);
                return;
            }

            // Parse the format
            if let Err(_) = user_data.format.parse(param) {
                user_data.format_error.store(true, Ordering::Release);
                user_data.negotiated.store(0, Ordering::Release);
                return;
            }

            // Only accept the float format we requested; other sample sizes would
            // break the byte-to-f32 conversion in the process callback.
            if user_data.format.format() != pw::spa::param::audio::AudioFormat::F32LE {
                user_data.format_error.store(true, Ordering::Release);
                user_data.negotiated.store(0, Ordering::Release);
                return;
            }

            let rate = user_data.format.rate();
            let channels = user_data.format.channels();

            // Constrain to the stable configured format. If the device negotiates
            // something different, do not continue parsing bytes under stale
            // assumptions.
            if rate != user_data.expected_format.0 || channels != user_data.expected_format.1 as u32
            {
                user_data.format_error.store(true, Ordering::Release);
                user_data.negotiated.store(0, Ordering::Release);
                return;
            }

            // Record the negotiated format. Activation and writing are gated by
            // the main-loop timer so that mic switching can keep the old stream
            // live until the replacement is accepted.
            user_data.format_error.store(false, Ordering::Release);
            user_data
                .negotiated
                .store(pack_format(rate, channels as u16), Ordering::Release);
            user_data
                .encoder_initialized
                .store(false, Ordering::Release);
        })
        .process(|stream, user_data| {
            let Some(mut buffer) = stream.dequeue_buffer() else {
                return;
            };

            let datas = buffer.datas_mut();
            if datas.is_empty() {
                return;
            }

            // Gated by the main-loop timer so that mic switching can hold the
            // old stream live until the replacement is accepted.
            if user_data.failed.load(Ordering::Acquire)
                || user_data.format_error.load(Ordering::Acquire)
                || !user_data.active.load(Ordering::Acquire)
            {
                return;
            }

            let counters = user_data.levels.counters(user_data.is_mic);
            let data = &mut datas[0];

            // Read chunk metadata before borrowing the payload so we don't hold
            // an immutable borrow while calling data.data().
            let (corrupted, offset, size) = {
                let chunk = data.chunk();
                (
                    chunk
                        .flags()
                        .contains(pw::spa::buffer::ChunkFlags::CORRUPTED),
                    chunk.offset() as usize,
                    chunk.size() as usize,
                )
            };
            if corrupted {
                counters.record_corrupted(1);
                return;
            }

            let Some(samples_bytes) = data
                .data()
                .and_then(|bytes| bytes.get(offset..offset.saturating_add(size)))
            else {
                counters.record_unmapped(1);
                return;
            };
            let total = samples_bytes.len();
            if total == 0 {
                return;
            }
            if total % mem::size_of::<f32>() != 0 {
                counters.record_misaligned(1);
                return;
            }
            let n_samples = total / mem::size_of::<f32>();

            // Try to initialize the encoder from the format negotiated in
            // param_changed. Retry on a full queue; do not count an Init retry
            // as a payload drop.
            if !user_data.encoder_initialized.load(Ordering::Acquire) {
                let packed = user_data.negotiated.load(Ordering::Acquire);
                if packed == 0 {
                    return;
                }
                let (rate, channels) = unpack_format(packed);
                if let Some(ref tx) = user_data.encoder_tx {
                    match tx.try_send(EncoderMessage::Init {
                        sample_rate: rate,
                        channels,
                        format_accepted: user_data.format_accepted.clone(),
                    }) {
                        Ok(()) => {
                            user_data.encoder_initialized.store(true, Ordering::Release);
                        }
                        Err(TrySendError::Full(_)) => {
                            return;
                        }
                        Err(TrySendError::Disconnected(_)) => {
                            user_data.failed.store(true, Ordering::Release);
                            return;
                        }
                    }
                } else {
                    return;
                }
            }

            // If this stream is not yet marked ready (e.g. a pending mic switch
            // whose encoder has not been accepted) or the track's silence gate
            // is closed while dropout silence is being flushed, return before
            // touching the shared buffer pool so resumed live audio never lands
            // ahead of silence padding and no false drop is recorded.
            if !user_data.ready.load(Ordering::Acquire)
                || user_data.silence_gate.load(Ordering::Acquire)
            {
                return;
            }

            let channels = user_data.expected_format.1.max(1) as usize;
            let n_frames = n_samples / channels;

            // Reuse a pre-allocated buffer. If the pool is empty or the chunk is
            // larger than expected, record the dropped frame count so the recovery
            // loop pads matching silence and prevents silent track drift.
            let mut local_buffer = match user_data.buffer_pool.pop() {
                Some(b) => b,
                None => {
                    counters.record_dropped_frames(n_frames);
                    return;
                }
            };
            if n_samples > local_buffer.capacity() {
                let _ = user_data.buffer_pool.push(local_buffer);
                counters.record_dropped_frames(n_frames);
                return;
            }
            local_buffer.clear();

            let mut peak = 0.0f32;
            for chunk in samples_bytes.chunks_exact(mem::size_of::<f32>()) {
                let bytes: [u8; 4] = chunk.try_into().expect("sample slice should be 4 bytes");
                let sample = f32::from_le_bytes(bytes);
                let abs = sample.abs();
                if abs > peak {
                    peak = abs;
                }
                local_buffer.push((sample.clamp(-1.0, 1.0) * 32767.0) as i16);
            }

            // Update shared levels (positive floats are monotonic in bit order).
            let peak_bits = peak.to_bits();
            if user_data.is_mic {
                user_data
                    .levels
                    .mic_level
                    .fetch_max(peak_bits, Ordering::Release);
            } else {
                user_data
                    .levels
                    .system_level
                    .fetch_max(peak_bits, Ordering::Release);
            }

            // Hand the filled buffer to the encoder worker unless paused.
            if !user_data.is_paused.load(Ordering::Acquire) {
                if let Some(ref tx) = user_data.encoder_tx {
                    match tx.try_send(EncoderMessage::Write(local_buffer)) {
                        Ok(()) => {
                            counters.record_written_frames(n_frames);
                            return;
                        }
                        Err(TrySendError::Full(EncoderMessage::Write(buf)))
                        | Err(TrySendError::Disconnected(EncoderMessage::Write(buf))) => {
                            let _ = user_data.buffer_pool.push(buf);
                            counters.record_dropped_frames(n_frames);
                            return;
                        }
                        Err(_) => unreachable!(),
                    }
                }
            }
            let _ = user_data.buffer_pool.push(local_buffer);
        })
        .register()
        .map_err(|e| format!("Failed to register listener: {:?}", e))?;

    // Create audio format params - request the stable configured format
    let mut audio_info = pw::spa::param::audio::AudioInfoRaw::new();
    audio_info.set_format(pw::spa::param::audio::AudioFormat::F32LE);
    audio_info.set_rate(expected_format.0);
    audio_info.set_channels(expected_format.1 as u32);
    let obj = pw::spa::pod::Object {
        type_: pw::spa::utils::SpaTypes::ObjectParamFormat.as_raw(),
        id: pw::spa::param::ParamType::EnumFormat.as_raw(),
        properties: audio_info.into(),
    };
    let values: Vec<u8> = pw::spa::pod::serialize::PodSerializer::serialize(
        std::io::Cursor::new(Vec::new()),
        &pw::spa::pod::Value::Object(obj),
    )
    .map_err(|e| format!("Failed to serialize audio params: {:?}", e))?
    .0
    .into_inner();

    let mut params = [Pod::from_bytes(&values).expect("serialized pod bytes should be valid")];

    // Connect stream
    stream
        .connect(
            pw::spa::utils::Direction::Input,
            None, // Let PipeWire choose the device, or use target.object property
            pw::stream::StreamFlags::AUTOCONNECT
                | pw::stream::StreamFlags::MAP_BUFFERS
                | pw::stream::StreamFlags::RT_PROCESS,
            &mut params,
        )
        .map_err(|e| format!("Failed to connect stream: {:?}", e))?;

    Ok(AudioStream {
        stream,
        listener,
        active,
        ready,
        negotiated,
        format_error,
        format_accepted,
        stream_state,
    })
}

#[cfg(feature = "real-audio")]
enum SessionError {
    Fatal(String),
    Recoverable(String),
}

#[cfg(feature = "real-audio")]
struct PendingSwitch {
    original_requested: Option<String>,
    requested: Option<String>,
    fallback: Option<String>,
    stream: Option<AudioStream>,
    deadline: Instant,
}

/// State for managing mic stream that can be switched or follow the system default.
/// The current stream is kept live until the pending replacement is accepted
/// by the encoder, preserving mic/system track alignment.
#[cfg(feature = "real-audio")]
struct MicStreamState {
    stream: Option<AudioStream>,
    pending: Option<PendingSwitch>,
    routing: MicRoutingMode,
}

#[cfg(feature = "real-audio")]
fn to_pw_properties(entries: Vec<(&'static str, String)>) -> pw::properties::PropertiesBox {
    let mut props = pw::properties::PropertiesBox::new();
    for (k, v) in entries {
        props.insert(k, v);
    }
    props
}

#[cfg(feature = "real-audio")]
#[allow(clippy::too_many_arguments)]
fn create_mic_stream(
    core: pw::core::CoreRc,
    mic_id: Option<&str>,
    worker: &EncoderWorkerHandle,
    levels: Arc<SharedLevels>,
    is_paused: Arc<AtomicBool>,
    expected_format: (u32, u16),
    recovery: Arc<Mutex<TrackRecoveryController>>,
    event_tx: StdSender<InternalAudioEvent>,
) -> Result<AudioStream, String> {
    let routing = MicRoutingMode::from_device_id(mic_id);
    let props = to_pw_properties(build_mic_stream_properties(&routing, std::process::id()));
    create_stream(
        core,
        "quinoa-mic",
        props,
        worker,
        levels,
        true,
        is_paused,
        expected_format,
        recovery,
        event_tx,
        routing.target_object().map(str::to_string),
    )
}

#[cfg(feature = "real-audio")]
#[allow(clippy::too_many_arguments)]
fn create_system_stream(
    core: pw::core::CoreRc,
    worker: &EncoderWorkerHandle,
    levels: Arc<SharedLevels>,
    is_paused: Arc<AtomicBool>,
    expected_format: (u32, u16),
    recovery: Arc<Mutex<TrackRecoveryController>>,
    event_tx: StdSender<InternalAudioEvent>,
) -> Result<AudioStream, String> {
    let props = to_pw_properties(build_system_stream_properties(std::process::id()));
    create_stream(
        core,
        "quinoa-sys",
        props,
        worker,
        levels,
        false,
        is_paused,
        expected_format,
        recovery,
        event_tx,
        None,
    )
}

#[cfg(feature = "real-audio")]
fn assert_mic_handoff_seam(old_ready: Option<&AtomicBool>, new_ready: &AtomicBool) {
    let old = old_ready
        .map(|r| r.load(Ordering::Acquire))
        .unwrap_or(false);
    assert!(
        !old,
        "old mic stream must be deactivated (ready=false) before the new stream is marked ready (new_ready={})",
        new_ready.load(Ordering::Acquire),
    );
}

#[cfg(feature = "real-audio")]
#[allow(clippy::too_many_arguments)]
fn process_pending_switch(
    mic_state: &Arc<Mutex<MicStreamState>>,
    core: &pw::core::CoreRc,
    mic_handle: &EncoderWorkerHandle,
    levels: Arc<SharedLevels>,
    is_paused: Arc<AtomicBool>,
    mic_expected: (u32, u16),
    mic_recovery: &Arc<Mutex<TrackRecoveryController>>,
    event_tx: &StdSender<InternalAudioEvent>,
    follow_system_default: &Arc<AtomicBool>,
) {
    let mut state = mic_state.lock().unwrap_or_else(|e| e.into_inner());
    let mut pending = match state.pending.take() {
        Some(p) => p,
        None => return,
    };

    // Create the pending stream on demand and keep it inactive until negotiated.
    if pending.stream.is_none() {
        match create_mic_stream(
            core.clone(),
            pending.requested.as_deref(),
            mic_handle,
            levels.clone(),
            is_paused.clone(),
            mic_expected,
            mic_recovery.clone(),
            event_tx.clone(),
        ) {
            Ok(stream) => {
                pending.stream = Some(stream);
                pending.deadline = Instant::now() + Duration::from_secs(2);
            }
            Err(_) => {
                // Stream creation failed. Keep the existing current stream live,
                // revert follow_system_default to match the active routing, and
                // report the switch failure with its device id as fallback.
                sync_follow_system_default(&state.routing, follow_system_default);
                let _ = event_tx.send(InternalAudioEvent::MicSwitchFailed {
                    requested: pending
                        .original_requested
                        .unwrap_or_else(|| "default".to_string()),
                    fallback: pending.fallback,
                });
                return;
            }
        }
    }

    let stream = match pending.stream.as_mut() {
        Some(s) => s,
        None => {
            state.pending = Some(pending);
            return;
        }
    };

    // Worker failure or format error aborts this pending switch. The current
    // stream is intentionally retained and reported as the fallback.
    if mic_handle.failed.load(Ordering::Acquire) || stream.format_error.load(Ordering::Acquire) {
        sync_follow_system_default(&state.routing, follow_system_default);
        let _ = event_tx.send(InternalAudioEvent::MicSwitchFailed {
            requested: pending
                .original_requested
                .unwrap_or_else(|| "default".to_string()),
            fallback: pending.fallback,
        });
        return;
    }

    // Once the configured format is negotiated, activate the pending stream so
    // its process callback can send an Init to the encoder worker. ready stays
    // false, so audio data is silently dropped while the old stream still feeds
    // the encoder.
    if stream.negotiated.load(Ordering::Acquire) != 0 && !stream.active.load(Ordering::Acquire) {
        stream.active.store(true, Ordering::Release);
    }

    // Only swap once the encoder worker has accepted the new stream's format.
    if stream.active.load(Ordering::Acquire)
        && stream.format_accepted.load(Ordering::Acquire)
        && !mic_handle.failed.load(Ordering::Acquire)
    {
        let new_id = pending.requested.clone();
        let new_stream = pending.stream.take().expect("pending stream should exist");

        let had_switch_gap = state
            .stream
            .as_ref()
            .map(|old| old.stream_state.load(Ordering::Acquire) != STREAM_STATE_STREAMING)
            .unwrap_or(true);
        if had_switch_gap {
            levels.mic.record_switch_gap(1);
        }

        // Deactivate the old stream before marking the replacement ready. This
        // prevents both process callbacks from being ready at the same time and
        // writing to the same encoder worker concurrently.
        if let Some(ref mut old) = state.stream {
            old.active.store(false, Ordering::Release);
            old.ready.store(false, Ordering::Release);
        }
        assert_mic_handoff_seam(state.stream.as_ref().map(|s| &*s.ready), &new_stream.ready);
        new_stream.ready.store(true, Ordering::Release);

        state.stream = Some(new_stream);
        state.routing = MicRoutingMode::from_device_id(new_id.as_deref());
        sync_follow_system_default(&state.routing, follow_system_default);

        let _ = event_tx.send(InternalAudioEvent::MicSwitched(new_id));
        return;
    }

    if Instant::now() > pending.deadline {
        // Timeout. Keep the existing current stream live, revert the flag, and
        // report failure.
        sync_follow_system_default(&state.routing, follow_system_default);
        let _ = event_tx.send(InternalAudioEvent::MicSwitchFailed {
            requested: pending
                .original_requested
                .unwrap_or_else(|| "default".to_string()),
            fallback: pending.fallback,
        });
        return;
    }

    // Still waiting: put the pending switch back for the next timer tick.
    state.pending = Some(pending);
}

#[cfg(feature = "real-audio")]
#[allow(clippy::too_many_arguments)]
fn connect_and_run(
    config: &RecordingConfig,
    command_rx: Arc<Mutex<StdReceiver<AudioCommand>>>,
    event_tx: &StdSender<InternalAudioEvent>,
    mic_worker: &EncoderWorker,
    sys_worker: Option<&EncoderWorker>,
    follow_system_default: Arc<AtomicBool>,
    is_paused: Arc<AtomicBool>,
    mic_recovery: Arc<Mutex<TrackRecoveryController>>,
    sys_recovery: Arc<Mutex<TrackRecoveryController>>,
    already_started: Arc<AtomicBool>,
) -> Result<(), SessionError> {
    pw::init();

    let mainloop = pw::main_loop::MainLoopRc::new(None)
        .map_err(|e| SessionError::Fatal(format!("Failed to create main loop: {:?}", e)))?;
    let context = pw::context::ContextRc::new(&mainloop, None)
        .map_err(|e| SessionError::Fatal(format!("Failed to create context: {:?}", e)))?;

    // If connection fails, it might be recoverable (daemon restarting)
    let core = context
        .connect_rc(None)
        .map_err(|e| SessionError::Recoverable(format!("Failed to connect to core: {:?}", e)))?;

    // Quit the mainloop on fatal core disconnect so run_audio_thread's outer
    // reconnect loop marks tracks disconnected, pads silence, and reconnects.
    let loop_for_error = mainloop.clone();
    let _core_listener = core
        .add_listener_local()
        .error(move |id, _seq, _res, _message| {
            if id == pw::core::PW_ID_CORE {
                loop_for_error.quit();
            }
        })
        .register();

    // Shared levels state (lock-free atomics, accessed from realtime process callback)
    let levels = Arc::new(SharedLevels {
        mic_level: AtomicU32::new(0),
        system_level: AtomicU32::new(0),
        mic: StreamCounters::new(),
        sys: StreamCounters::new(),
    });

    // --- Microphone Stream ---
    // Track current mic routing (Follow System Default or Manual override)
    let initial_routing = MicRoutingMode::from_device_id(config.mic_device_id.as_deref());
    sync_follow_system_default(&initial_routing, &follow_system_default);
    let mic_state: Arc<Mutex<MicStreamState>> = Arc::new(Mutex::new(MicStreamState {
        stream: None,
        pending: None,
        routing: initial_routing.clone(),
    }));
    let mic_state_clone = mic_state.clone();

    let mic_handle = mic_worker.handle();
    let sys_handle = sys_worker.map(|w| w.handle());

    let mic_expected = (config.sample_rate, config.mic_channels);
    let sys_expected = (config.sample_rate, config.system_channels);

    // Always create the initial mic stream (Follow System Default when target_object is None,
    // or pinned to the explicit device ID when Manual override is configured).
    match create_mic_stream(
        core.clone(),
        initial_routing.target_object(),
        &mic_handle,
        levels.clone(),
        is_paused.clone(),
        mic_expected,
        mic_recovery.clone(),
        event_tx.clone(),
    ) {
        Ok(stream_handle) => {
            if let Ok(mut state) = mic_state.lock() {
                state.stream = Some(stream_handle);
            }
        }
        Err(e) => {
            return Err(SessionError::Recoverable(format!(
                "Failed to create mic stream: {}",
                e
            )));
        }
    }

    // --- System Audio Stream ---
    let sys_stream: Arc<Mutex<Option<AudioStream>>> = Arc::new(Mutex::new(None));
    let sys_stream_clone = sys_stream.clone();
    if let Some(ref worker) = sys_handle {
        let stream = create_system_stream(
            core.clone(),
            worker,
            levels.clone(),
            is_paused.clone(),
            sys_expected,
            sys_recovery.clone(),
            event_tx.clone(),
        )
        .map_err(|e| SessionError::Recoverable(format!("Failed to create system stream: {}", e)))?;
        *sys_stream.lock().unwrap_or_else(|e| e.into_inner()) = Some(stream);
    }

    // --- Watchdog / Command / Startup / Switch / Recovery Check ---
    let loop_clone = mainloop.clone();
    let event_tx_clone = event_tx.clone();
    let levels_clone = levels.clone();
    let command_rx_clone = command_rx.clone();
    let is_paused_clone = is_paused.clone();

    // We need to know if we quit because of a stop command or an error
    let stop_requested = Arc::new(Mutex::new(false));
    let stop_requested_clone = stop_requested.clone();

    // Captures the first encoder failure message so the main loop can exit fatal.
    let fatal_error: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));
    let fatal_error_clone = fatal_error.clone();

    // Clone failure state for the timer closure.
    let mic_failed = mic_worker.failed.clone();
    let mic_err_msg = mic_worker.error_message.clone();
    let sys_failed = sys_worker.map(|w| w.failed.clone());
    let sys_err_msg = sys_worker.map(|w| w.error_message.clone());

    let pending_start = Arc::new(AtomicBool::new(true));
    let pending_start_clone = pending_start.clone();
    let startup_deadline = Instant::now() + Duration::from_secs(5);

    let core_clone = core.clone();
    let mic_handle_clone = mic_handle.clone();
    let sys_handle_clone = sys_handle.clone();
    let levels_clone2 = levels.clone();
    let follow_clone = follow_system_default.clone();
    let mic_recovery_clone = mic_recovery.clone();
    let sys_recovery_clone = sys_recovery.clone();
    let already_started_clone = already_started.clone();

    let last_mic_retry = Arc::new(Mutex::new(Instant::now()));
    let last_sys_retry = Arc::new(Mutex::new(Instant::now()));
    let last_mic_frame_at = Arc::new(Mutex::new(Instant::now()));
    let last_sys_frame_at = Arc::new(Mutex::new(Instant::now()));
    const STREAM_STALL_TIMEOUT: Duration = Duration::from_millis(1500);
    const STREAM_RETRY_INTERVAL: Duration = Duration::from_millis(1000);

    let timer = mainloop.loop_().add_timer(move |_| {
        let now = Instant::now();
        let paused = is_paused_clone.load(Ordering::Acquire);

        // Check commands
        if let Ok(rx) = command_rx_clone.lock() {
            if let Ok(cmd) = rx.try_recv() {
                match cmd {
                    AudioCommand::Stop => {
                        {
                            let mut rec =
                                mic_recovery_clone.lock().unwrap_or_else(|e| e.into_inner());
                            let _ = rec.on_stop(now, paused, |frames| {
                                send_silence_blocking(&mic_handle_clone.tx, frames)
                            });
                        }
                        if let Some(ref sys_worker_handle) = sys_handle_clone {
                            let mut rec =
                                sys_recovery_clone.lock().unwrap_or_else(|e| e.into_inner());
                            let _ = rec.on_stop(now, paused, |frames| {
                                send_silence_blocking(&sys_worker_handle.tx, frames)
                            });
                        }
                        if let Ok(mut stop) = stop_requested_clone.lock() {
                            *stop = true;
                        }
                        loop_clone.quit();
                        return;
                    }
                    AudioCommand::Pause => {
                        {
                            let mut rec =
                                mic_recovery_clone.lock().unwrap_or_else(|e| e.into_inner());
                            let _ = rec.on_pause(now, |frames| {
                                try_send_silence(&mic_handle_clone.tx, frames)
                            });
                        }
                        if let Some(ref sys_worker_handle) = sys_handle_clone {
                            let mut rec =
                                sys_recovery_clone.lock().unwrap_or_else(|e| e.into_inner());
                            let _ = rec.on_pause(now, |frames| {
                                try_send_silence(&sys_worker_handle.tx, frames)
                            });
                        }
                        is_paused_clone.store(true, Ordering::Release);
                        let _ = event_tx_clone.send(InternalAudioEvent::Paused);
                    }
                    AudioCommand::Resume => {
                        mic_recovery_clone
                            .lock()
                            .unwrap_or_else(|e| e.into_inner())
                            .on_resume(now);
                        sys_recovery_clone
                            .lock()
                            .unwrap_or_else(|e| e.into_inner())
                            .on_resume(now);
                        is_paused_clone.store(false, Ordering::Release);
                        let _ = event_tx_clone.send(InternalAudioEvent::Resumed);
                    }
                    AudioCommand::SwitchMic(new_id) => {
                        let mut state = mic_state_clone.lock().unwrap_or_else(|e| e.into_inner());
                        let fallback = state.routing.target_object().map(str::to_string);
                        state.pending = Some(PendingSwitch {
                            original_requested: new_id.clone(),
                            requested: new_id,
                            fallback,
                            stream: None,
                            deadline: Instant::now() + Duration::from_secs(2),
                        });
                    }
                }
            }
        }

        // If an encoder worker has failed, abort the session.
        let mut encoder_error: Option<String> = None;
        if mic_failed.load(Ordering::Acquire) {
            if let Ok(msg) = mic_err_msg.lock() {
                encoder_error = msg.clone();
            }
        }
        if encoder_error.is_none() {
            if let Some(ref sys_failed) = sys_failed {
                if sys_failed.load(Ordering::Acquire) {
                    if let Some(ref sys_err_msg) = sys_err_msg {
                        if let Ok(msg) = sys_err_msg.lock() {
                            encoder_error = msg.clone();
                        }
                    }
                }
            }
        }
        if let Some(msg) = encoder_error {
            if let Ok(mut guard) = fatal_error_clone.lock() {
                *guard = Some(msg);
            }
            loop_clone.quit();
            return;
        }

        // Startup handshake: activate configured streams once negotiated.
        if pending_start_clone.load(Ordering::Acquire) {
            let (mic_negotiated, mic_format_error, mic_accepted) = mic_state_clone
                .lock()
                .ok()
                .map(|s| {
                    s.stream
                        .as_ref()
                        .map(|st| {
                            (
                                st.negotiated.load(Ordering::Acquire) != 0,
                                st.format_error.load(Ordering::Acquire),
                                st.format_accepted.load(Ordering::Acquire),
                            )
                        })
                        .unwrap_or((true, false, true))
                })
                .unwrap_or((true, false, true));
            let (sys_negotiated, sys_format_error, sys_accepted) = sys_stream_clone
                .lock()
                .ok()
                .map(|s| {
                    s.as_ref()
                        .map(|st| {
                            (
                                st.negotiated.load(Ordering::Acquire) != 0,
                                st.format_error.load(Ordering::Acquire),
                                st.format_accepted.load(Ordering::Acquire),
                            )
                        })
                        .unwrap_or((true, false, true))
                })
                .unwrap_or((true, false, true));

            let format_error = mic_format_error || sys_format_error;
            let all_negotiated = mic_negotiated && sys_negotiated;

            if all_negotiated && !format_error {
                if let Ok(mut state) = mic_state_clone.lock() {
                    if let Some(ref mut st) = state.stream {
                        st.active.store(true, Ordering::Release);
                        st.ready.store(true, Ordering::Release);
                    }
                }
                if let Ok(mut sys) = sys_stream_clone.lock() {
                    if let Some(ref mut st) = sys.as_mut() {
                        st.active.store(true, Ordering::Release);
                        st.ready.store(true, Ordering::Release);
                    }
                }
            }

            let all_accepted = mic_accepted && sys_accepted;

            if all_accepted && !format_error {
                let first_start = !already_started_clone.swap(true, Ordering::AcqRel);
                if first_start {
                    let _ = event_tx_clone.send(InternalAudioEvent::Started);
                }
                let mic_dev = mic_state_clone
                    .lock()
                    .ok()
                    .and_then(|s| s.routing.target_object().map(str::to_string));
                {
                    let mut rec = mic_recovery_clone.lock().unwrap_or_else(|e| e.into_inner());
                    if rec.is_connected() {
                        if first_start {
                            let _ = event_tx_clone.send(InternalAudioEvent::TrackConnected {
                                track: TrackKind::Mic,
                                device_id: mic_dev,
                            });
                        }
                    } else if let Ok((true, _)) = rec.on_stream_connected(now, paused, |frames| {
                        try_send_silence(&mic_handle_clone.tx, frames)
                    }) {
                        let _ = event_tx_clone.send(InternalAudioEvent::TrackConnected {
                            track: TrackKind::Mic,
                            device_id: mic_dev,
                        });
                    }
                }
                if let Some(ref sys_worker_handle) = sys_handle_clone {
                    let mut rec = sys_recovery_clone.lock().unwrap_or_else(|e| e.into_inner());
                    if rec.is_connected() {
                        if first_start {
                            let _ = event_tx_clone.send(InternalAudioEvent::TrackConnected {
                                track: TrackKind::System,
                                device_id: None,
                            });
                        }
                    } else if let Ok((true, _)) = rec.on_stream_connected(now, paused, |frames| {
                        try_send_silence(&sys_worker_handle.tx, frames)
                    }) {
                        let _ = event_tx_clone.send(InternalAudioEvent::TrackConnected {
                            track: TrackKind::System,
                            device_id: None,
                        });
                    }
                }
                pending_start_clone.store(false, Ordering::Release);
            } else if format_error || now > startup_deadline {
                if let Ok(mut guard) = fatal_error_clone.lock() {
                    *guard = Some(
                        "Audio streams failed to negotiate the configured format within the startup deadline".to_string(),
                    );
                }
                loop_clone.quit();
                return;
            } else {
                // During a PipeWire daemon reconnect handshake, keep padding
                // silence while streams negotiate so wall-clock duration holds.
                let mut mic_rec = mic_recovery_clone.lock().unwrap_or_else(|e| e.into_inner());
                if !mic_rec.is_connected() {
                    let _ = mic_rec.on_tick(now, paused, StreamCountersSnapshot::default(), |f| {
                        try_send_silence(&mic_handle_clone.tx, f)
                    });
                }
                if let Some(ref sys_worker_handle) = sys_handle_clone {
                    let mut sys_rec = sys_recovery_clone.lock().unwrap_or_else(|e| e.into_inner());
                    if !sys_rec.is_connected() {
                        let _ =
                            sys_rec.on_tick(now, paused, StreamCountersSnapshot::default(), |f| {
                                try_send_silence(&sys_worker_handle.tx, f)
                            });
                    }
                }
            }
        }

        // Process pending mic switch
        process_pending_switch(
            &mic_state_clone,
            &core_clone,
            &mic_handle_clone,
            levels_clone2.clone(),
            is_paused_clone.clone(),
            mic_expected,
            &mic_recovery_clone,
            &event_tx_clone,
            &follow_clone,
        );

        // Dropout detection, silent-stall watchdog, loss-accounting silence padding,
        // and automatic re-attach (ADR 0002).
        if !pending_start_clone.load(Ordering::Acquire) {
            let mic_loss = levels_clone2.mic.take_delta();
            let sys_loss = levels_clone2.sys.take_delta();

            // --- Mic track health, loss accounting & silence padding ---
            let mic_retry_target: Option<Option<String>> = {
                let state = mic_state_clone.lock().unwrap_or_else(|e| e.into_inner());
                let mut recovery = mic_recovery_clone.lock().unwrap_or_else(|e| e.into_inner());
                let (stream_state, format_error, negotiated_zero) = state
                    .stream
                    .as_ref()
                    .map(|s| {
                        (
                            s.stream_state.load(Ordering::Acquire),
                            s.format_error.load(Ordering::Acquire),
                            s.negotiated.load(Ordering::Acquire) == 0,
                        )
                    })
                    .unwrap_or((STREAM_STATE_ERROR, false, true));
                let dev_id = state.routing.target_object().map(str::to_string);

                let mut last_frame = last_mic_frame_at.lock().unwrap_or_else(|e| e.into_inner());
                if mic_loss.frames_written > 0 || paused {
                    *last_frame = now;
                }
                let frame_stall =
                    !paused && now.saturating_duration_since(*last_frame) >= STREAM_STALL_TIMEOUT;
                let stalled = !paused && (format_error || negotiated_zero || frame_stall);

                if stream_state == STREAM_STATE_DISCONNECTED
                    || stream_state == STREAM_STATE_ERROR
                    || stalled
                {
                    let disconnect_at = if frame_stall { *last_frame } else { now };
                    if recovery.on_stream_disconnected(disconnect_at) {
                        let reason = if stalled {
                            format!(
                                "microphone stream stalled (state={}, format_error={}, negotiated_zero={}, stall_ms={})",
                                stream_state,
                                format_error,
                                negotiated_zero,
                                now.saturating_duration_since(*last_frame).as_millis()
                            )
                        } else {
                            "microphone stream disconnected".to_string()
                        };
                        let _ = event_tx_clone.send(InternalAudioEvent::TrackDisconnected {
                            track: TrackKind::Mic,
                            device_id: dev_id.clone(),
                            reason: Some(reason),
                        });
                    }
                } else if stream_state == STREAM_STATE_STREAMING && !recovery.is_connected() {
                    if let Ok((true, _)) = recovery.on_stream_connected(now, paused, |frames| {
                        try_send_silence(&mic_handle_clone.tx, frames)
                    }) {
                        let _ = event_tx_clone.send(InternalAudioEvent::TrackConnected {
                            track: TrackKind::Mic,
                            device_id: dev_id.clone(),
                        });
                    }
                }

                let tick = recovery.on_tick(now, paused, mic_loss, |frames| {
                    try_send_silence(&mic_handle_clone.tx, frames)
                });
                if tick.reattached {
                    let _ = event_tx_clone.send(InternalAudioEvent::TrackConnected {
                        track: TrackKind::Mic,
                        device_id: dev_id.clone(),
                    });
                }
                if tick.channel_disconnected {
                    mic_handle_clone.failed.store(true, Ordering::Release);
                }

                // Decide whether to attempt re-attach, then release all mutex
                // guards BEFORE calling create_mic_stream (which locks recovery
                // and may synchronously invoke state_changed).
                if stream_state == STREAM_STATE_ERROR || stalled {
                    let mut last_retry = last_mic_retry.lock().unwrap_or_else(|e| e.into_inner());
                    if now.saturating_duration_since(*last_retry) >= STREAM_RETRY_INTERVAL {
                        *last_retry = now;
                        *last_frame = now;
                        Some(dev_id)
                    } else {
                        None
                    }
                } else {
                    None
                }
            };

            if let Some(target_device) = mic_retry_target {
                if let Ok(new_stream) = create_mic_stream(
                    core_clone.clone(),
                    target_device.as_deref(),
                    &mic_handle_clone,
                    levels_clone2.clone(),
                    is_paused_clone.clone(),
                    mic_expected,
                    mic_recovery_clone.clone(),
                    event_tx_clone.clone(),
                ) {
                    new_stream.active.store(true, Ordering::Release);
                    new_stream.ready.store(true, Ordering::Release);
                    let mut state = mic_state_clone.lock().unwrap_or_else(|e| e.into_inner());
                    state.stream = Some(new_stream);
                }
            }

            // --- System audio track health, loss accounting & silence padding ---
            if let Some(ref sys_worker_handle) = sys_handle_clone {
                let should_retry_sys = {
                    let sys = sys_stream_clone.lock().unwrap_or_else(|e| e.into_inner());
                    let mut recovery = sys_recovery_clone.lock().unwrap_or_else(|e| e.into_inner());
                    let (stream_state, format_error, negotiated_zero) = sys
                        .as_ref()
                        .map(|s| {
                            (
                                s.stream_state.load(Ordering::Acquire),
                                s.format_error.load(Ordering::Acquire),
                                s.negotiated.load(Ordering::Acquire) == 0,
                            )
                        })
                        .unwrap_or((STREAM_STATE_ERROR, false, true));

                    let mut last_frame =
                        last_sys_frame_at.lock().unwrap_or_else(|e| e.into_inner());
                    if sys_loss.frames_written > 0 || paused {
                        *last_frame = now;
                    }
                    let frame_stall = !paused
                        && now.saturating_duration_since(*last_frame) >= STREAM_STALL_TIMEOUT;
                    let stalled = !paused && (format_error || negotiated_zero || frame_stall);

                    if stream_state == STREAM_STATE_DISCONNECTED
                        || stream_state == STREAM_STATE_ERROR
                        || stalled
                    {
                        let disconnect_at = if frame_stall { *last_frame } else { now };
                        if recovery.on_stream_disconnected(disconnect_at) {
                            let reason = if stalled {
                                format!(
                                    "system audio stream stalled (state={}, format_error={}, negotiated_zero={}, stall_ms={})",
                                    stream_state,
                                    format_error,
                                    negotiated_zero,
                                    now.saturating_duration_since(*last_frame).as_millis()
                                )
                            } else {
                                "system audio stream disconnected".to_string()
                            };
                            let _ = event_tx_clone.send(InternalAudioEvent::TrackDisconnected {
                                track: TrackKind::System,
                                device_id: None,
                                reason: Some(reason),
                            });
                        }
                    } else if stream_state == STREAM_STATE_STREAMING && !recovery.is_connected() {
                        if let Ok((true, _)) =
                            recovery.on_stream_connected(now, paused, |frames| {
                                try_send_silence(&sys_worker_handle.tx, frames)
                            })
                        {
                            let _ = event_tx_clone.send(InternalAudioEvent::TrackConnected {
                                track: TrackKind::System,
                                device_id: None,
                            });
                        }
                    }

                    let tick = recovery.on_tick(now, paused, sys_loss, |frames| {
                        try_send_silence(&sys_worker_handle.tx, frames)
                    });
                    if tick.reattached {
                        let _ = event_tx_clone.send(InternalAudioEvent::TrackConnected {
                            track: TrackKind::System,
                            device_id: None,
                        });
                    }
                    if tick.channel_disconnected {
                        sys_worker_handle.failed.store(true, Ordering::Release);
                    }

                    if stream_state == STREAM_STATE_ERROR || stalled {
                        let mut last_retry =
                            last_sys_retry.lock().unwrap_or_else(|e| e.into_inner());
                        if now.saturating_duration_since(*last_retry) >= STREAM_RETRY_INTERVAL {
                            *last_retry = now;
                            *last_frame = now;
                            true
                        } else {
                            false
                        }
                    } else {
                        false
                    }
                };

                // Release both mutex guards before create_system_stream.
                if should_retry_sys {
                    if let Ok(new_stream) = create_system_stream(
                        core_clone.clone(),
                        sys_worker_handle,
                        levels_clone2.clone(),
                        is_paused_clone.clone(),
                        sys_expected,
                        sys_recovery_clone.clone(),
                        event_tx_clone.clone(),
                    ) {
                        new_stream.active.store(true, Ordering::Release);
                        new_stream.ready.store(true, Ordering::Release);
                        let mut sys = sys_stream_clone.lock().unwrap_or_else(|e| e.into_inner());
                        *sys = Some(new_stream);
                    }
                }
            }
        }

        // Send levels (atomic swap to read and reset)
        let mic_peak = f32::from_bits(levels_clone.mic_level.swap(0, Ordering::Acquire));
        let sys_peak = f32::from_bits(levels_clone.system_level.swap(0, Ordering::Acquire));

        let _ = event_tx_clone.send(InternalAudioEvent::Levels {
            mic: mic_peak,
            system: sys_peak,
        });
    });

    let timeout = Duration::from_millis(100);
    timer.update_timer(Some(timeout), Some(timeout));

    mainloop.run();

    // Encoder failure is fatal.
    if let Ok(err) = fatal_error.lock() {
        if let Some(msg) = err.as_ref() {
            return Err(SessionError::Fatal(msg.clone()));
        }
    }

    // Check if we're stopping
    if let Ok(stop) = stop_requested.lock() {
        if *stop {
            return Ok(());
        }
    }

    // If we get here and didn't request stop, it means the mainloop quit unexpectedly
    Err(SessionError::Recoverable(
        "PipeWire mainloop exited unexpectedly".to_string(),
    ))
}

#[cfg(feature = "real-audio")]
fn run_audio_thread(
    config: RecordingConfig,
    command_rx: StdReceiver<AudioCommand>,
    event_tx: StdSender<InternalAudioEvent>,
    follow_system_default: Arc<AtomicBool>,
) -> Result<(), String> {
    let command_rx = Arc::new(Mutex::new(command_rx));

    let output_dir = PathBuf::from(&config.output_dir);
    if !output_dir.exists() {
        std::fs::create_dir_all(&output_dir)
            .map_err(|e| format!("Failed to create output dir: {:?}", e))?;
    }

    let mic_output_path = output_dir.join("microphone.wav");
    let sys_output_path = output_dir.join("system.wav");

    // Spawn persistent encoder workers that survive PipeWire reconnects and mic switches.
    let mic_worker = EncoderWorker::new(mic_output_path);
    let sys_worker = if config.system_audio {
        Some(EncoderWorker::new(sys_output_path))
    } else {
        None
    };

    // Eagerly initialize encoders with the configured format so silence padding
    // can write valid frames even if a device drops out before first audio.
    let _ = mic_worker.tx.send(EncoderMessage::Init {
        sample_rate: config.sample_rate,
        channels: config.mic_channels,
        format_accepted: Arc::new(AtomicBool::new(false)),
    });
    if let Some(ref sys) = sys_worker {
        let _ = sys.tx.send(EncoderMessage::Init {
            sample_rate: config.sample_rate,
            channels: config.system_channels,
            format_accepted: Arc::new(AtomicBool::new(false)),
        });
    }

    // Persistent track recovery and pause state across PipeWire daemon reconnects.
    let is_paused = Arc::new(AtomicBool::new(false));
    let mic_recovery = Arc::new(Mutex::new(TrackRecoveryController::new(config.sample_rate)));
    let sys_recovery = Arc::new(Mutex::new(TrackRecoveryController::new(config.sample_rate)));
    let already_started = Arc::new(AtomicBool::new(false));

    let result = loop {
        match connect_and_run(
            &config,
            command_rx.clone(),
            &event_tx,
            &mic_worker,
            sys_worker.as_ref(),
            follow_system_default.clone(),
            is_paused.clone(),
            mic_recovery.clone(),
            sys_recovery.clone(),
            already_started.clone(),
        ) {
            Ok(()) => {
                // Clean stop; finalize workers before returning.
                break Ok(());
            }
            Err(SessionError::Fatal(e)) => {
                // Fatal error, give up.
                break Err(e);
            }
            Err(SessionError::Recoverable(_e)) => {
                // Recoverable PipeWire daemon disconnect: mark tracks disconnected
                // and pad silence across the reconnect backoff window so neither
                // track drifts while PipeWire restarts.
                let now = Instant::now();
                if mic_recovery
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .on_stream_disconnected(now)
                {
                    let _ = event_tx.send(InternalAudioEvent::TrackDisconnected {
                        track: TrackKind::Mic,
                        device_id: config.mic_device_id.clone(),
                        reason: Some("PipeWire daemon disconnected".to_string()),
                    });
                }
                if sys_worker.is_some()
                    && sys_recovery
                        .lock()
                        .unwrap_or_else(|e| e.into_inner())
                        .on_stream_disconnected(now)
                {
                    let _ = event_tx.send(InternalAudioEvent::TrackDisconnected {
                        track: TrackKind::System,
                        device_id: None,
                        reason: Some("PipeWire daemon disconnected".to_string()),
                    });
                }
                let _ = event_tx.send(InternalAudioEvent::PipeWireDisconnected);

                let mut stop = false;
                let mut waited = 0;
                while waited < 20 {
                    match command_rx
                        .lock()
                        .unwrap_or_else(|e| e.into_inner())
                        .recv_timeout(Duration::from_millis(100))
                    {
                        Ok(AudioCommand::Stop)
                        | Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => {
                            let stop_now = Instant::now();
                            let paused = is_paused.load(Ordering::Acquire);
                            let _ = mic_recovery
                                .lock()
                                .unwrap_or_else(|e| e.into_inner())
                                .on_stop(stop_now, paused, |frames| {
                                    send_silence_blocking(&mic_worker.tx, frames)
                                });
                            if let Some(ref sys) = sys_worker {
                                let _ = sys_recovery
                                    .lock()
                                    .unwrap_or_else(|e| e.into_inner())
                                    .on_stop(stop_now, paused, |frames| {
                                        send_silence_blocking(&sys.tx, frames)
                                    });
                            }
                            stop = true;
                            break;
                        }
                        Ok(AudioCommand::Pause) => {
                            let pause_now = Instant::now();
                            let _ = mic_recovery
                                .lock()
                                .unwrap_or_else(|e| e.into_inner())
                                .on_pause(pause_now, |frames| {
                                    try_send_silence(&mic_worker.tx, frames)
                                });
                            if let Some(ref sys) = sys_worker {
                                let _ = sys_recovery
                                    .lock()
                                    .unwrap_or_else(|e| e.into_inner())
                                    .on_pause(pause_now, |frames| {
                                        try_send_silence(&sys.tx, frames)
                                    });
                            }
                            is_paused.store(true, Ordering::Release);
                            let _ = event_tx.send(InternalAudioEvent::Paused);
                        }
                        Ok(AudioCommand::Resume) => {
                            let resume_now = Instant::now();
                            mic_recovery
                                .lock()
                                .unwrap_or_else(|e| e.into_inner())
                                .on_resume(resume_now);
                            sys_recovery
                                .lock()
                                .unwrap_or_else(|e| e.into_inner())
                                .on_resume(resume_now);
                            is_paused.store(false, Ordering::Release);
                            let _ = event_tx.send(InternalAudioEvent::Resumed);
                        }
                        Ok(AudioCommand::SwitchMic(_)) => {}
                        Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
                            let tick_now = Instant::now();
                            let paused = is_paused.load(Ordering::Acquire);
                            let _ = mic_recovery
                                .lock()
                                .unwrap_or_else(|e| e.into_inner())
                                .on_tick(
                                    tick_now,
                                    paused,
                                    StreamCountersSnapshot::default(),
                                    |frames| try_send_silence(&mic_worker.tx, frames),
                                );
                            if let Some(ref sys) = sys_worker {
                                let _ = sys_recovery
                                    .lock()
                                    .unwrap_or_else(|e| e.into_inner())
                                    .on_tick(
                                        tick_now,
                                        paused,
                                        StreamCountersSnapshot::default(),
                                        |frames| try_send_silence(&sys.tx, frames),
                                    );
                            }
                            waited += 1;
                        }
                    }
                }
                if stop {
                    break Ok(());
                }
                if waited >= 20 {
                    let _ = event_tx.send(InternalAudioEvent::PipeWireDisconnected);
                }
            }
        }
    };

    // Finalize and capture any error reported by the worker (including WavWriter
    // finalization errors). Thread panics take second seat to the worker's own
    // error message because it is more specific.
    let mic_result = mic_worker.finalize();
    let sys_result = if let Some(worker) = sys_worker {
        Some(worker.finalize())
    } else {
        None
    };

    let mut finalize_error: Option<String> = None;
    if let Err(e) = mic_result {
        finalize_error = Some(e);
    }
    if let Some(Err(e)) = sys_result {
        finalize_error = match finalize_error {
            Some(existing) => Some(format!("{}; system: {}", existing, e)),
            None => Some(e),
        };
    }

    match result {
        Ok(()) => {
            if let Some(msg) = finalize_error {
                return Err(msg);
            }
            Ok(())
        }
        Err(e) => {
            if let Some(msg) = finalize_error {
                return Err(format!("{}; finalize error: {}", e, msg));
            }
            Err(e)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::mpsc::channel;
    use std::time::Duration;

    static TEST_ID: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

    #[cfg(not(feature = "real-audio"))]
    fn test_config() -> RecordingConfig {
        let id = TEST_ID.fetch_add(1, Ordering::SeqCst);
        let output_dir = std::env::temp_dir()
            .join(format!("quinoa_audio_session_test_{}", id))
            .to_string_lossy()
            .to_string();
        let _ = std::fs::create_dir_all(&output_dir);
        RecordingConfig::new(output_dir, None, false, None, None, None)
    }

    #[cfg(not(feature = "real-audio"))]
    #[test]
    fn test_stop_returns_ok_for_clean_mock_session() {
        let mut session = start_recording_impl(test_config()).unwrap();
        std::thread::sleep(Duration::from_millis(50));
        assert!(session.shutdown_sync().is_none());
        assert!(session.command_tx.is_none());
        assert!(session.thread_handle.is_none());
    }

    #[test]
    fn test_stop_propagates_thread_error() {
        let (tx, _rx) = channel::<AudioCommand>();
        let (_event_tx, event_rx) = channel::<InternalAudioEvent>();
        let handle = thread::spawn(|| Err::<(), String>("encoder finalize failed".into()));
        let mut session = RecordingSession {
            command_tx: Some(tx),
            event_rx: Some(Mutex::new(event_rx)),
            thread_handle: Some(handle),
            pending_events: Vec::new(),
            follow_system_default: Arc::new(AtomicBool::new(true)),
        };
        assert!(session.shutdown_sync().is_some());
    }

    #[test]
    fn test_stop_raises_queued_event_error() {
        let (tx, _rx) = channel::<AudioCommand>();
        let (event_tx, event_rx) = channel::<InternalAudioEvent>();
        let _ = event_tx.send(InternalAudioEvent::Error("mic exploded".into()));
        drop(event_tx);
        let handle = thread::spawn(|| Ok::<(), String>(()));
        let mut session = RecordingSession {
            command_tx: Some(tx),
            event_rx: Some(Mutex::new(event_rx)),
            thread_handle: Some(handle),
            pending_events: Vec::new(),
            follow_system_default: Arc::new(AtomicBool::new(true)),
        };
        assert!(session.shutdown_sync().is_some());
    }

    #[test]
    fn test_drop_signals_cleanup_without_blocking() {
        let (tx, rx) = channel::<AudioCommand>();
        let (_event_tx, event_rx) = channel::<InternalAudioEvent>();
        let stopped = Arc::new(AtomicBool::new(false));
        let stopped_clone = stopped.clone();
        let handle = thread::spawn(move || loop {
            match rx.recv_timeout(Duration::from_millis(50)) {
                Ok(AudioCommand::Stop) => {
                    stopped_clone.store(true, Ordering::Relaxed);
                    break Ok::<(), String>(());
                }
                Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => break Ok(()),
                _ => {}
            }
        });
        {
            let session = RecordingSession {
                command_tx: Some(tx),
                event_rx: Some(Mutex::new(event_rx)),
                thread_handle: Some(handle),
                pending_events: Vec::new(),
                follow_system_default: Arc::new(AtomicBool::new(true)),
            };
            let start = std::time::Instant::now();
            drop(session);
            // Drop must not synchronously join the audio thread.
            assert!(start.elapsed() < Duration::from_millis(100));
        }
        let deadline = std::time::Instant::now() + Duration::from_secs(2);
        while !stopped.load(Ordering::Relaxed) && std::time::Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(stopped.load(Ordering::Relaxed));
    }

    #[test]
    fn test_shutdown_sync_is_idempotent() {
        let session = RecordingSession {
            command_tx: None,
            event_rx: None,
            thread_handle: None,
            pending_events: Vec::new(),
            follow_system_default: Arc::new(AtomicBool::new(true)),
        };
        // Cannot mutate a moved value, so use a helper closure.
        let mut session = session;
        assert!(session.shutdown_sync().is_none());
    }

    #[test]
    fn test_shutdown_sync_returns_queued_event_error() {
        let (tx, _rx) = channel::<AudioCommand>();
        let (event_tx, event_rx) = channel::<InternalAudioEvent>();
        let _ = event_tx.send(InternalAudioEvent::Error("mic exploded".into()));
        drop(event_tx);
        let handle = thread::spawn(|| Ok::<(), String>(()));
        let mut session = RecordingSession {
            command_tx: Some(tx),
            event_rx: Some(Mutex::new(event_rx)),
            thread_handle: Some(handle),
            pending_events: Vec::new(),
            follow_system_default: Arc::new(AtomicBool::new(true)),
        };
        let err = session.shutdown_sync().expect("expected queued error");
        assert!(err.contains("mic exploded"));
    }

    #[test]
    fn test_shutdown_sync_prefers_thread_error() {
        let (tx, _rx) = channel::<AudioCommand>();
        let (event_tx, event_rx) = channel::<InternalAudioEvent>();
        let _ = event_tx.send(InternalAudioEvent::Error("queued".into()));
        drop(event_tx);
        let handle = thread::spawn(|| Err::<(), String>("thread died".into()));
        let mut session = RecordingSession {
            command_tx: Some(tx),
            event_rx: Some(Mutex::new(event_rx)),
            thread_handle: Some(handle),
            pending_events: Vec::new(),
            follow_system_default: Arc::new(AtomicBool::new(true)),
        };
        let err = session.shutdown_sync().expect("expected error");
        assert!(err.contains("thread died"), "unexpected error: {}", err);
    }

    #[test]
    fn test_stopped_event_pollable_after_shutdown() {
        let (tx, rx) = channel::<AudioCommand>();
        let (event_tx, event_rx) = channel::<InternalAudioEvent>();
        let stopped_event_tx = event_tx.clone();
        let handle = thread::spawn(move || loop {
            match rx.recv_timeout(Duration::from_millis(50)) {
                Ok(AudioCommand::Stop) => {
                    let _ = stopped_event_tx.send(InternalAudioEvent::Stopped);
                    break Ok::<(), String>(());
                }
                Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => break Ok(()),
                _ => {}
            }
        });
        let mut session = RecordingSession {
            command_tx: Some(tx),
            event_rx: Some(Mutex::new(event_rx)),
            thread_handle: Some(handle),
            pending_events: Vec::new(),
            follow_system_default: Arc::new(AtomicBool::new(true)),
        };
        assert!(session.shutdown_sync().is_none());
        let events = session.poll_events().unwrap();
        assert!(
            events.iter().any(|e| e.type_ == "stopped"),
            "Stopped event should remain pollable after stop/shutdown"
        );
    }

    #[test]
    fn test_encoder_worker_finalize_ok() {
        let id = TEST_ID.fetch_add(1, Ordering::SeqCst);
        let path = std::env::temp_dir().join(format!("quinoa_worker_ok_{}.wav", id));
        let worker = EncoderWorker::new(path.clone());
        worker
            .tx
            .try_send(EncoderMessage::Init {
                sample_rate: 48000,
                channels: 1,
                format_accepted: Arc::new(AtomicBool::new(false)),
            })
            .unwrap();
        worker
            .tx
            .try_send(EncoderMessage::Write(vec![1000i16; 1024]))
            .unwrap();
        assert!(worker.finalize().is_ok());

        let reader = hound::WavReader::open(&path).unwrap();
        assert_eq!(reader.spec().sample_rate, 48000);
        assert_eq!(reader.spec().channels, 1);
    }

    #[test]
    fn test_encoder_worker_propagates_init_error() {
        let id = TEST_ID.fetch_add(1, Ordering::SeqCst);
        let path = std::env::temp_dir().join(format!("quinoa_worker_bad_{}", id));
        std::fs::create_dir_all(&path).unwrap();
        let worker = EncoderWorker::new(path);
        worker
            .tx
            .try_send(EncoderMessage::Init {
                sample_rate: 48000,
                channels: 2,
                format_accepted: Arc::new(AtomicBool::new(false)),
            })
            .unwrap();
        std::thread::sleep(Duration::from_millis(50));
        let result = worker.finalize();
        assert!(result.is_err());
        let err = result.unwrap_err();
        assert!(err.contains("Encoder init failed") || err.contains("WAV"));
    }

    #[test]
    fn test_encoder_worker_format_change_error() {
        let id = TEST_ID.fetch_add(1, Ordering::SeqCst);
        let path = std::env::temp_dir().join(format!("quinoa_worker_fmt_{}.wav", id));
        let worker = EncoderWorker::new(path);
        worker
            .tx
            .try_send(EncoderMessage::Init {
                sample_rate: 48000,
                channels: 2,
                format_accepted: Arc::new(AtomicBool::new(false)),
            })
            .unwrap();
        worker
            .tx
            .try_send(EncoderMessage::Init {
                sample_rate: 48000,
                channels: 1,
                format_accepted: Arc::new(AtomicBool::new(false)),
            })
            .unwrap();
        let result = worker.finalize();
        assert!(result.is_err());
        assert!(result.unwrap_err().contains("format changed"));
    }

    #[test]
    fn test_encoder_worker_sets_format_accepted_ack() {
        let id = TEST_ID.fetch_add(1, Ordering::SeqCst);
        let path = std::env::temp_dir().join(format!("quinoa_worker_ack_{}.wav", id));
        let worker = EncoderWorker::new(path);
        let ack = Arc::new(AtomicBool::new(false));
        worker
            .tx
            .try_send(EncoderMessage::Init {
                sample_rate: 48000,
                channels: 1,
                format_accepted: ack.clone(),
            })
            .unwrap();
        worker
            .tx
            .try_send(EncoderMessage::Write(vec![0i16; 64]))
            .unwrap();
        std::thread::sleep(Duration::from_millis(50));
        assert!(
            ack.load(Ordering::Acquire),
            "format_accepted ack was not set"
        );
        assert!(worker.finalize().is_ok());
    }

    #[cfg(feature = "real-audio")]
    #[test]
    fn test_mic_handoff_seam_allows_deactivated_old() {
        let old = AtomicBool::new(false);
        let new = AtomicBool::new(false);
        assert_mic_handoff_seam(Some(&old), &new);
    }

    #[cfg(feature = "real-audio")]
    #[test]
    #[should_panic(expected = "old mic stream must be deactivated")]
    fn test_mic_handoff_seam_panics_when_old_ready() {
        let old = AtomicBool::new(true);
        let new = AtomicBool::new(false);
        assert_mic_handoff_seam(Some(&old), &new);
    }

    #[test]
    fn test_mic_routing_mode_follow_default_vs_manual() {
        assert_eq!(
            MicRoutingMode::from_device_id(None),
            MicRoutingMode::FollowSystemDefault
        );
        assert_eq!(
            MicRoutingMode::from_device_id(Some("")),
            MicRoutingMode::FollowSystemDefault
        );
        assert_eq!(
            MicRoutingMode::from_device_id(Some("   ")),
            MicRoutingMode::FollowSystemDefault
        );
        assert!(MicRoutingMode::FollowSystemDefault.is_follow_system_default());
        assert_eq!(MicRoutingMode::FollowSystemDefault.target_object(), None);

        let manual = MicRoutingMode::from_device_id(Some("alsa_input.usb-mic"));
        assert_eq!(
            manual,
            MicRoutingMode::Manual("alsa_input.usb-mic".to_string())
        );
        assert!(!manual.is_follow_system_default());
        assert_eq!(manual.target_object(), Some("alsa_input.usb-mic"));
    }

    #[test]
    fn test_audio_event_track_health_conversion() {
        let disc = AudioEvent::from(InternalAudioEvent::TrackDisconnected {
            track: TrackKind::Mic,
            device_id: Some("bt_headset".to_string()),
            reason: Some("profile switch".to_string()),
        });
        assert_eq!(disc.type_, "track_disconnected");
        assert_eq!(disc.track.as_deref(), Some("mic"));
        assert_eq!(disc.connected, Some(false));
        assert_eq!(disc.device_id.as_deref(), Some("bt_headset"));
        assert_eq!(disc.message.as_deref(), Some("profile switch"));

        let conn = AudioEvent::from(InternalAudioEvent::TrackConnected {
            track: TrackKind::System,
            device_id: Some("default_sink.monitor".to_string()),
        });
        assert_eq!(conn.type_, "track_connected");
        assert_eq!(conn.track.as_deref(), Some("system"));
        assert_eq!(conn.connected, Some(true));
        assert_eq!(conn.device_id.as_deref(), Some("default_sink.monitor"));
        assert_eq!(conn.message, None);
    }

    #[test]
    fn test_track_recovery_state_pads_exact_silence_frames_and_respects_pause() {
        let mut recovery = TrackRecoveryController::new(48000);
        let t0 = Instant::now();

        assert!(recovery.is_connected());
        assert_eq!(
            recovery
                .on_tick(t0, false, StreamCountersSnapshot::default(), |_| Ok(()))
                .flushed_frames,
            0
        );

        // Transition to disconnected
        assert!(recovery.on_stream_disconnected(t0));
        assert!(!recovery.is_connected());
        // Duplicate disconnect is a no-op
        assert!(!recovery.on_stream_disconnected(t0 + Duration::from_millis(10)));

        // Advance 100ms unpaused -> 4800 frames at 48kHz
        let t1 = t0 + Duration::from_millis(100);
        assert_eq!(
            recovery
                .on_tick(t1, false, StreamCountersSnapshot::default(), |_| Ok(()))
                .flushed_frames,
            4800
        );

        // Advance 200ms while paused -> 0 silence frames, clock advances
        let t2 = t1 + Duration::from_millis(200);
        assert_eq!(
            recovery
                .on_tick(t2, true, StreamCountersSnapshot::default(), |_| Ok(()))
                .flushed_frames,
            0
        );

        // Advance 50ms unpaused and re-attach -> flushes remaining 2400 frames
        let t3 = t2 + Duration::from_millis(50);
        let (reattached, flush_frames) =
            recovery.on_stream_connected(t3, false, |_| Ok(())).unwrap();
        assert!(reattached);
        assert_eq!(flush_frames, 2400);
        assert!(recovery.is_connected());
    }

    #[cfg(not(feature = "real-audio"))]
    #[test]
    fn test_mock_session_switch_mic_failure_reverts_follow_system_default() {
        let mut session = start_recording_impl(test_config()).unwrap();
        assert!(session.is_follow_system_default());

        session.simulate_next_mic_switch_failure().unwrap();
        session
            .switch_mic(Some("missing_usb_mic".to_string()))
            .unwrap();

        let deadline = Instant::now() + Duration::from_secs(2);
        let mut saw_failed = false;
        while Instant::now() < deadline && !saw_failed {
            for ev in session.poll_events().unwrap() {
                if ev.type_ == "mic_switch_failed" {
                    saw_failed = true;
                }
            }
            if !saw_failed {
                std::thread::sleep(Duration::from_millis(10));
            }
        }
        assert!(saw_failed, "expected mic_switch_failed event");
        assert!(
            session.is_follow_system_default(),
            "follow_system_default must revert to true after failed switch to manual mic"
        );
        assert!(session.shutdown_sync().is_none());
    }

    #[test]
    fn test_encoder_worker_writes_silence_frames_mid_stream() {
        let id = TEST_ID.fetch_add(1, Ordering::SeqCst);
        let path = std::env::temp_dir().join(format!("quinoa_worker_silence_{}.wav", id));
        let _ = std::fs::remove_file(&path);
        let worker = EncoderWorker::new(path.clone());
        let ack = Arc::new(AtomicBool::new(false));
        worker
            .tx
            .send(EncoderMessage::Init {
                sample_rate: 48000,
                channels: 1,
                format_accepted: ack,
            })
            .unwrap();
        worker
            .tx
            .send(EncoderMessage::Write(vec![1500i16; 10]))
            .unwrap();
        worker
            .tx
            .send(EncoderMessage::WriteSilence { frames: 480 })
            .unwrap();
        worker
            .tx
            .send(EncoderMessage::Write(vec![-1500i16; 10]))
            .unwrap();
        assert!(worker.finalize().is_ok());

        let mut reader = hound::WavReader::open(&path).unwrap();
        assert_eq!(reader.spec().sample_rate, 48000);
        assert_eq!(reader.spec().channels, 1);
        let samples: Vec<i16> = reader.samples::<i16>().map(|s| s.unwrap()).collect();
        assert_eq!(samples.len(), 500);
        assert!(samples[..10].iter().all(|&s| s == 1500));
        assert!(samples[10..490].iter().all(|&s| s == 0));
        assert!(samples[490..].iter().all(|&s| s == -1500));
    }

    #[cfg(not(feature = "real-audio"))]
    #[test]
    fn test_mock_session_follow_default_dropout_pads_silence_and_reattaches() {
        let id = TEST_ID.fetch_add(1, Ordering::SeqCst);
        let output_dir = std::env::temp_dir().join(format!("quinoa_dropout_rust_{}", id));
        let _ = std::fs::remove_dir_all(&output_dir);
        let config = RecordingConfig::new(
            output_dir.to_string_lossy().to_string(),
            None, // Follow System Default
            true,
            Some(48000),
            Some(1),
            Some(2),
        );

        let mut session = start_recording_impl(config).unwrap();
        assert!(session.is_follow_system_default());

        // Let initial audio frames write
        std::thread::sleep(Duration::from_millis(120));
        session
            .simulate_track_dropout(
                "mic".to_string(),
                Some("bluetooth profile flip".to_string()),
            )
            .unwrap();
        // Let silence frames pad during dropout
        std::thread::sleep(Duration::from_millis(150));
        session
            .simulate_track_reattach("mic".to_string(), Some("mock_bt_hfp".to_string()))
            .unwrap();
        // Let post-reattach audio write
        std::thread::sleep(Duration::from_millis(120));

        assert!(session.shutdown_sync().is_none());

        let events = session.poll_events().unwrap();
        assert!(events.iter().any(|e| {
            e.type_ == "track_disconnected"
                && e.track.as_deref() == Some("mic")
                && e.connected == Some(false)
                && e.message.as_deref() == Some("bluetooth profile flip")
        }));
        assert!(events.iter().any(|e| {
            e.type_ == "track_connected"
                && e.track.as_deref() == Some("mic")
                && e.connected == Some(true)
                && e.device_id.as_deref() == Some("mock_bt_hfp")
        }));

        // Verify microphone.wav is valid, uncorrupted, has non-zero audio before & after
        // and a contiguous zero-padded silence block in the middle.
        let mut mic_reader = hound::WavReader::open(output_dir.join("microphone.wav")).unwrap();
        assert_eq!(mic_reader.spec().sample_rate, 48000);
        assert_eq!(mic_reader.spec().channels, 1);
        let samples: Vec<i16> = mic_reader.samples::<i16>().map(|s| s.unwrap()).collect();
        assert!(samples.len() > 4800, "expected >100ms of mic samples");
        let first_zero = samples
            .iter()
            .position(|&s| s == 0)
            .expect("expected silence gap");
        let last_zero = samples
            .iter()
            .rposition(|&s| s == 0)
            .expect("expected silence gap");
        assert!(first_zero > 0, "expected non-zero audio before dropout");
        assert!(
            last_zero + 1 < samples.len(),
            "expected non-zero audio after reattach"
        );
        assert!(
            samples[first_zero..=last_zero].iter().all(|&s| s == 0),
            "expected contiguous silence during dropout"
        );
        // At least ~80ms (3840 frames) of silence padded during the 150ms dropout
        assert!(last_zero - first_zero + 1 >= 3840);

        // Verify system.wav is also valid stereo 48kHz
        let sys_reader = hound::WavReader::open(output_dir.join("system.wav")).unwrap();
        assert_eq!(sys_reader.spec().sample_rate, 48000);
        assert_eq!(sys_reader.spec().channels, 2);
        assert!(sys_reader.len() > 9600);
    }

    #[cfg(not(feature = "real-audio"))]
    #[test]
    fn test_mock_session_manual_override_ignores_default_mic_change() {
        let id = TEST_ID.fetch_add(1, Ordering::SeqCst);
        let output_dir = std::env::temp_dir().join(format!("quinoa_manual_rust_{}", id));
        let _ = std::fs::remove_dir_all(&output_dir);
        let config = RecordingConfig::new(
            output_dir.to_string_lossy().to_string(),
            Some("usb_mic_pinned".to_string()),
            true,
            Some(48000),
            Some(1),
            Some(2),
        );

        let mut session = start_recording_impl(config).unwrap();
        assert!(!session.is_follow_system_default());

        std::thread::sleep(Duration::from_millis(80));
        // Default mic changes, but manual override should ignore it
        session
            .simulate_default_device_change("mic".to_string(), "bt_default_mic".to_string())
            .unwrap();
        // Default sink monitor changes; system track always follows system default
        session
            .simulate_default_device_change(
                "system".to_string(),
                "bt_headphones.monitor".to_string(),
            )
            .unwrap();
        std::thread::sleep(Duration::from_millis(80));

        assert!(session.shutdown_sync().is_none());
        let events = session.poll_events().unwrap();
        assert!(
            !events.iter().any(|e| {
                e.type_ == "track_connected"
                    && e.track.as_deref() == Some("mic")
                    && e.device_id.as_deref() == Some("bt_default_mic")
            }),
            "manual mic override must not follow system default mic changes"
        );
        assert!(
            events.iter().any(|e| {
                e.type_ == "track_connected"
                    && e.track.as_deref() == Some("system")
                    && e.device_id.as_deref() == Some("bt_headphones.monitor")
            }),
            "system track should follow default sink monitor changes"
        );
    }
}
