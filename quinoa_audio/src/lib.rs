use pyo3::prelude::*;

mod capture;
mod device;

use capture::session::{start_recording_impl, AudioEvent, RecordingConfig, RecordingSession};
#[cfg(feature = "real-audio")]
use device::monitor::start_monitoring;
#[cfg(not(feature = "real-audio"))]
use device::monitor::{MonitorEvent, NodeProps, RegistryTracker};

use std::sync::mpsc::{Receiver, Sender};
use std::sync::Mutex;
use std::thread;

#[derive(Clone, Debug, PartialEq)]
#[pyclass(eq, eq_int)]
pub enum DeviceType {
    Microphone,
    Speaker,
    Monitor,
}

#[derive(Clone, Debug, PartialEq, Eq)]
#[pyclass]
pub struct DeviceEvent {
    #[pyo3(get)]
    pub type_: String, // "added", "removed", "default_changed"
    #[pyo3(get)]
    pub device_id: Option<String>,
    #[pyo3(get)]
    pub device_name: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
#[pyclass]
pub struct StreamEvent {
    #[pyo3(get)]
    pub type_: String, // "stream_started", "stream_ended"
    #[pyo3(get)]
    pub stream_id: u32,
    #[pyo3(get)]
    pub application_name: Option<String>,
    #[pyo3(get)]
    pub node_name: Option<String>,
    #[pyo3(get)]
    pub media_name: Option<String>,
}

#[pymethods]
impl StreamEvent {
    #[new]
    #[pyo3(signature = (type_, stream_id, application_name=None, node_name=None, media_name=None))]
    fn new(
        type_: String,
        stream_id: u32,
        application_name: Option<String>,
        node_name: Option<String>,
        media_name: Option<String>,
    ) -> Self {
        Self {
            type_,
            stream_id,
            application_name,
            node_name,
            media_name,
        }
    }

    fn __repr__(&self) -> String {
        format!(
            "StreamEvent(type_='{}', stream_id={}, application_name={:?}, node_name={:?}, media_name={:?})",
            self.type_, self.stream_id, self.application_name, self.node_name, self.media_name
        )
    }
}

#[pyclass]
pub struct DeviceMonitor {
    event_rx: Option<Mutex<Receiver<DeviceEvent>>>,
    stream_event_rx: Option<Mutex<Receiver<StreamEvent>>>,
    thread_handle: Option<thread::JoinHandle<()>>,
    stop_tx: Option<Sender<()>>,
    #[cfg(not(feature = "real-audio"))]
    mock_tracker: Option<Mutex<RegistryTracker>>,
    #[cfg(not(feature = "real-audio"))]
    mock_event_tx: Option<Mutex<Sender<DeviceEvent>>>,
    #[cfg(not(feature = "real-audio"))]
    mock_stream_tx: Option<Mutex<Sender<StreamEvent>>>,
}

#[pymethods]
impl DeviceMonitor {
    fn poll(&self) -> PyResult<Vec<DeviceEvent>> {
        let mut events = Vec::new();
        if let Some(rx_mutex) = &self.event_rx {
            if let Ok(rx) = rx_mutex.lock() {
                while let Ok(event) = rx.try_recv() {
                    events.push(event);
                }
            }
        }
        Ok(events)
    }

    fn poll_stream_events(&self) -> PyResult<Vec<StreamEvent>> {
        let mut events = Vec::new();
        if let Some(rx_mutex) = &self.stream_event_rx {
            if let Ok(rx) = rx_mutex.lock() {
                while let Ok(event) = rx.try_recv() {
                    events.push(event);
                }
            }
        }
        Ok(events)
    }

