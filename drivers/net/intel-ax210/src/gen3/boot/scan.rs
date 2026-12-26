//! API 72 UMAC v15 passive scan for one explicitly selected SSID.
use core::sync::atomic::{AtomicBool, Ordering};

use super::{BootError, ERRORS, INT, MASK, Nic, PAGE, Prepared, RX, buffer};
use crate::{
    Mmio,
    gen3::{
        Rings,
        alloc::{boxed::Box, sync::Arc},
    },
};

const CHANNELS: [u8; 17] = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 36, 40, 44, 48];
const SCAN_LEN: usize = 1940;
// Command queue zero already contains three bootstrap descriptors.
const SCAN_START: usize = 3;
const SCAN_COMMANDS: [(u8, u8, usize); 4] = [
    (1, 0x98, 4),
    (1, 0xc8, 28),
    (1, 0x0c, 12),
    (1, 0x0d, SCAN_LEN),
];
const COMPLETE: u8 = 0x0f;
const MPDU: u8 = 0xc1;

/// Interrupt-only endpoint. The registered action owns no DMA descriptors.
pub struct ScanInterrupt {
    pub(super) bar: Arc<Mmio>,
    armed: AtomicBool,
    pending: AtomicBool,
    pub(super) failed: AtomicBool,
}

impl ScanInterrupt {
    /// Bind a validated CSR window with interrupt delivery initially disabled.
    pub fn new(bar: Arc<Mmio>) -> Result<Self, BootError> {
        if bar.size() < super::BOOT_BYTES || !bar.as_ptr().cast::<u32>().is_aligned() {
            return Err(BootError::Unavailable);
        }
        Ok(Self {
            bar,
            armed: AtomicBool::new(false),
            pending: AtomicBool::new(false),
            failed: AtomicBool::new(false),
        })
    }

    /// Check a shared line, mask the source and acknowledge its latched RX causes.
    /// The caller publishes a notification only when this returns true.
    pub fn handle(&self) -> bool {
        if !self.armed.load(Ordering::Acquire) {
            return false;
        }
        let cause = u32::from_le(self.bar.read(INT));
        if cause == u32::MAX || cause & RX == 0 {
            return false;
        }
        self.bar.write(MASK, 0u32);
        self.bar.write(INT, RX.to_le());
        self.bar.write(0x010, ((1u32 << 30) | (3 << 16)).to_le());
        let _flush: u32 = self.bar.read(MASK);
        self.armed.store(false, Ordering::Release);
        self.pending.store(true, Ordering::Release);
        true
    }

    /// Consume a notification published by the fixed-owner hard action.
    pub fn take_notice(&self) -> bool {
        self.pending.swap(false, Ordering::AcqRel)
    }

    /// A failed stop permanently prevents DMA reuse on this endpoint.
    pub fn failed(&self) -> bool {
        self.failed.load(Ordering::Acquire)
    }

    /// Arm the source and close the race with a concurrent interrupt.
    pub fn rearm_control(&self) -> bool {
        self.arm();
        if self.pending.load(Ordering::Acquire) {
            self.disarm();
            return true;
        }
        false
    }

    /// Mask the source while the owner advances a control transaction.
    pub fn disarm(&self) {
        self.armed.store(false, Ordering::Release);
        self.bar.write(MASK, 0u32);
        let _: u32 = self.bar.read(MASK);
    }
    /// Enable delivery for a blocking bootstrap wait.
    pub fn arm(&self) {
        self.armed.store(true, Ordering::Release);
        self.bar.write(MASK, RX.to_le());
    }
}

/// A fixed-owner wait that unregisters and drains its IRQ action on drop.
pub trait ScanWait: Send {
    /// Consume one IRQ event, returning false on timeout or scheduler failure.
    fn poll_wait(&mut self, irq: &ScanInterrupt) -> core::task::Poll<bool>;

    /// Non-sensitive data queue completion counters for the one-shot check.
    fn progress(&mut self, _tx: u8, _received: usize, _accepted: usize) {}

