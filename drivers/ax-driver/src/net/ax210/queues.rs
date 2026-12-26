//! One fixed-owner poll group. Only the RX interrupt mask and cause register
//! are shared with the hard action. All DMA and crypto run in task context.
use alloc::{boxed::Box, collections::VecDeque, sync::Arc, vec};
use core::{
    pin::Pin,
    task::{Context, Poll, Waker},
};

use ax_sync::RawSpinLock;
use intel_ax210::gen3::{
    Credentials, Prepared, ScanInterrupt, ScanMode, ScanRequest, ScanWait, Station, StationEvent,
};
use rd_net::{
    DmaBuffer, IRxQueue, ITxQueue, NetControlEndpoint, NetDevice, NetDeviceInfo, NetDeviceParts,
    NetError, NetHardIrqEndpoint, NetHardIrqHandler, NetHardIrqResult, NetIrqSnapshot,
    NetIrqSourceId, NetPollGroupId, NetPollGroupParts, NetPollIrqControl, NetQueueId,
    NetQueuePairParts, NetRearmResult, QueueConfig, RxCompletion, SubmitError, WifiControl,
    WifiControlProgress, WifiOperation, WifiTransaction,
};

pub(super) struct Firmware {
    pub bar: Arc<intel_ax210::Mmio>,
    pub ucode: Box<[u8]>,
    pub pnvm: Box<[u8]>,
    pub dma: dma_api::DeviceDma,
    pub revision: u16,
}

impl Firmware {
    async fn connect(
        &self,
        line: &Arc<ScanInterrupt>,
        ssid: &[u8],
        key: &rd_net::Wpa2Pmk,
        nonce: &[u8; 32],
    ) -> Result<Station, NetError> {
        let image = intel_ax210::firmware::runtime(&self.ucode).map_err(|_| NetError::LinkDown)?;
        // All attempts share the queue owner's original deadline. Only a
        // failure before authentication leaves the supplied nonce unused.
        let mut restarts = 0;
        loop {
            let prepared = Prepared::for_scan(&self.dma, self.revision, &image)
                .map_err(|_| NetError::LinkDown)?;
            let request = ScanRequest {
                ssid,
                mode: ScanMode::Station,
                credentials: Some(Credentials::new(*key.bytes(), *nonce)),
                irq: line.clone(),
                waiter: Box::new(QueueWait),
            };
            // SAFETY: The sole queue owner retains PCI decoding and the DMA
            // domain. Each failed station is dropped before the next attempt,
            // and an unconfirmed stop immediately terminates the transaction.
            let result = unsafe {
                prepared
                    .connect_async(
                        self.bar.clone(),
                        axklib::time::busy_wait,
                        &self.pnvm,
                        request,
                    )
                    .await
            };
            match result {
                Ok((_, station)) => return Ok(station),
                Err(_) if line.failed() => return Err(NetError::DmaShutdownUnconfirmed),
                Err(error) if error.is_phy_setup_fault() && restarts < 2 => {
                    restarts += 1;
                    line.take_notice();
                    log::warn!("AX210 PHY restart {restarts}: {error}");
                }
                Err(error) => {
                    log::warn!("AX210 reconnect: {error}");
                    return Err(NetError::LinkDown);
                }
            }
        }
    }
}

type Connection = Pin<Box<dyn Future<Output = Result<Station, NetError>> + Send>>;

pub(super) struct Device {
    pub station: Option<Station>,
    pub profile: Option<WifiTransaction>,
    pub mac: [u8; 6],
    pub firmware: Arc<Firmware>,
    pub line: Arc<ScanInterrupt>,
    pub pending: Option<Connection>,
    pub endpoint: pcie::Endpoint,
    pub original: Option<pcie::CommandRegister>,
    pub transitioning: bool,
}
impl Drop for Device {
    fn drop(&mut self) {
        let _ = self.stop();
    }
}
impl Device {
    fn enable(&mut self) -> Result<(), NetError> {
        use pcie::CommandRegister as Command;
        let original = self.original.ok_or(NetError::Stopped)?;
        let mut active = original
            | Command::MEMORY_ENABLE
            | Command::INTERRUPT_DISABLE
            | Command::BUS_MASTER_ENABLE;
        self.endpoint.write(4, u32::from(active.bits()));
        if !self.endpoint.command().contains(active) {
            return Err(NetError::LinkDown);
        }
        self.line.disarm();
        active.remove(Command::INTERRUPT_DISABLE);
        self.endpoint.write(4, u32::from(active.bits()));
        let command = self.endpoint.command();
        if !command.contains(active) || command.contains(Command::INTERRUPT_DISABLE) {
            return Err(NetError::LinkDown);
        }
        Ok(())
    }