    #[cfg(not(feature = "real-audio"))]
    #[pyo3(signature = (stream_id, application_name=None, node_name=None, media_name=None, application_process_id=None, stream_monitor=None))]
    fn inject_stream_started(
        &self,
        stream_id: u32,
        application_name: Option<String>,
        node_name: Option<String>,
        media_name: Option<String>,
        application_process_id: Option<u32>,
        stream_monitor: Option<String>,
    ) -> PyResult<()> {
        let props = NodeProps {
            media_class: Some("Stream/Input/Audio"),
            node_name: node_name.as_deref(),
            node_description: None,
            node_nick: None,
            application_name: application_name.as_deref(),
            media_name: media_name.as_deref(),
            application_process_id,
            stream_monitor: stream_monitor.as_deref(),
        };
        if let Some(tracker_mutex) = &self.mock_tracker {
            if let Ok(mut tracker) = tracker_mutex.lock() {
                if let Some(MonitorEvent::Stream(event)) =
                    tracker.handle_global_added(stream_id, &props)
                {
                    if let Some(tx_mutex) = &self.mock_stream_tx {
                        if let Ok(tx) = tx_mutex.lock() {
                            let _ = tx.send(event);
                        }
                    }
                }
            }
        }
        Ok(())
    }

    #[cfg(not(feature = "real-audio"))]
    fn inject_stream_ended(&self, stream_id: u32) -> PyResult<()> {
        self.inject_global_removed(stream_id)
    }

    #[cfg(not(feature = "real-audio"))]
    #[pyo3(signature = (global_id, node_name=None, node_description=None, media_class="Audio/Source"))]
    fn inject_device_added(
        &self,
        global_id: u32,
        node_name: Option<String>,
        node_description: Option<String>,
        media_class: &str,
    ) -> PyResult<()> {
        let props = NodeProps {
            media_class: Some(media_class),
            node_name: node_name.as_deref(),
            node_description: node_description.as_deref(),
            node_nick: None,
            application_name: None,
            media_name: None,
            application_process_id: None,
            stream_monitor: None,
        };
        if let Some(tracker_mutex) = &self.mock_tracker {
            if let Ok(mut tracker) = tracker_mutex.lock() {
                if let Some(MonitorEvent::Device(event)) =
                    tracker.handle_global_added(global_id, &props)
                {
                    if let Some(tx_mutex) = &self.mock_event_tx {
                        if let Ok(tx) = tx_mutex.lock() {
                            let _ = tx.send(event);
                        }
                    }
                }
            }
        }
        Ok(())
    }

    #[cfg(not(feature = "real-audio"))]
    fn inject_global_removed(&self, global_id: u32) -> PyResult<()> {
        if let Some(tracker_mutex) = &self.mock_tracker {
            if let Ok(mut tracker) = tracker_mutex.lock() {
                if let Some(event) = tracker.handle_global_removed(global_id) {
                    match event {
                        MonitorEvent::Device(device_event) => {
                            if let Some(tx_mutex) = &self.mock_event_tx {
                                if let Ok(tx) = tx_mutex.lock() {
                                    let _ = tx.send(device_event);
                                }
                            }
                        }
                        MonitorEvent::Stream(stream_event) => {
                            if let Some(tx_mutex) = &self.mock_stream_tx {
                                if let Ok(tx) = tx_mutex.lock() {
                                    let _ = tx.send(stream_event);
                                }
                            }
                        }
                    }
                }
            }
        }
        Ok(())
    }

    fn stop(&mut self) -> PyResult<()> {
        if let Some(tx) = self.stop_tx.take() {
            let _ = tx.send(());
        }
        if let Some(handle) = self.thread_handle.take() {
            Python::with_gil(|py| {
                py.allow_threads(|| {
                    let _ = handle.join();
                });
            });
        }
        Ok(())
    }
}

#[derive(Clone, Debug)]
#[pyclass]
pub struct Device {
    #[pyo3(get)]
    pub id: String,
    #[pyo3(get)]
    pub name: String,
    #[pyo3(get)]
    pub device_type: DeviceType,
    #[pyo3(get)]
    pub is_bluetooth: bool,
    #[pyo3(get)]
    pub sample_rate: u32,
    #[pyo3(get)]
    pub channels: u8,
    #[pyo3(get)]
    pub is_default: bool,
    #[pyo3(get)]
    pub bluetooth_profile: Option<String>,
}

#[pymethods]
impl Device {
    #[new]
    #[pyo3(signature = (id, name, device_type, is_bluetooth, sample_rate, channels, is_default, bluetooth_profile=None))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        id: String,
        name: String,
        device_type: DeviceType,
        is_bluetooth: bool,
        sample_rate: u32,
        channels: u8,
        is_default: bool,
        bluetooth_profile: Option<String>,
    ) -> Self {
        Device {
            id,
            name,
            device_type,
            is_bluetooth,
            sample_rate,
            channels,
            is_default,
            bluetooth_profile,
        }
    }