    /// Start a bounded OS-provided Ethernet check after a verified handshake.
    fn begin_check(
        &mut self,
        _local: [u8; 6],
        _seed: u64,
    ) -> Option<crate::gen3::alloc::vec::Vec<u8>> {
        None
    }

    /// Deliver an authenticated Ethernet frame to the diagnostic in task context.
    fn check_frame(
        &mut self,
        _frame: crate::gen3::alloc::vec::Vec<u8>,
    ) -> Option<crate::gen3::alloc::vec::Vec<u8>> {
        None
    }

    /// True after the OS observed the expected peer exchange.
    fn verified(&self) -> bool {
        false
    }
}

/// Mutually exclusive actions after the passive scan.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum ScanMode {
    /// Check the target without submitting any management frames.
    Passive,
    /// Try association on an allowed channel.
    Associate,
    /// Transfer the authenticated link to a long-lived owner.
    Station,
    /// Bind a receive-only listener and sample the selected AP's beacons.
    Monitor,
}

/// Single-use secret input supplied by the OS for the selected SSID.
pub struct Credentials {
    pmk: zeroize::Zeroizing<[u8; 32]>,
    nonce: zeroize::Zeroizing<[u8; 32]>,
}

impl Credentials {
    /// Use an independently generated, fresh nonce for each association.
    pub fn new(pmk: [u8; 32], nonce: [u8; 32]) -> Self {
        Self {
            pmk: zeroize::Zeroizing::new(pmk),
            nonce: zeroize::Zeroizing::new(nonce),
        }
    }
}

/// Resources for a single interrupt-driven scan.
pub struct ScanRequest<'a> {
    /// Optional station credentials. Without them stop at the first EAPOL message.
    pub credentials: Option<Credentials>,
    /// Action selected by the caller.
    pub mode: ScanMode,
    /// Exact SSID to match.
    pub ssid: &'a [u8],
    /// Interrupt endpoint for this device.
    pub irq: Arc<ScanInterrupt>,
    /// One-shot binding owned for the duration of this request.
    pub waiter: Box<dyn ScanWait>,
}

mod station;
pub(in crate::gen3) use station::Management;
pub(super) use station::device_address;

/// Result of a completed passive scan. No neighboring network identifiers
/// are retained. The target must match a valid beacon or probe response.
#[derive(Debug, Default)]
pub struct ScanReport {
    /// Target beacons observed after entering listener mode, excluding scan results.
    pub monitor_beacons: Option<u8>,
    /// A first EAPOL-Key message arrived after association, before any key installation.
    pub received_m1: bool,
    /// Authenticated M3 and received a positive transmit status for M4.
    pub handshake: bool,
    /// Firmware-allocated management queue, if requested.
    pub queue: Option<u16>,
    /// Association ID from the target AP, before key exchange.
    pub aid: Option<u16>,
    /// Firmware accepted a local, unassociated station bound to the target channel.
    pub bound: bool,
    /// Target advertises the PSK and CCMP-128 suites.
    pub psk_ccmp: bool,
    /// Number of hardware RX notifications consumed.
    pub interrupts: usize,
    /// Number of NVM-enabled channels requested.
    pub channels: u8,
    /// Number of intact beacon and probe response frames examined.
    pub frames: usize,
    /// First matching channel, if observed.
    pub channel: Option<u8>,
}

pub(super) struct Plan {
    tx: u32,
    rx: u32,
    valid: u32,
    active: u32,
}

impl Plan {
    // NVM_GET_INFO v4, with the UHB channel ordering from iwl-nvm-parse.c.
    pub(super) fn from_nvm(data: &[u8], profiles: u32) -> Self {
        let mut valid = 0;
        let mut active = 0;
        for (bit, channel) in CHANNELS.iter().enumerate() {
            let index = if *channel < 14 { bit } else { bit + 1 };
            if index < profiles as usize && data[28 + 4 * index] & 1 != 0 {
                valid |= 1 << bit;
                if data[28 + 4 * index] & 0x18 == 8 {
                    active |= 1 << bit;
                }
            }
        }
        Self {
            tx: u32::from(data[12] & 3),
            rx: u32::from(data[16] & 3),
            valid,
            active,
        }
    }