    // Called only after the previous station or cancelled future has stopped.
    fn idle(&mut self) {
        if let Some(original) = self.original {
            self.endpoint.write(4, u32::from(original.bits()));
        }
        self.transitioning = false;
        self.profile = None;
    }

    fn stop(&mut self) -> Result<(), NetError> {
        // Only the owner may stop PCI decoding. A detached control future
        // can still hold active DMA even when both fields are empty.
        if self.transitioning && self.pending.is_none() {
            return Err(NetError::DmaShutdownUnconfirmed);
        }
        self.transitioning = false;
        drop(self.pending.take());
        drop(self.station.take());
        if let Some(original) = self.original.take() {
            self.endpoint.write(4, u32::from(original.bits()));
        }
        if self.line.failed() {
            Err(NetError::DmaShutdownUnconfirmed)
        } else {
            Ok(())
        }
    }
}
impl rdrive::DriverGeneric for Device {
    fn name(&self) -> &str {
        "wlan0"
    }
}

struct Irq(Arc<ScanInterrupt>);
impl NetHardIrqHandler for Irq {
    fn handle_irq(&mut self) -> NetHardIrqResult {
        if self.0.handle() {
            NetHardIrqResult::Schedule(NetIrqSnapshot::all_queue_work())
        } else {
            NetHardIrqResult::Spurious
        }
    }
}

const CAPACITY: usize = 32;
fn config() -> QueueConfig {
    QueueConfig {
        dma_mask: u64::MAX,
        align: 64,
        buf_size: 2048,
        ring_size: CAPACITY + 1,
    }
}

struct Queues {
    device: Device,
    tx: VecDeque<(u8, DmaBuffer)>,
    free: VecDeque<DmaBuffer>,
    done: VecDeque<DmaBuffer>,
    ready: VecDeque<RxCompletion>,
    failed: bool,
    lost: bool,
}
impl Queues {
    fn drain(&mut self) {
        for _ in 0..CAPACITY {
            if self.failed || !self.ready.is_empty() || !self.done.is_empty() {
                break;
            }
            let Some(station) = self.device.station.as_mut() else {
                break;
            };
            match station.next_event() {
                Ok(None) => break,
                Ok(Some(StationEvent::Notification)) => {}
                Ok(Some(StationEvent::LinkLost)) => self.lost = true,
                Ok(Some(StationEvent::Receive(_))) if self.lost => {}
                Ok(Some(StationEvent::Complete {
                    index,
                    new_rate_500kbps,
                })) => {
                    if let Some(rate) = new_rate_500kbps {
                        log::info!("AX210 data TX rate {} kbit/s", u32::from(rate) * 500);
                    }
                    if let Some(pos) = self.tx.iter().position(|(i, _)| *i == index)
                        && let Some((_, buffer)) = self.tx.remove(pos)
                    {
                        self.done.push_back(buffer);
                    }
                }
                Ok(Some(StationEvent::Receive(frame))) => {
                    if let Some(mut buffer) = self.free.pop_front() {
                        if frame.len() > buffer.len() {
                            self.free.push_front(buffer);
                            continue;
                        }
                        buffer.write_with_cpu(|bytes| bytes[..frame.len()].copy_from_slice(&frame));
                        self.ready
                            .push_back(RxCompletion::from_cpu(buffer, frame.len()));
                    }
                }
                Err(error) => {
                    log::error!("AX210 completion: {error}");
                    self.failed = true;
                }
            }
        }
    }
}
#[derive(Clone)]
struct Owner(Arc<RawSpinLock<Queues>>);

impl NetControlEndpoint for Owner {
    fn mac_address(&mut self) -> Result<[u8; 6], NetError> {
        Ok(self.0.lock().device.mac)
    }

    fn wifi_station(&self) -> Result<Option<rd_net::WifiStationInfo>, NetError> {
        let q = self.0.lock();
        if q.failed || q.device.line.failed() {
            return Err(NetError::Stopped);
        }
        if q.lost || q.device.transitioning {
            return Ok(None);
        }
        Ok(q.device
            .station
            .as_ref()
            .and_then(Station::status)
            .map(|link| rd_net::WifiStationInfo {
                bssid: link.bssid,
                tx_bps: link.tx_bps,
                signal_dbm: link.signal_dbm,
            }))
    }
}

