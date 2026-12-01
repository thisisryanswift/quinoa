use std::collections::HashMap;
use std::sync::mpsc::{Receiver, RecvTimeoutError, TryRecvError};
use std::time::{Duration, Instant};

#[cfg(feature = "real-audio")]
use pyo3::prelude::*;
#[cfg(feature = "real-audio")]
use std::cell::{Cell, RefCell};
#[cfg(feature = "real-audio")]
use std::rc::Rc;
#[cfg(feature = "real-audio")]
use std::sync::mpsc::{channel, Sender};
#[cfg(feature = "real-audio")]
use std::sync::Mutex;
#[cfg(feature = "real-audio")]
use std::thread;

#[cfg(feature = "real-audio")]
use pipewire as pw;
#[cfg(feature = "real-audio")]
use pipewire::context::ContextRc;
#[cfg(feature = "real-audio")]
use pipewire::main_loop::MainLoopRc;

#[cfg(feature = "real-audio")]
use crate::DeviceMonitor;
use crate::{DeviceEvent, StreamEvent};

/// Subset of PipeWire registry node properties inspected by `RegistryTracker`.
#[derive(Clone, Debug, Default)]
pub struct NodeProps<'a> {
    pub media_class: Option<&'a str>,
    pub node_name: Option<&'a str>,
    pub node_description: Option<&'a str>,
    pub node_nick: Option<&'a str>,
    pub application_name: Option<&'a str>,
    pub media_name: Option<&'a str>,
    pub application_process_id: Option<u32>,
    pub stream_monitor: Option<&'a str>,
}

/// Unified event produced by `RegistryTracker`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum MonitorEvent {
    Device(DeviceEvent),
    Stream(StreamEvent),
}

#[derive(Clone, Debug)]
enum TrackedGlobal {
    Device {
        device_id: String,
        device_name: String,
    },
    InputStream {
        application_name: Option<String>,
        node_name: Option<String>,
        media_name: Option<String>,
    },
}

fn non_empty(value: Option<&str>) -> Option<&str> {
    value.filter(|s| !s.trim().is_empty())
}

fn is_quinoa_identifier(value: Option<&str>) -> bool {
    match non_empty(value) {
        Some(v) => {
            let lower = v.trim().to_ascii_lowercase();
            lower == "quinoa" || lower.starts_with("quinoa-") || lower.starts_with("quinoa_")
        }
        None => false,
    }
}

fn is_stream_monitor(value: Option<&str>) -> bool {
    match non_empty(value) {
        Some(v) => matches!(v.trim().to_ascii_lowercase().as_str(), "true" | "1"),
        None => false,
    }
}

/// Pure, PipeWire-independent tracker mapping registry global IDs to tracked audio nodes.
pub struct RegistryTracker {
    self_pid: Option<u32>,
    tracked: HashMap<u32, TrackedGlobal>,
}

impl RegistryTracker {
    pub fn new(self_pid: Option<u32>) -> Self {
        Self {
            self_pid,
            tracked: HashMap::new(),
        }
    }

    fn is_self_stream(&self, props: &NodeProps<'_>) -> bool {
        if let (Some(own_pid), Some(stream_pid)) = (self.self_pid, props.application_process_id) {
            if own_pid == stream_pid {
                return true;
            }
        }
        is_quinoa_identifier(props.node_name)
            || is_quinoa_identifier(props.application_name)
            || is_quinoa_identifier(props.media_name)
    }