    // MCC_UPDATE with GET_CURRENT returns a variable-length channel table.
    // Only retain channels enabled by both the device and the current domain.
    fn restrict(&mut self, data: &[u8]) -> Result<(), BootError> {
        let word = |at| {
            data.get(at..at + 4)
                .and_then(|b| b.try_into().ok())
                .map(u32::from_le_bytes)
        };
        let status = word(0).unwrap_or(u32::MAX);
        let count = word(16).unwrap_or(0) as usize;
        if status > 1 || !(1..=110).contains(&count) || data.len() != 20 + 4 * count {
            return Err(BootError::Regulatory {
                status,
                length: data.len(),
            });
        }
        for bit in 0..CHANNELS.len() {
            let index = bit + usize::from(bit >= 13);
            if index >= count || data[20 + index * 4] & 0x19 != 9 {
                self.active &= !(1 << bit);
            }
            if index >= count || data[20 + index * 4] & 1 == 0 {
                self.valid &= !(1 << bit);
            }
        }
        if self.valid == 0 {
            return Err(BootError::ScanConfig);
        }
        Ok(())
    }

    fn includes(&self, channel: u8) -> bool {
        CHANNELS
            .iter()
            .enumerate()
            .any(|(bit, c)| *c == channel && self.valid & (1 << bit) != 0)
    }

    fn request(&self, dst: &mut [u8]) {
        // iwl_scan_req_umac_v15: UID 0, high scan priority, PASS_ALL and
        // FORCE_PASSIVE. Leave directed SSIDs and probe templates empty.
        dst[4] = 6;
        dst[8..10].copy_from_slice(&0x0802u16.to_le_bytes());
        dst[12..17].copy_from_slice(&[10, 10, 2, 8, 10]);
        dst[18..20].copy_from_slice(&300u16.to_le_bytes());
        dst[36] = 6;
        dst[40..42].fill(110);
        dst[45] = self.valid.count_ones() as u8;
        dst[46..48].copy_from_slice(&[10, 2]);
        for (slot, channel) in CHANNELS
            .into_iter()
            .filter(|c| self.includes(*c))
            .enumerate()
        {
            let pos = 48 + 8 * slot;
            dst[pos + 4..pos + 7].copy_from_slice(&[channel, u8::from(channel < 14), 1]);
        }
        dst[586] = 1; // one iteration, no periodic scan
    }
}

