//! Handoff from the bootstrap interrupt action to the network poll group.
use core::time::Duration;

use super::{
    BootError, InitReport, ManuallyDrop, Nic, Ordering, PAGE, Prepared, RX_WRITE, ScanInterrupt,
    ScanMode, ScanRequest, fence,
};
use crate::{
    Mmio,
    gen3::{
        RX_COUNT,
        alloc::{sync::Arc, vec::Vec},
    },
};

/// One completion observed by the exclusive queue worker.
pub enum StationEvent {
    /// An authenticated Ethernet frame for this interface.
    Receive(Vec<u8>),
    /// Index of the transmit descriptor returned by firmware.
    Complete {
        /// Reclaimed queue slot.
        index: u8,
        /// New confirmed data rate in 500 kbit/s units, only on a change.
        new_rate_500kbps: Option<u8>,
    },
    /// The associated peer left or the firmware lost its beacons.
    LinkLost,
    /// Another firmware notification was consumed.
    Notification,
}

/// Non-secret station measurements copied without accessing the NIC.
#[derive(Clone, Copy)]
pub struct StationInfo {
    /// Associated access point.
    pub bssid: [u8; 6],
    /// Selected data rate, excluding unconfirmed probes.
    pub tx_bps: u32,
    /// Strongest valid RX chain on the last sampled data frame.
    pub signal_dbm: Option<i8>,
}

/// A running device. Its firmware and DMA memory must outlive every descriptor.
pub struct Station {
    image: Option<ManuallyDrop<Prepared>>,
    stop_failed: bool,
    bar: Arc<Mmio>,
    line: Arc<ScanInterrupt>,
    delay: fn(Duration),
    local: [u8; 6],
    cursor: usize,
    write: usize,
}

impl Prepared {
    /// Authenticate and leave the station running with interrupts masked.
    ///
    /// # Safety
    /// The caller must exclusively own the PCI function, BAR and DMA domain,
    /// keep memory decoding and bus mastering enabled until shutdown and use
    /// trusted firmware. The request must use the same BAR and interrupt line.
    pub unsafe fn connect(
        self,
        bar: Arc<Mmio>,
        delay: fn(Duration),
        pnvm: &[u8],
        request: ScanRequest<'_>,
    ) -> Result<(InitReport, Station), BootError> {
        // SAFETY: The caller owns this device throughout synchronous bootstrap.
        super::synchronous(unsafe { self.connect_async(bar, delay, pnvm, request) })
    }

    /// Run the same connection sequence from an interrupt-driven owner.
    ///
    /// # Safety
    /// The ownership requirements of [Self::connect] apply until the future
    /// is dropped or its returned station has been shut down.
    pub async unsafe fn connect_async(
        self,
        bar: Arc<Mmio>,
        delay: fn(Duration),
        pnvm: &[u8],
        request: ScanRequest<'_>,
    ) -> Result<(InitReport, Station), BootError> {
        if request.irq.failed()
            || request.mode != ScanMode::Station
            || request.credentials.is_none()
            || bar.size() < super::BOOT_BYTES
            || !Arc::ptr_eq(&bar, &request.irq.bar)
            || crate::identify(&bar).is_err()
        {
            return Err(BootError::ScanConfig);
        }
        let nic = Nic { bar: &bar, delay };
        nic.check_radio()?;
        nic.claim()?;
        let mut station = Station {
            write: self.rings.receive.len(),
            cursor: 0,
            local: [0; 6],
            delay,
            line: request.irq.clone(),
            bar: bar.clone(),
            image: Some(ManuallyDrop::new(self)),
            stop_failed: false,
        };
        let image = station.image.as_mut().ok_or(BootError::Unavailable)?;
        let report = image.initialize(&nic, pnvm, Some(request)).await?;
        let (local, cursor) = image
            .management
            .as_ref()
            .and_then(|m| m.connected())
            .ok_or(BootError::ScanConfig)?;
        station.local = local;
        // Bootstrap consumed a prefix of the completion ring without refilling.
        for _ in 0..cursor {
            station.refill()?;
        }
        Ok((report, station))
    }
}

impl Station {
    /// Returns the current association while the station is running.
    pub fn status(&self) -> Option<StationInfo> {
        self.image.as_ref()?.management.as_ref()?.status()
    }