    pub fn handle_global_added(
        &mut self,
        global_id: u32,
        props: &NodeProps<'_>,
    ) -> Option<MonitorEvent> {
        let media_class = props.media_class?;
        if media_class == "Audio/Source" || media_class == "Audio/Sink" {
            let device_name = non_empty(props.node_description)
                .or_else(|| non_empty(props.node_nick))
                .or_else(|| non_empty(props.node_name))
                .unwrap_or("Unknown Device")
                .to_string();

            let device_id = non_empty(props.node_name)
                .map(str::to_string)
                .unwrap_or_else(|| global_id.to_string());

            self.tracked.insert(
                global_id,
                TrackedGlobal::Device {
                    device_id: device_id.clone(),
                    device_name: device_name.clone(),
                },
            );

            return Some(MonitorEvent::Device(DeviceEvent {
                type_: "added".to_string(),
                device_id: Some(device_id),
                device_name: Some(device_name),
            }));
        }

        if media_class == "Stream/Input/Audio" {
            if self.is_self_stream(props) || is_stream_monitor(props.stream_monitor) {
                return None;
            }

            let application_name = non_empty(props.application_name).map(str::to_string);
            let node_name = non_empty(props.node_name).map(str::to_string);
            let media_name = non_empty(props.media_name).map(str::to_string);

            self.tracked.insert(
                global_id,
                TrackedGlobal::InputStream {
                    application_name: application_name.clone(),
                    node_name: node_name.clone(),
                    media_name: media_name.clone(),
                },
            );

            return Some(MonitorEvent::Stream(StreamEvent {
                type_: "stream_started".to_string(),
                stream_id: global_id,
                application_name,
                node_name,
                media_name,
            }));
        }

        None
    }

    pub fn handle_global_removed(&mut self, global_id: u32) -> Option<MonitorEvent> {
        match self.tracked.remove(&global_id)? {
            TrackedGlobal::Device {
                device_id,
                device_name,
            } => Some(MonitorEvent::Device(DeviceEvent {
                type_: "removed".to_string(),
                device_id: Some(device_id),
                device_name: Some(device_name),
            })),
            TrackedGlobal::InputStream {
                application_name,
                node_name,
                media_name,
            } => Some(MonitorEvent::Stream(StreamEvent {
                type_: "stream_ended".to_string(),
                stream_id: global_id,
                application_name,
                node_name,
                media_name,
            })),
        }
    }

    /// Clear all tracked registry globals after a PipeWire disconnect/restart
    /// and synthesize `stream_ended` events for previously active input streams
    /// so downstream Call detection does not retain stale streams.
    #[cfg_attr(not(feature = "real-audio"), allow(dead_code))]
    pub fn clear_stale(&mut self) -> Vec<StreamEvent> {
        let mut ended_streams = Vec::new();
        for (global_id, entry) in self.tracked.drain() {
            if let TrackedGlobal::InputStream {
                application_name,
                node_name,
                media_name,
            } = entry
            {
                ended_streams.push(StreamEvent {
                    type_: "stream_ended".to_string(),
                    stream_id: global_id,
                    application_name,
                    node_name,
                    media_name,
                });
            }
        }
        ended_streams
    }
}

#[cfg_attr(not(feature = "real-audio"), allow(dead_code))]
const INITIAL_RECONNECT_BACKOFF: Duration = Duration::from_millis(500);
#[cfg_attr(not(feature = "real-audio"), allow(dead_code))]
const MAX_RECONNECT_BACKOFF: Duration = Duration::from_secs(10);

#[derive(Clone, Debug, PartialEq, Eq)]
#[cfg_attr(not(feature = "real-audio"), allow(dead_code))]
enum MonitorSessionOutcome {
    Stopped,
    Disconnected(String),
}

#[cfg_attr(not(feature = "real-audio"), allow(dead_code))]
fn next_backoff(current: Duration, max: Duration) -> Duration {
    current.saturating_mul(2).min(max)
}

/// Wait up to `delay`, waking immediately if `stop_rx` receives a stop signal
/// or its sender disconnects. Returns `true` when the loop should exit.
#[cfg_attr(not(feature = "real-audio"), allow(dead_code))]
fn wait_for_reconnect_or_stop(stop_rx: &Receiver<()>, delay: Duration) -> bool {
    match stop_rx.recv_timeout(delay) {
        Ok(()) | Err(RecvTimeoutError::Disconnected) => true,
        Err(RecvTimeoutError::Timeout) => false,
    }
}