    fn __repr__(&self) -> String {
        format!(
            "Device(id='{}', name='{}', type={:?}, bt={})",
            self.id, self.name, self.device_type, self.is_bluetooth
        )
    }
}

#[pyfunction]
fn list_devices() -> PyResult<Vec<Device>> {
    #[cfg(feature = "real-audio")]
    {
        device::enumerate::list_devices_pw()
            .map_err(|e| pyo3::exceptions::PyRuntimeError::new_err(e))
    }

    #[cfg(not(feature = "real-audio"))]
    {
        // Mock implementation
        Ok(vec![
            Device {
                id: "mock_mic_1".to_string(),
                name: "Mock Microphone".to_string(),
                device_type: DeviceType::Microphone,
                is_bluetooth: false,
                sample_rate: 48000,
                channels: 1,
                is_default: true,
                bluetooth_profile: None,
            },
            Device {
                id: "mock_speaker_1".to_string(),
                name: "Mock Speakers".to_string(),
                device_type: DeviceType::Speaker,
                is_bluetooth: false,
                sample_rate: 48000,
                channels: 2,
                is_default: true,
                bluetooth_profile: None,
            },
            Device {
                id: "mock_bt_headset".to_string(),
                name: "Mock Bluetooth Headset".to_string(),
                device_type: DeviceType::Microphone,
                is_bluetooth: true,
                sample_rate: 16000,
                channels: 1,
                is_default: false,
                bluetooth_profile: Some("headset-head-unit".to_string()),
            },
        ])
    }
}

#[pyfunction]
fn subscribe_device_changes() -> PyResult<DeviceMonitor> {
    #[cfg(feature = "real-audio")]
    {
        start_monitoring()
    }
    #[cfg(not(feature = "real-audio"))]
    {
        // Mock implementation
        use std::sync::mpsc::channel;
        let (event_tx, event_rx) = channel();
        let (stream_tx, stream_rx) = channel();
        // Send a fake initial hot-plug event to preserve existing mock behavior
        let _ = event_tx.send(DeviceEvent {
            type_: "added".to_string(),
            device_id: Some("mock_hotplug_mic".to_string()),
            device_name: Some("Mock Hotplug Microphone".to_string()),
        });

        Ok(DeviceMonitor {
            event_rx: Some(Mutex::new(event_rx)),
            stream_event_rx: Some(Mutex::new(stream_rx)),
            thread_handle: None,
            stop_tx: None,
            mock_tracker: Some(Mutex::new(RegistryTracker::new(Some(std::process::id())))),
            mock_event_tx: Some(Mutex::new(event_tx)),
            mock_stream_tx: Some(Mutex::new(stream_tx)),
        })
    }
}

#[pyfunction]
fn start_recording(config: RecordingConfig) -> PyResult<RecordingSession> {
    start_recording_impl(config)
}

/// A Python module implemented in Rust.
#[pymodule]
fn quinoa_audio(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Device>()?;
    m.add_class::<DeviceType>()?;
    m.add_class::<RecordingConfig>()?;
    m.add_class::<RecordingSession>()?;
    m.add_class::<AudioEvent>()?;
    m.add_class::<DeviceMonitor>()?;
    m.add_class::<DeviceEvent>()?;
    m.add_class::<StreamEvent>()?;
    m.add_function(wrap_pyfunction!(list_devices, m)?)?;
    m.add_function(wrap_pyfunction!(start_recording, m)?)?;
    m.add_function(wrap_pyfunction!(subscribe_device_changes, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_device_creation() {
        let device = Device::new(
            "test_id".to_string(),
            "Test Device".to_string(),
            DeviceType::Microphone,
            true,
            48000,
            2,
            false,
            None,
        );

        assert_eq!(device.id, "test_id");
        assert_eq!(device.name, "Test Device");
        assert_eq!(device.device_type, DeviceType::Microphone);
        assert!(device.is_bluetooth);
        assert_eq!(device.sample_rate, 48000);
        assert_eq!(device.channels, 2);
        assert!(!device.is_default);
        assert!(device.bluetooth_profile.is_none());
    }
}
