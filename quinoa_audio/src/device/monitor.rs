use std::collections::HashMap;

#[cfg(feature = "real-audio")]
use pyo3::prelude::*;
#[cfg(feature = "real-audio")]
use std::cell::RefCell;
#[cfg(feature = "real-audio")]
use std::rc::Rc;
#[cfg(feature = "real-audio")]
use std::sync::mpsc::{channel, Receiver, Sender};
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
        is_quinoa_identifier(props.node_name) || is_quinoa_identifier(props.application_name)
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
            if self.is_self_stream(props) {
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
}

#[cfg(feature = "real-audio")]
pub fn start_monitoring() -> PyResult<DeviceMonitor> {
    let (event_tx, event_rx) = channel();
    let (stream_tx, stream_rx) = channel();
    let (stop_tx, stop_rx) = channel();

    let handle = thread::spawn(move || {
        if let Err(e) = run_monitor_thread(event_tx, stream_tx, stop_rx) {
            eprintln!("Device monitor thread error: {}", e);
        }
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
) -> Result<(), String> {
    pw::init();

    let mainloop =
        MainLoopRc::new(None).map_err(|e| format!("Failed to create main loop: {:?}", e))?;
    let context = ContextRc::new(&mainloop, None)
        .map_err(|e| format!("Failed to create context: {:?}", e))?;
    let core = context
        .connect_rc(None)
        .map_err(|e| format!("Failed to connect to core: {:?}", e))?;
    let registry = core
        .get_registry_rc()
        .map_err(|e| format!("Failed to get registry: {:?}", e))?;

    let tracker = Rc::new(RefCell::new(RegistryTracker::new(Some(std::process::id()))));
    let tracker_add = Rc::clone(&tracker);
    let tracker_remove = Rc::clone(&tracker);

    let event_tx_add = event_tx.clone();
    let stream_tx_add = stream_tx.clone();
    let event_tx_remove = event_tx;
    let stream_tx_remove = stream_tx;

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
    let loop_clone = mainloop.clone();
    let timer = mainloop.loop_().add_timer(move |_| {
        if stop_rx.try_recv().is_ok() {
            loop_clone.quit();
        }
    });

    let timeout = std::time::Duration::from_millis(200);
    timer.update_timer(Some(timeout), Some(timeout));

    mainloop.run();
    Ok(())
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
    }
}