#[cfg_attr(not(feature = "real-audio"), allow(dead_code))]
fn run_monitor_loop<F>(
    stop_rx: &Receiver<()>,
    initial_backoff: Duration,
    max_backoff: Duration,
    mut run_once: F,
) where
    F: FnMut(&Receiver<()>) -> MonitorSessionOutcome,
{
    let mut backoff = initial_backoff;
    loop {
        match stop_rx.try_recv() {
            Ok(()) | Err(TryRecvError::Disconnected) => return,
            Err(TryRecvError::Empty) => {}
        }

        let started_at = Instant::now();
        match run_once(stop_rx) {
            MonitorSessionOutcome::Stopped => return,
            MonitorSessionOutcome::Disconnected(_reason) => {
                // Reset backoff if the connection was healthy before dropping.
                if started_at.elapsed() >= max_backoff {
                    backoff = initial_backoff;
                }
                if wait_for_reconnect_or_stop(stop_rx, backoff) {
                    return;
                }
                backoff = next_backoff(backoff, max_backoff);
            }
        }
    }
}

#[cfg(feature = "real-audio")]
pub fn start_monitoring() -> PyResult<DeviceMonitor> {
    let (event_tx, event_rx) = channel();
    let (stream_tx, stream_rx) = channel();
    let (stop_tx, stop_rx) = channel();

    let handle = thread::spawn(move || {
        run_monitor_thread(event_tx, stream_tx, stop_rx);
    });

    Ok(DeviceMonitor {
        event_rx: Some(Mutex::new(event_rx)),
        stream_event_rx: Some(Mutex::new(stream_rx)),
        thread_handle: Some(handle),
        stop_tx: Some(stop_tx),
    })
}

#[cfg(feature = "real-audio")]
fn run_monitor_thread(
    event_tx: Sender<DeviceEvent>,
    stream_tx: Sender<StreamEvent>,
    stop_rx: Receiver<()>,
) {
    pw::init();

    let stop_rx = Rc::new(stop_rx);
    let mut had_disconnect = false;

    run_monitor_loop(
        &stop_rx,
        INITIAL_RECONNECT_BACKOFF,
        MAX_RECONNECT_BACKOFF,
        |_| {
            let outcome = run_pipewire_monitor_session(
                &event_tx,
                &stream_tx,
                Rc::clone(&stop_rx),
                had_disconnect,
            );
            if matches!(outcome, MonitorSessionOutcome::Disconnected(_)) {
                had_disconnect = true;
            }
            outcome
        },
    );
}