impl Prepared {
    pub(super) async fn scan(
        &mut self,
        nic: &Nic<'_>,
        cursor: &mut usize,
        mut plan: Plan,
        mut request: ScanRequest<'_>,
    ) -> Result<ScanReport, BootError> {
        if request.ssid.is_empty()
            || request.ssid.len() > 32
            || plan.valid == 0
            || plan.tx == 0
            || plan.rx == 0
        {
            return Err(BootError::ScanConfig);
        }
        let payload = buffer(&self.dma, PAGE, dma_api::DmaDirection::ToDevice)?;

        // TY/GF API 72 does not advertise DQA_SUPPORT (capability 12).
        // Sending DQA_ENABLE_CMD to this firmware causes a software error.
        // Defer PHY creation until the scan selects an operating channel.
        // MCC_SOURCE_GET_CURRENT queries the firmware without forcing a country.
        self.scan_commands = Some(payload);
        for (i, (group, cmd, len)) in SCAN_COMMANDS.into_iter().enumerate() {
            let index = SCAN_START + i;
            let start = i * 64;
            self.descriptor(index, start, len)?;
            let payload = self.scan_commands.as_mut().ok_or(BootError::ScanConfig)?;
            let mut slot = [0u8; 64];
            slot[..4].copy_from_slice(&[cmd, group, index as u8, 0]);
            slot[4..6].copy_from_slice(&(len as u16).to_le_bytes());
            match (group, cmd) {
                (1, 0x98) => slot[8..12].copy_from_slice(&plan.tx.to_le_bytes()),
                (1, 0xc8) => slot[8..11].copy_from_slice(b"ZZ\x10"),
                (1, 0x0c) => {
                    slot[12..16].copy_from_slice(&plan.tx.to_le_bytes());
                    slot[16..20].copy_from_slice(&plan.rx.to_le_bytes());
                }
                _ => {}
            }
            for (offset, byte) in slot.into_iter().enumerate() {
                payload.set_cpu(start + offset, byte);
            }
            if cmd == 0x0d {
                let mut request = [0; SCAN_LEN];
                plan.request(&mut request);
                for (offset, byte) in request.into_iter().enumerate() {
                    payload.set_cpu(start + 8 + offset, byte);
                }
            }
            payload.prepare_for_device(start..start + 8 + len);
            nic.send(index)?;
            self.rings.wait_for(
                nic,
                cursor,
                u16::from_be_bytes([group, cmd]),
                Some(index as u16),
                |data| {
                    if cmd == 0xc8 {
                        plan.restrict(data)
                    } else {
                        Ok(())
                    }
                },
            )?;
        }
        let result = self
            .rings
            .scan_result(nic, cursor, &plan, &mut request)
            .await;
        nic.write(MASK, 0);
        request.irq.armed.store(false, Ordering::Release);

        let (mut report, candidate) = result?;
        if let Some(station) = candidate {
            report.psk_ccmp = station.psk_ccmp;
            if station.psk_ccmp || request.mode == ScanMode::Monitor {
                let addr = self.bind_station(nic, cursor, &plan, &station, request.mode)?;
                if request.mode == ScanMode::Monitor {
                    let outcome = self
                        .rings
                        .monitor(nic, cursor, &mut request, &station)
                        .await;
                    nic.write(MASK, 0);
                    request.irq.armed.store(false, Ordering::Release);
                    report.monitor_beacons = Some(outcome?);
                } else if matches!(request.mode, ScanMode::Associate | ScanMode::Station) {
                    let queue = self.allocate_management(nic, cursor, &station)?;
                    report.queue = Some(queue);
                    if station.channel <= 13 && plan.active & (1 << (station.channel - 1)) != 0 {
                        let outcome = self
                            .associate(nic, cursor, &mut request, &station, addr)
                            .await;
                        nic.write(MASK, 0);
                        request.irq.armed.store(false, Ordering::Release);
                        let (aid, m1, completed) = outcome?;
                        report.handshake = completed;
                        report.aid = Some(aid);
                        report.received_m1 = m1;
                    }
                }
                report.bound = true;
            }
        }
        Ok(report)
    }

    // Gen3 wide commands carry the first 20 bytes in TB0 and use TB1 for the
    // remaining bytes. Every slot and payload stays pinned until DMA shutdown.
    fn descriptor(&mut self, index: usize, start: usize, len: usize) -> Result<(), BootError> {
        let payload = self.scan_commands.as_ref().ok_or(BootError::ScanConfig)?;
        if start + 8 + len > payload.len() {
            return Err(BootError::ScanConfig);
        }
        let address = payload.dma_addr().as_u64() + start as u64;
        let ring = &mut self.rings.commands;
        let range = index * 256..(index + 1) * 256;
        ring.complete_for_cpu(range.clone());
        let mut tfd = [0u8; 22];
        let first = (len + 8).min(20);
        let rest = len + 8 - first;
        tfd[0] = if rest == 0 { 1 } else { 2 };
        tfd[2..4].copy_from_slice(&(first as u16).to_le_bytes());
        tfd[4..12].copy_from_slice(&address.to_le_bytes());
        if rest != 0 {
            tfd[12..14].copy_from_slice(&(rest as u16).to_le_bytes());
            tfd[14..22].copy_from_slice(&(address + first as u64).to_le_bytes());
        }
        for (offset, byte) in tfd.into_iter().enumerate() {
            ring.set_cpu(index * 256 + offset, byte);
        }

        ring.prepare_for_device(range);
        Ok(())
    }
}