impl NetPollIrqControl for Owner {
    fn quiesce(&mut self) -> Result<(), NetError> {
        let q = self.0.lock();
        if q.device.station.is_some() || q.device.pending.is_some() {
            q.device.line.disarm();
        }
        Ok(())
    }
    fn shutdown(&mut self) -> Result<(), NetError> {
        self.0.lock().device.stop()
    }
    fn rearm_and_check(&mut self, _now: u64) -> Result<NetRearmResult, NetError> {
        let q = self.0.lock();
        if q.device.line.failed() {
            return Err(NetError::DmaShutdownUnconfirmed);
        }
        if q.failed {
            return Err(NetError::Stopped);
        }
        if !q.ready.is_empty()
            || !q.done.is_empty()
            || match &q.device.station {
                Some(station) => station.rearm().map_err(|_| NetError::Stopped)?,
                None => q.device.pending.is_some() && q.device.line.rearm_control(),
            }
        {
            Ok(NetRearmResult::WorkPending(NetIrqSnapshot::all_queue_work()))
        } else {
            Ok(NetRearmResult::Idle)
        }
    }
}
impl ITxQueue for Owner {
    fn id(&self) -> NetQueueId {
        NetQueueId::new(0)
    }
    fn config(&self) -> QueueConfig {
        config()
    }
    fn submit(&mut self, buffer: DmaBuffer) -> Result<(), SubmitError> {
        let mut q = self.0.lock();
        if q.failed {
            return Err(SubmitError::new(buffer, NetError::Stopped));
        }
        if q.lost {
            return Err(SubmitError::new(buffer, NetError::LinkDown));
        }
        let full = q.tx.len() + q.done.len() >= CAPACITY;
        let Some(station) = q.device.station.as_mut() else {
            return Err(SubmitError::new(buffer, NetError::LinkDown));
        };
        if full || !station.can_send() {
            return Err(SubmitError::new(buffer, NetError::Retry));
        }
        let result = buffer.read_with_cpu(buffer.len(), |frame| station.transmit(frame));
        match result {
            Ok(index) => {
                q.tx.push_back((index, buffer));
                Ok(())
            }
            Err(_) => Err(SubmitError::new(buffer, NetError::LinkDown)),
        }
    }
    fn reclaim(&mut self) -> Option<DmaBuffer> {
        let mut q = self.0.lock();
        q.drain();
        q.done.pop_front()
    }
}
impl IRxQueue for Owner {
    fn id(&self) -> NetQueueId {
        NetQueueId::new(0)
    }
    fn config(&self) -> QueueConfig {
        config()
    }
    fn submit(&mut self, buffer: DmaBuffer) -> Result<(), SubmitError> {
        let mut q = self.0.lock();
        if q.free.len() + q.ready.len() >= CAPACITY {
            return Err(SubmitError::new(buffer, NetError::Retry));
        }
        q.free.push_back(buffer);
        Ok(())
    }
    fn reclaim(&mut self) -> Option<RxCompletion> {
        let mut q = self.0.lock();
        q.drain();
        q.ready.pop_front()
    }
}
// Only the queue owner polls this future. The IRQ endpoint schedules that
// owner directly, so a spurious owner poll must not consume a scan step.
struct QueueWait;
impl ScanWait for QueueWait {
    fn poll_wait(&mut self, line: &ScanInterrupt) -> Poll<bool> {
        if line.take_notice() {
            Poll::Ready(true)
        } else {
            Poll::Pending
        }
    }
}

struct Control {
    owner: Owner,
    deadline: u64,
}