#[cfg(feature = "real-audio")]
fn run_pipewire_monitor_session(
    event_tx: &Sender<DeviceEvent>,
    stream_tx: &Sender<StreamEvent>,
    stop_rx: Rc<Receiver<()>>,
    is_reconnect: bool,
) -> MonitorSessionOutcome {
    let mainloop = match MainLoopRc::new(None) {
        Ok(ml) => ml,
        Err(e) => {
            return MonitorSessionOutcome::Disconnected(format!(
                "Failed to create main loop: {:?}",
                e
            ));
        }
    };
    let context = match ContextRc::new(&mainloop, None) {
        Ok(ctx) => ctx,
        Err(e) => {
            return MonitorSessionOutcome::Disconnected(format!(
                "Failed to create context: {:?}",
                e
            ));
        }
    };
    let core = match context.connect_rc(None) {
        Ok(core) => core,
        Err(e) => {
            return MonitorSessionOutcome::Disconnected(format!(
                "Failed to connect to core: {:?}",
                e
            ));
        }
    };
    let registry = match core.get_registry_rc() {
        Ok(reg) => reg,
        Err(e) => {
            return MonitorSessionOutcome::Disconnected(format!("Failed to get registry: {:?}", e));
        }
    };

    if is_reconnect {
        let _ = event_tx.send(DeviceEvent {
            type_: "reconnected".to_string(),
            device_id: None,
            device_name: None,
        });
    }

    let tracker = Rc::new(RefCell::new(RegistryTracker::new(Some(std::process::id()))));
    let tracker_add = Rc::clone(&tracker);
    let tracker_remove = Rc::clone(&tracker);

    let event_tx_add = event_tx.clone();
    let stream_tx_add = stream_tx.clone();
    let event_tx_remove = event_tx.clone();
    let stream_tx_remove = stream_tx.clone();

    let disconnect_reason: Rc<RefCell<Option<String>>> = Rc::new(RefCell::new(None));
    let disconnect_reason_core = Rc::clone(&disconnect_reason);
    let loop_for_error = mainloop.clone();

    let _core_listener = core
        .add_listener_local()
        .error(move |id, _seq, res, message| {
            if id == pw::core::PW_ID_CORE {
                *disconnect_reason_core.borrow_mut() =
                    Some(format!("PipeWire core error (res={}): {}", res, message));
                loop_for_error.quit();
            }
        })
        .register();

    // Listener for registry events
    let _listener = registry
        .add_listener_local()
        .global(move |global| {
            if let Some(props) = global.props {
                let node_props = NodeProps {
                    media_class: props.get("media.class"),
                    node_name: props.get("node.name"),
                    node_description: props.get("node.description"),
                    node_nick: props.get("node.nick"),
                    application_name: props.get("application.name"),
                    media_name: props.get("media.name"),
                    application_process_id: props
                        .get("application.process.id")
                        .and_then(|s| s.parse::<u32>().ok()),
                    stream_monitor: props.get("stream.monitor"),
                };
                if let Some(event) = tracker_add
                    .borrow_mut()
                    .handle_global_added(global.id, &node_props)
                {
                    match event {
                        MonitorEvent::Device(device_event) => {
                            let _ = event_tx_add.send(device_event);
                        }
                        MonitorEvent::Stream(stream_event) => {
                            let _ = stream_tx_add.send(stream_event);
                        }
                    }
                }
            }
        })
        .global_remove(move |id| {
            if let Some(event) = tracker_remove.borrow_mut().handle_global_removed(id) {
                match event {
                    MonitorEvent::Device(device_event) => {
                        let _ = event_tx_remove.send(device_event);
                    }
                    MonitorEvent::Stream(stream_event) => {
                        let _ = stream_tx_remove.send(stream_event);
                    }
                }
            }
        })
        .register();

    // Watchdog/Stop check
    let stop_requested = Rc::new(Cell::new(false));
    let stop_requested_timer = Rc::clone(&stop_requested);
    let stop_rx_timer = Rc::clone(&stop_rx);
    let loop_clone = mainloop.clone();
    let timer = mainloop
        .loop_()
        .add_timer(move |_| match stop_rx_timer.try_recv() {
            Ok(()) | Err(TryRecvError::Disconnected) => {
                stop_requested_timer.set(true);
                loop_clone.quit();
            }
            Err(TryRecvError::Empty) => {}
        });

    let timeout = Duration::from_millis(200);
    timer.update_timer(Some(timeout), Some(timeout));

    mainloop.run();

    if stop_requested.get() {
        return MonitorSessionOutcome::Stopped;
    }

    // Clear stale registry state and notify downstream Call detection that
    // previously tracked streams ended before reconnecting.
    for ended_stream in tracker.borrow_mut().clear_stale() {
        let _ = stream_tx.send(ended_stream);
    }
    let _ = event_tx.send(DeviceEvent {
        type_: "disconnected".to_string(),
        device_id: None,
        device_name: None,
    });

    let reason = disconnect_reason
        .borrow_mut()
        .take()
        .unwrap_or_else(|| "PipeWire monitor main loop exited unexpectedly".to_string());
    MonitorSessionOutcome::Disconnected(reason)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn device_remove_resolves_same_node_id_and_name_as_add() {
        let mut tracker = RegistryTracker::new(Some(9999));

        let props = NodeProps {
            media_class: Some("Audio/Source"),
            node_name: Some("alsa_input.usb-Blue_Yeti-00.analog-stereo"),
            node_description: Some("Blue Yeti Microphone"),
            node_nick: Some("Yeti"),
            application_name: None,
            media_name: None,
            application_process_id: None,
            stream_monitor: None,
        };

        let added = tracker.handle_global_added(42, &props);
        assert_eq!(
            added,
            Some(MonitorEvent::Device(DeviceEvent {
                type_: "added".to_string(),
                device_id: Some("alsa_input.usb-Blue_Yeti-00.analog-stereo".to_string()),
                device_name: Some("Blue Yeti Microphone".to_string()),
            }))
        );

        let removed = tracker.handle_global_removed(42);
        assert_eq!(
            removed,
            Some(MonitorEvent::Device(DeviceEvent {
                type_: "removed".to_string(),
                device_id: Some("alsa_input.usb-Blue_Yeti-00.analog-stereo".to_string()),
                device_name: Some("Blue Yeti Microphone".to_string()),
            }))
        );

        // Removing an untracked global ID must not emit a spurious event.
        assert_eq!(tracker.handle_global_removed(42), None);
        assert_eq!(tracker.handle_global_removed(999), None);
    }

    #[test]
    fn device_without_node_name_falls_back_to_global_id_consistently() {
        let mut tracker = RegistryTracker::new(Some(9999));

        let props = NodeProps {
            media_class: Some("Audio/Sink"),
            node_name: None,
            node_description: None,
            node_nick: Some("Desk Speakers"),
            application_name: None,
            media_name: None,
            application_process_id: None,
            stream_monitor: None,
        };

        let added = tracker.handle_global_added(77, &props);
        assert_eq!(
            added,
            Some(MonitorEvent::Device(DeviceEvent {
                type_: "added".to_string(),
                device_id: Some("77".to_string()),
                device_name: Some("Desk Speakers".to_string()),
            }))
        );

        let removed = tracker.handle_global_removed(77);
        assert_eq!(
            removed,
            Some(MonitorEvent::Device(DeviceEvent {
                type_: "removed".to_string(),
                device_id: Some("77".to_string()),
                device_name: Some("Desk Speakers".to_string()),
            }))
        );
    }

    #[test]
    fn external_input_stream_emits_started_and_ended_with_identity() {
        let mut tracker = RegistryTracker::new(Some(9999));

        let props = NodeProps {
            media_class: Some("Stream/Input/Audio"),
            node_name: Some("Chromium input"),
            node_description: None,
            node_nick: None,
            application_name: Some("Google Chrome"),
            media_name: Some("Google Meet - Weekly Sync"),
            application_process_id: Some(12345),
            stream_monitor: None,
        };

        let started = tracker.handle_global_added(105, &props);
        assert_eq!(
            started,
            Some(MonitorEvent::Stream(StreamEvent {
                type_: "stream_started".to_string(),
                stream_id: 105,
                application_name: Some("Google Chrome".to_string()),
                node_name: Some("Chromium input".to_string()),
                media_name: Some("Google Meet - Weekly Sync".to_string()),
            }))
        );

        let ended = tracker.handle_global_removed(105);
        assert_eq!(
            ended,
            Some(MonitorEvent::Stream(StreamEvent {
                type_: "stream_ended".to_string(),
                stream_id: 105,
                application_name: Some("Google Chrome".to_string()),
                node_name: Some("Chromium input".to_string()),
                media_name: Some("Google Meet - Weekly Sync".to_string()),
            }))
        );
    }

    #[test]
    fn non_input_audio_streams_are_ignored() {
        let mut tracker = RegistryTracker::new(Some(9999));

        for (id, media_class) in [
            (201, Some("Stream/Output/Audio")),
            (202, Some("Stream/Input/Video")),
            (203, Some("Audio/Duplex")),
            (204, None),
        ] {
            let props = NodeProps {
                media_class,
                node_name: Some("Firefox"),
                application_name: Some("Firefox"),
                media_name: Some("YouTube"),
                ..Default::default()
            };
            assert_eq!(tracker.handle_global_added(id, &props), None);
            assert_eq!(tracker.handle_global_removed(id), None);
        }
    }

    #[test]
    fn quinoa_own_capture_streams_are_excluded() {
        let mut tracker = RegistryTracker::new(Some(4242));

        let self_cases = [
            // Own mic stream by node.name
            (
                301,
                NodeProps {
                    media_class: Some("Stream/Input/Audio"),
                    node_name: Some("quinoa-mic"),
                    application_name: Some("python3"),
                    media_name: None,
                    application_process_id: Some(5555),
                    ..Default::default()
                },
            ),
            // Own system audio capture stream by node.name
            (
                302,
                NodeProps {
                    media_class: Some("Stream/Input/Audio"),
                    node_name: Some("quinoa-sys"),
                    application_name: Some("python3"),
                    media_name: None,
                    application_process_id: Some(5555),
                    ..Default::default()
                },
            ),
            // Own stream by application.name (case-insensitive)
            (
                303,
                NodeProps {
                    media_class: Some("Stream/Input/Audio"),
                    node_name: Some("custom-capture"),
                    application_name: Some("Quinoa"),
                    media_name: None,
                    application_process_id: Some(5555),
                    ..Default::default()
                },
            ),
            // Own stream by PID match
            (
                304,
                NodeProps {
                    media_class: Some("Stream/Input/Audio"),
                    node_name: Some("capture-stream"),
                    application_name: Some("python3"),
                    media_name: None,
                    application_process_id: Some(4242),
                    ..Default::default()
                },
            ),
            // Realistic pw_stream_new default: node.name is python3.12, application.name is None,
            // and the stream name lands in media.name ("quinoa-mic").
            (
                305,
                NodeProps {
                    media_class: Some("Stream/Input/Audio"),
                    node_name: Some("python3.12"),
                    application_name: None,
                    media_name: Some("quinoa-mic"),
                    application_process_id: None,
                    ..Default::default()
                },
            ),
            // Own system capture stream identified only by media.name ("quinoa-sys")
            (
                306,
                NodeProps {
                    media_class: Some("Stream/Input/Audio"),
                    node_name: Some("python3.12"),
                    application_name: Some("python3.12"),
                    media_name: Some("quinoa-sys"),
                    application_process_id: Some(5555),
                    ..Default::default()
                },
            ),
            // Case-insensitive quinoa* media.name
            (
                307,
                NodeProps {
                    media_class: Some("Stream/Input/Audio"),
                    node_name: Some("python3.12"),
                    application_name: None,
                    media_name: Some("Quinoa_monitor"),
                    application_process_id: None,
                    ..Default::default()
                },
            ),
        ];

        for (id, props) in self_cases {
            assert_eq!(
                tracker.handle_global_added(id, &props),
                None,
                "expected self stream {} to be excluded",
                id
            );
            assert_eq!(tracker.handle_global_removed(id), None);
        }

        // Another Python process's non-Quinoa input stream must still be detected.
        let external_python = NodeProps {
            media_class: Some("Stream/Input/Audio"),
            node_name: Some("python3.12"),
            application_name: None,
            media_name: Some("voice-assistant"),
            application_process_id: Some(7777),
            ..Default::default()
        };
        assert_eq!(
            tracker.handle_global_added(308, &external_python),
            Some(MonitorEvent::Stream(StreamEvent {
                type_: "stream_started".to_string(),
                stream_id: 308,
                application_name: None,
                node_name: Some("python3.12".to_string()),
                media_name: Some("voice-assistant".to_string()),
            }))
        );
    }

    #[test]
    fn stream_monitor_peak_meter_nodes_are_ignored() {
        let mut tracker = RegistryTracker::new(Some(9999));

        for (id, app, value) in [
            (401, "plasma-pa", "true"),
            (402, "PulseAudio Volume Control", "TRUE"),
            (403, "pavucontrol", "1"),
        ] {
            let props = NodeProps {
                media_class: Some("Stream/Input/Audio"),
                node_name: Some("Peak detect"),
                application_name: Some(app),
                media_name: Some("Peak detect"),
                application_process_id: Some(8888),
                stream_monitor: Some(value),
                ..Default::default()
            };
            assert_eq!(
                tracker.handle_global_added(id, &props),
                None,
                "expected peak-monitor stream {} ({}) to be ignored",
                id,
                value
            );
            assert_eq!(tracker.handle_global_removed(id), None);
        }

        // Explicit stream.monitor = "false" is a normal input stream and must still be tracked.
        let normal_props = NodeProps {
            media_class: Some("Stream/Input/Audio"),
            node_name: Some("Zoom"),
            application_name: Some("Zoom"),
            media_name: Some("Meeting"),
            application_process_id: Some(8889),
            stream_monitor: Some("false"),
            ..Default::default()
        };
        assert_eq!(
            tracker.handle_global_added(404, &normal_props),
            Some(MonitorEvent::Stream(StreamEvent {
                type_: "stream_started".to_string(),
                stream_id: 404,
                application_name: Some("Zoom".to_string()),
                node_name: Some("Zoom".to_string()),
                media_name: Some("Meeting".to_string()),
            }))
        );
    }

    #[test]
    fn clear_stale_resets_tracker_and_emits_stream_ended_for_active_streams() {
        let mut tracker = RegistryTracker::new(Some(9999));

        let mic_props = NodeProps {
            media_class: Some("Audio/Source"),
            node_name: Some("alsa_input.usb-Yeti"),
            node_description: Some("Blue Yeti"),
            ..Default::default()
        };
        assert!(tracker.handle_global_added(10, &mic_props).is_some());

        let chrome_props = NodeProps {
            media_class: Some("Stream/Input/Audio"),
            node_name: Some("Chromium input"),
            application_name: Some("Google Chrome"),
            media_name: Some("Google Meet"),
            application_process_id: Some(1111),
            ..Default::default()
        };
        assert!(tracker.handle_global_added(20, &chrome_props).is_some());

        let slack_props = NodeProps {
            media_class: Some("Stream/Input/Audio"),
            node_name: Some("slack-mic"),
            application_name: Some("Slack"),
            media_name: Some("Huddle"),
            application_process_id: Some(2222),
            ..Default::default()
        };
        assert!(tracker.handle_global_added(21, &slack_props).is_some());

        let mut ended = tracker.clear_stale();
        ended.sort_by_key(|ev| ev.stream_id);
        assert_eq!(
            ended,
            vec![
                StreamEvent {
                    type_: "stream_ended".to_string(),
                    stream_id: 20,
                    application_name: Some("Google Chrome".to_string()),
                    node_name: Some("Chromium input".to_string()),
                    media_name: Some("Google Meet".to_string()),
                },
                StreamEvent {
                    type_: "stream_ended".to_string(),
                    stream_id: 21,
                    application_name: Some("Slack".to_string()),
                    node_name: Some("slack-mic".to_string()),
                    media_name: Some("Huddle".to_string()),
                },
            ]
        );

        // Stale globals (devices and streams) are completely cleared.
        assert_eq!(tracker.handle_global_removed(10), None);
        assert_eq!(tracker.handle_global_removed(20), None);
        assert_eq!(tracker.handle_global_removed(21), None);
        assert!(tracker.clear_stale().is_empty());
    }

    #[test]
    fn reconnect_backoff_doubles_and_caps_at_maximum() {
        let max = Duration::from_secs(10);
        let mut delay = Duration::from_millis(500);
        let mut observed = Vec::new();
        for _ in 0..6 {
            observed.push(delay);
            delay = next_backoff(delay, max);
        }
        assert_eq!(
            observed,
            vec![
                Duration::from_millis(500),
                Duration::from_secs(1),
                Duration::from_secs(2),
                Duration::from_secs(4),
                Duration::from_secs(8),
                Duration::from_secs(10),
            ]
        );
        assert_eq!(next_backoff(delay, max), max);
    }

    #[test]
    fn reconnect_loop_retries_after_disconnect_and_stops_cleanly() {
        let (_stop_tx, stop_rx) = std::sync::mpsc::channel::<()>();
        let mut attempts = 0;

        run_monitor_loop(
            &stop_rx,
            Duration::from_millis(5),
            Duration::from_millis(20),
            |_rx| {
                attempts += 1;
                if attempts < 3 {
                    MonitorSessionOutcome::Disconnected(format!("attempt {} failed", attempts))
                } else {
                    MonitorSessionOutcome::Stopped
                }
            },
        );

        assert_eq!(attempts, 3);
    }

    #[test]
    fn reconnect_loop_wakes_immediately_when_stop_sent_during_backoff() {
        let (stop_tx, stop_rx) = std::sync::mpsc::channel::<()>();
        let mut attempts = 0;

        let started = Instant::now();
        run_monitor_loop(
            &stop_rx,
            Duration::from_secs(10),
            Duration::from_secs(10),
            |_rx| {
                attempts += 1;
                let tx = stop_tx.clone();
                std::thread::spawn(move || {
                    std::thread::sleep(Duration::from_millis(20));
                    let _ = tx.send(());
                });
                MonitorSessionOutcome::Disconnected("pipewire unavailable".to_string())
            },
        );

        assert_eq!(attempts, 1);
        assert!(
            started.elapsed() < Duration::from_secs(1),
            "expected cooperative stop during backoff, elapsed {:?}",
            started.elapsed()
        );
    }
}