impl Rings {
    // No TX queue and no data delivery. Only count distinct target beacon
    // timestamps received after the listener binding command completed.
    async fn monitor(
        &mut self,
        nic: &Nic<'_>,
        cursor: &mut usize,
        request: &mut ScanRequest<'_>,
        ap: &station::Candidate,
    ) -> Result<u8, BootError> {
        let mut last = None;
        let mut count = 0;
        for _ in 0..self.receive.len() {
            if !core::future::poll_fn(|_| request.waiter.poll_wait(&request.irq)).await {
                break;
            }
            let cause = nic.read(INT)?;
            if cause & ERRORS != 0 {
                return Err(BootError::Fault {
                    command: 0x12b,
                    interrupt: cause,
                    index: *cursor,
                });
            }
            let head = self.head();
            if head < *cursor || head > self.receive.len() {
                return Err(BootError::Notification(head));
            }
            while *cursor < head {
                let index = *cursor;
                *cursor += 1;
                let timestamp = self.packet(index, |group, cmd, _, data| {
                    if group > 1 || cmd != MPDU {
                        return None;
                    }
                    target_beacon(data, ap, request.ssid).map(Ok)
                })?;
                if timestamp.is_some() && timestamp > last {
                    last = timestamp;
                    count += 1;
                    if count == 3 {
                        return Ok(count);
                    }
                }
            }
        }
        Ok(count)
    }

    async fn scan_result(
        &mut self,
        nic: &Nic<'_>,
        cursor: &mut usize,
        plan: &Plan,
        request: &mut ScanRequest<'_>,
    ) -> Result<(ScanReport, Option<station::Candidate>), BootError> {
        let mut candidate = None;
        let mut report = ScanReport {
            channels: plan.valid.count_ones() as u8,
            ..Default::default()
        };
        for _ in 0..self.receive.len() {
            if !core::future::poll_fn(|_| request.waiter.poll_wait(&request.irq)).await {
                nic.write(MASK, 0);
                return Err(BootError::Interrupt {
                    count: report.interrupts,
                    cause: nic.read(INT)?,
                });
            }
            report.interrupts += 1;
            let cause = nic.read(INT)?;
            if cause & ERRORS != 0 {
                return Err(BootError::Startup {
                    interrupt: cause,
                    iml: nic.read(0x12c)?,
                });
            }
            let head = self.head();
            if head < *cursor || head > self.receive.len() {
                return Err(BootError::Notification(head));
            }
            while *cursor < head {
                let index = *cursor;
                *cursor += 1;
                let complete = self.packet(index, |group, cmd, _, data| {
                    if group > 1 {
                        return None;
                    }
                    match cmd {
                        MPDU => {
                            if let Some(found) = report.observe(data, plan, request.ssid) {
                                candidate = Some(found);
                            }
                            None
                        }
                        COMPLETE if data.len() == 16 && data[..4] == [0; 4] => {
                            Some(if data[6] == 1 {
                                Ok(())
                            } else {
                                Err(BootError::ScanStatus(data[6]))
                            })
                        }
                        _ => None,
                    }
                })?;
                if complete.is_some() {
                    return Ok((report, candidate));
                }
            }
        }
        Err(BootError::Command {
            command: COMPLETE.into(),
            index: *cursor,
        })
    }
}

fn target_beacon(data: &[u8], ap: &station::Candidate, ssid: &[u8]) -> Option<u64> {
    let (desc, body) = data.split_at_checked(64)?;
    let len = usize::from(u16::from_le_bytes([desc[0], desc[1]]));
    let pad = if desc[3] & 0x20 == 0 { 0 } else { 2 };
    let frame = body.get(..len + pad)?;
    if desc[12] & 3 != 3
        || desc[42] != ap.channel
        || frame.get(..2)? != [0x80, 0]
        || frame.get(4..10)? != [0xff; 6]
        || frame.get(16..22)? != ap.bssid
    {
        return None;
    }
    station::Candidate::parse(frame, pad, ssid, ap.channel)?;
    Some(u64::from_le_bytes(
        frame.get(24 + pad..32 + pad)?.try_into().ok()?,
    ))
}