impl WifiControl for Control {
    fn start(
        &mut self,
        operation: &WifiOperation,
        now: u64,
    ) -> Result<WifiControlProgress, NetError> {
        let next = match operation {
            WifiOperation::Disconnect => None,
            WifiOperation::Connect {
                ssid,
                pmk: Some(key),
                entropy: Some(nonce),
            } if (1..=32).contains(&ssid.len()) => {
                Some((ssid.clone(), key.clone(), zeroize::Zeroizing::new(*nonce)))
            }
            _ => return Err(NetError::NotSupported),
        };
        let (old, fw, line, mac, lost) = {
            let mut q = self.owner.0.lock();
            let device = &mut q.device;
            if device.transitioning || device.original.is_none() || device.line.failed() {
                return Err(NetError::Stopped);
            }
            device.transitioning = true;
            device.profile = None;
            (
                device.station.take(),
                device.firmware.clone(),
                device.line.clone(),
                device.mac,
                q.lost,
            )
        };
        // The executor quiesced INTx. Free firmware mappings outside the
        // spinlock, before returning the corresponding software tokens.
        if let Some(station) = old {
            if lost {
                drop(station);
            } else if let Err(error) = station.leave() {
                log::warn!("AX210 leave unconfirmed: {error}");
            }
        }
        if line.failed() {
            self.owner.0.lock().device.idle();
            return Err(NetError::DmaShutdownUnconfirmed);
        }
        line.take_notice();
        {
            let mut q = self.owner.0.lock();
            q.lost = false;
            while let Some((_, token)) = q.tx.pop_front() {
                q.done.push_back(token);
            }
            while let Some(frame) = q.ready.pop_front() {
                q.free.push_back(frame.buffer);
            }
        }
        let Some((ssid, key, nonce)) = next else {
            self.owner.0.lock().device.idle();
            return Ok(WifiControlProgress::Complete);
        };
        {
            let mut q = self.owner.0.lock();
            if let Err(error) = q.device.enable() {
                q.device.idle();
                return Err(error);
            }
        }
        self.owner.0.lock().device.profile =
            Some(WifiTransaction::connect_wpa2_pmk(ssid.clone(), key.clone()));
        let connection: Connection = Box::pin(async move {
            let station = fw.connect(&line, ssid.as_bytes(), &key, &nonce).await?;
            if station.address() != mac {
                return Err(NetError::LinkDown);
            }
            Ok(station)
        });
        self.deadline = now.saturating_add(10_000_000_000);
        self.owner.0.lock().device.pending = Some(connection);
        self.advance(now)
    }

    fn advance(&mut self, now: u64) -> Result<WifiControlProgress, NetError> {
        let mut connection = self
            .owner
            .0
            .lock()
            .device
            .pending
            .take()
            .ok_or(NetError::Stopped)?;
        if now >= self.deadline {
            drop(connection);
            self.owner.0.lock().device.idle();
            return Err(NetError::LinkDown);
        }
        match connection
            .as_mut()
            .poll(&mut Context::from_waker(Waker::noop()))
        {
            Poll::Pending => {
                self.owner.0.lock().device.pending = Some(connection);
                Ok(WifiControlProgress::WaitForInterruptUntil {
                    deadline_nanos: self.deadline,
                })
            }
            Poll::Ready(result) => {
                drop(connection);
                let mut q = self.owner.0.lock();
                let station = result.inspect_err(|_| q.device.idle())?;
                q.device.transitioning = false;
                q.device.station = Some(station);
                Ok(WifiControlProgress::Complete)
            }
        }
    }

    fn cancel(&mut self) -> Result<(), NetError> {
        let pending = self.owner.0.lock().device.pending.take();
        drop(pending);
        let mut q = self.owner.0.lock();
        if q.device.transitioning {
            q.device.idle();
        }
        if q.device.line.failed() {
            Err(NetError::DmaShutdownUnconfirmed)
        } else {
            Ok(())
        }
    }
    fn take_reconnect_request(&mut self) -> Option<WifiTransaction> {
        let mut q = self.owner.0.lock();
        if q.lost && !q.failed && q.device.station.is_some() {
            q.device.profile.take()
        } else {
            None
        }
    }
    fn startup_transaction(&self) -> Option<WifiTransaction> {
        self.owner
            .0
            .lock()
            .device
            .station
            .is_none()
            .then(WifiTransaction::disconnect)
    }
}
impl NetDevice for Device {
    fn into_parts(self: Box<Self>) -> Result<NetDeviceParts, NetError> {
        let mac = self.mac;
        let irq = Irq(self.line.clone());
        let owner = Owner(Arc::new(RawSpinLock::new(Queues {
            device: *self,
            tx: VecDeque::with_capacity(CAPACITY),
            free: VecDeque::with_capacity(CAPACITY),
            done: VecDeque::with_capacity(CAPACITY),
            ready: VecDeque::with_capacity(CAPACITY),
            failed: false,
            lost: false,
        })));
        Ok(NetDeviceParts {
            info: NetDeviceInfo::new("wlan0", mac),
            control: Box::new(owner.clone()),
            wifi_control: Some(Box::new(Control {
                owner: owner.clone(),
                deadline: 0,
            })),
            poll_groups: vec![NetPollGroupParts {
                id: NetPollGroupId::new(0),
                queues: NetQueuePairParts {
                    rx: Box::new(owner.clone()),
                    tx: Box::new(owner.clone()),
                },
                irq_control: Box::new(owner),
                owner_startup: None,
                irq_endpoints: vec![NetHardIrqEndpoint::new(
                    NetIrqSourceId::new(0),
                    Box::new(irq),
                )],
            }],
        })
    }
}