    /// Address used in the authenticated 802.11 exchange.
    pub fn address(&self) -> [u8; 6] {
        self.local
    }
    /// Keep the PCI mapping alive across station replacement.
    pub fn mapping(&self) -> Arc<Mmio> {
        self.bar.clone()
    }
    /// The IRQ action holds no mutable ring or session state.
    pub fn interrupt(&self) -> Arc<ScanInterrupt> {
        self.line.clone()
    }
    /// Mask before detaching the action or moving ownership.
    pub fn mask(&self) {
        // After shutdown the PCI owner may already have disabled BAR decoding.
        if self.image.is_some() {
            self.line.disarm();
        }
    }
    /// Return true if the queue became nonempty across the unmask window.
    pub fn rearm(&self) -> Result<bool, BootError> {
        let image = self.image.as_ref().ok_or(BootError::Unavailable)?;
        self.line.arm();
        if image.rings.head() != self.cursor {
            self.mask();
            Ok(true)
        } else {
            Ok(false)
        }
    }
    /// The next DMA slot is no longer owned by firmware.
    pub fn can_send(&self) -> bool {
        self.image
            .as_ref()
            .and_then(|image| image.management.as_ref())
            .is_some_and(|m| m.can_send())
    }
    /// Submit a frame after the owner has reserved a free TX descriptor.
    pub fn transmit(&mut self, frame: &[u8]) -> Result<u8, BootError> {
        let image = self.image.as_mut().ok_or(BootError::Unavailable)?;
        image
            .management
            .as_mut()
            .ok_or(BootError::ScanConfig)?
            .transmit(
                &Nic {
                    bar: &self.bar,
                    delay: self.delay,
                },
                frame,
            )
    }
    /// Consume one queue entry. Non-data notifications also count against the poll budget.
    pub fn next_event(&mut self) -> Result<Option<StationEvent>, BootError> {
        let image = &mut **self.image.as_mut().ok_or(BootError::Unavailable)?;
        if image.rings.head() == self.cursor {
            return Ok(None);
        }
        let management = image.management.as_mut().ok_or(BootError::ScanConfig)?;
        let event = image.rings.packet(self.cursor, |group, cmd, seq, data| {
            if group > 1 {
                return None;
            }
            management.decode(cmd, seq, data).map(Ok)
        })?;
        self.refill()?;
        Ok(Some(event.unwrap_or(StationEvent::Notification)))
    }
    fn refill(&mut self) -> Result<(), BootError> {
        let rings = &mut self.image.as_mut().ok_or(BootError::Unavailable)?.rings;
        let slot = self.cursor * 32;
        let byte = |n| {
            rings
                .completions
                .read_cpu(slot + n)
                .ok_or(BootError::Notification(self.cursor))
        };
        let id = u16::from_le_bytes([byte(4usize)?, byte(5usize)?]);
        let page = rings
            .receive
            .get(usize::from(id).wrapping_sub(1))
            .ok_or(BootError::Notification(self.cursor))?;
        page.prepare_for_device(0..PAGE);
        rings.completions.prepare_for_device(slot..slot + 32);
        let pos = self.write * 16;
        rings.free.complete_for_cpu(pos..pos + 16);
        let mut desc = [0; 16];
        desc[..2].copy_from_slice(&id.to_le_bytes());
        desc[8..].copy_from_slice(&page.dma_addr().as_u64().to_le_bytes());
        for (n, b) in desc.into_iter().enumerate() {
            rings.free.set_cpu(pos + n, b);
        }
        rings.free.prepare_for_device(pos..pos + 16);
        self.cursor = (self.cursor + 1) % RX_COUNT;
        self.write = (self.write + 1) % RX_COUNT;
        if self.write.is_multiple_of(8) {
            fence(Ordering::SeqCst);
            self.bar.write(RX_WRITE, (self.write as u32).to_le());
        }
        Ok(())
    }
    /// Leave the current BSS before a local disconnect. Consumes the station
    /// and stops DMA on drop even when the AP does not acknowledge the request.
    /// Call from the exclusive queue task with IRQ delivery quiesced.
    pub fn leave(mut self) -> Result<(), BootError> {
        self.mask();
        let nic = Nic {
            bar: &self.bar,
            delay: self.delay,
        };
        let image = self.image.as_mut().ok_or(BootError::Unavailable)?;
        let (queue, slot) = image
            .management
            .as_mut()
            .ok_or(BootError::ScanConfig)?
            .leave(&nic)?;
        // Allow up to 50 ms for MAC retries. The retiring queue has 512
        // posted buffers, so this bounded drain never needs to repost one.
        for _ in 0..500 {
            if self.cursor == image.rings.head() {
                nic.delay_us(100);
                continue;
            }
            let status = image.rings.packet(self.cursor, |group, cmd, seq, data| {
                (group <= 1
                    && cmd == 0x1c
                    && seq as u8 == slot
                    && data.len() >= 44
                    && data[36..38] == queue.to_le_bytes())
                .then(|| Ok(data[40]))
            })?;
            self.cursor = (self.cursor + 1) % RX_COUNT;
            match status {
                Some(1) => return Ok(()),
                Some(tx) => return Err(BootError::LeaveStatus(tx)),
                None => {}
            }
        }
        Err(BootError::Command {
            command: 0x1c,
            index: self.cursor,
        })
    }

    /// Stop DMA before releasing buffers. On failure quarantine the mappings.
    pub fn shutdown(&mut self) -> Result<(), BootError> {
        if self.stop_failed {
            return Err(BootError::Stop);
        }
        self.mask();
        if let Some(image) = self.image.take() {
            self.stop_failed = true;
            (Nic {
                bar: &self.bar,
                delay: self.delay,
            })
            .stop()
            .map_err(|_| {
                self.line.failed.store(true, Ordering::Release);
                BootError::Stop
            })?;
            fence(Ordering::SeqCst);
            drop(ManuallyDrop::into_inner(image));
            self.stop_failed = false;
        }
        Ok(())
    }
}
impl Drop for Station {
    fn drop(&mut self) {
        let _ = self.shutdown();
    }
}