impl ScanReport {
    fn observe(&mut self, data: &[u8], plan: &Plan, ssid: &[u8]) -> Option<station::Candidate> {
        // RX_MPDU v3, followed by an 802.11 management header and fixed fields.
        let (desc, body) = data.split_at_checked(64)?;
        let len = usize::from(u16::from_le_bytes([desc[0], desc[1]]));
        let channel = desc[42];
        if desc[12] & 3 != 3 || !plan.includes(channel) {
            return None;
        }
        let pad = if desc[3] & 0x20 == 0 { 0 } else { 2 };
        let frame = body.get(..len + pad)?;
        if frame.len() < 36 + pad || !matches!(frame[0], 0x80 | 0x50) {
            return None;
        }
        self.frames += 1;
        if self.channel.is_some() {
            return None;
        }
        let mut candidate = station::Candidate::parse(frame, pad, ssid, channel)?;
        candidate.gp2 = u32::from_le_bytes(desc[44..48].try_into().ok()?);
        self.channel = Some(channel);
        Some(candidate)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn passive_request_uses_only_enabled_profiles_and_no_probe_template() {
        let mut nvm = [0u8; 468];
        for index in [5, 13, 14, 15] {
            nvm[28 + index * 4] = 1;
        }
        let mut plan = Plan::from_nvm(&nvm, 15);
        let mut region = [0u8; 20 + 16 * 4];
        region[16] = 16;
        for index in [1, 5, 14, 15] {
            region[20 + index * 4] = 1;
        }
        assert!(plan.restrict(&region[..region.len() - 1]).is_err());
        region[0] = 2;
        assert!(plan.restrict(&region).is_err());
        region[0] = 1;
        plan.restrict(&region).unwrap();
        let mut request = [0u8; SCAN_LEN];
        plan.request(&mut request);
        assert_ne!(request[9] & 8, 0);
        assert_eq!(request[45], 2);
        assert_eq!(&request[52..56], &[6, 1, 1, 0]);
        assert_eq!(&request[60..64], &[36, 0, 1, 0]);
        assert_eq!(request[586], 1);
        assert!(request[596..].iter().all(|byte| *byte == 0));
        region[20 + 5 * 4] = 0;
        plan.restrict(&region).unwrap();
        assert!(!plan.includes(6));
        assert!(plan.includes(36));
        region[20 + 14 * 4] = 0;
        assert!(plan.restrict(&region).is_err());
    }

    #[test]
    fn match_requires_intact_management_frame_and_exact_ssid_on_selected_channel() {
        let plan = Plan {
            tx: 3,
            rx: 3,
            valid: 1 << 5,
            active: 0,
        };
        let mut report = ScanReport::default();
        let mut packet = [0u8; 112];
        packet[..2].copy_from_slice(&45u16.to_le_bytes());
        packet[42] = 6;
        packet[64] = 0x80;
        packet[74] = 2;
        packet[80] = 2;
        packet[96] = 100;
        packet[100..109].copy_from_slice(&[1, 1, 2, 0, 4, b't', b'e', b's', b't']);
        report.observe(&packet, &plan, b"test");
        packet[12] = 3;
        packet[42] = 1;
        report.observe(&packet, &plan, b"test");
        assert_eq!(report.frames, 0);
        packet[42] = 6;
        report.observe(&packet, &plan, b"tes");
        packet[104] = 5;
        report.observe(&packet, &plan, b"test");
        assert_eq!(report.channel, None);
        packet[104] = 4;
        report.observe(&packet, &plan, b"test");
        assert_eq!(report.channel, Some(6));
    }
}
