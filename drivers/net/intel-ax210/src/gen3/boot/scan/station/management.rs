//! API 72 station and TVQM management queue. Frames use separate, bounded DMA slots
//! held until the device has stopped.
use core::sync::atomic::{Ordering, fence};

use dma_api::{ContiguousArray, DmaDirection};
use wifi_wpa2::{HandshakeAction, Wpa2Handshake};

use super::{
    super::{ERRORS, INT, MPDU, ScanRequest},
    BootError, Candidate, Nic, Prepared,
};
use crate::gen3::{PAGE, buffer};

mod ccmp;
const COUNT: usize = 128;
const AUTH: u8 = 0xb0;
const ASSOC: u8 = 0x00;
const DISASSOC: u8 = 0xa0;

pub(in crate::gen3) struct Management {
    ring: ContiguousArray<u8>,
    lengths: ContiguousArray<u8>,
    frames: ContiguousArray<u8>,
    id: u16,
    producer: u16,
    submitted: usize,
    pending: u128,
    rates: super::rate::Control,
    signal_dbm: Option<i8>,
    link: Option<(ccmp::Port, Candidate, [u8; 6], usize)>,
}

impl Prepared {
    pub(in crate::gen3::boot::scan) fn allocate_management(
        &mut self,
        nic: &Nic<'_>,
        cursor: &mut usize,
        ap: &Candidate,
    ) -> Result<u16, BootError> {
        let mut sta = [0u8; 48];
        sta[2..4].fill(0xff); // aggregation disabled
        sta[8..14].copy_from_slice(&ap.bssid);
        sta[24..28].copy_from_slice(&0x3c020000u32.to_le_bytes()); // 20 MHz, SISO
        let tx = Management {
            ring: buffer(&self.dma, COUNT * 256, DmaDirection::ToDevice)?,
            lengths: buffer(&self.dma, PAGE, DmaDirection::ToDevice)?,
            frames: buffer(&self.dma, COUNT * 2048, DmaDirection::Bidirectional)?,
            id: 0,
            producer: 0,
            submitted: 0,
            pending: 0,
            rates: super::rate::Control::new(ap.rates),
            signal_dbm: None,
            link: None,
        };
        let mut cfg = [0u8; 24];
        cfg[1] = 15; // management TID
        cfg[2] = 1; // TX_QUEUE_CFG_ENABLE_QUEUE
        cfg[4] = (COUNT.ilog2() - 3) as u8;
        cfg[8..16].copy_from_slice(&tx.lengths.dma_addr().as_u64().to_le_bytes());
        cfg[16..].copy_from_slice(&tx.ring.dma_addr().as_u64().to_le_bytes());
        self.management = Some(tx);
        for (index, cmd, body) in [
            (super::ADD_STA, 0x18u8, sta.as_slice()),
            (super::ADD_STA + 1, 0x1d, &cfg),
        ] {
            let start = 2944 + (index - super::ADD_STA) * 64;
            self.descriptor(index, start, body.len())?;
            let buffer = self.scan_commands.as_mut().ok_or(BootError::ScanConfig)?;
            let header = [cmd, 1, index as u8, 0, body.len() as u8, 0, 0, 0];
            for (offset, byte) in header.into_iter().chain(body.iter().copied()).enumerate() {
                buffer.set_cpu(start + offset, byte);
            }
            buffer.prepare_for_device(start..start + 8 + body.len());
            nic.send(index)?;
            let tx = self.management.as_mut().ok_or(BootError::ScanConfig)?;
            self.rings.wait_for(
                nic,
                cursor,
                0x100 + u16::from(cmd),
                Some(index as u16),
                |data| {
                    if cmd == 0x18 {
                        let status = data.try_into().map(u32::from_le_bytes).unwrap_or(u32::MAX);
                        if status & 0xff != 1 {
                            return Err(BootError::Queue(status));
                        }
                    } else {
                        if data.len() != 8 {
                            return Err(BootError::Queue(data.len() as u32));
                        }
                        tx.id = u16::from_le_bytes([data[0], data[1]]);
                        tx.producer = u16::from_le_bytes([data[4], data[5]]);
                        if !(1..512).contains(&tx.id) {
                            return Err(BootError::Queue(u32::from(tx.id)));
                        }
                    }
                    Ok(())
                },
            )?;
        }
        Ok(self.management.as_ref().ok_or(BootError::ScanConfig)?.id)
    }

    // SESSION_PROTECTION_CMD v1 gives the unassociated MAC time on the
    // chosen channel. Firmware sends a v2 start notification separately from
    // the command reply. Accept either ordering, but require both.
    async fn reserve_channel(
        &mut self,
        nic: &Nic<'_>,
        cursor: &mut usize,
        request: &mut ScanRequest<'_>,
    ) -> Result<(), BootError> {
        const START: usize = 3072;
        const INDEX: usize = super::RESERVE;
        self.descriptor(INDEX, START, 24)?;
        let payload = self.scan_commands.as_mut().ok_or(BootError::ScanConfig)?;
        let mut cmd = [0u8; 32];
        cmd[..8].copy_from_slice(&[5, 3, INDEX as u8, 0, 24, 0, 0, 0]);
        cmd[12] = 1; // FW_CTXT_ACTION_ADD on MAC zero
        cmd[20..24].copy_from_slice(&2929u32.to_le_bytes()); // 3 s in TUs
        for (offset, byte) in cmd.into_iter().enumerate() {
            payload.set_cpu(START + offset, byte);
        }
        payload.prepare_for_device(START..START + cmd.len());
        nic.send(INDEX)?;
        let mut reply = false;
        let mut started = false;
        for _ in 0..self.rings.receive.len() {
            if !core::future::poll_fn(|_| request.waiter.poll_wait(&request.irq)).await {
                break;
            }
            let cause = nic.read(INT)?;
            if cause & ERRORS != 0 {
                return Err(BootError::Fault {
                    command: 0x305,
                    interrupt: cause,
                    index: *cursor,
                });
            }
            let head = self.rings.head();
            if head < *cursor || head > self.rings.receive.len() {
                return Err(BootError::Notification(head));
            }
            while *cursor < head {
                let index = *cursor;
                *cursor += 1;
                self.rings.packet(index, |group, cmd, seq, data| {
                    match (group, cmd) {
                        (3, 5) if seq == INDEX as u16 => reply = true,
                        (3, 0xfb)
                            if data.len() == 16 && data[..4] == [0; 4] && data[12..] == [0; 4] =>
                        {
                            if data[4..12] != [1, 0, 0, 0, 1, 0, 0, 0] {
                                return Some(Err(BootError::Channel { reply, started }));
                            }
                            started = true;
                        }
                        _ => {}
                    }
                    Some(Ok(()))
                })?;
            }
            if reply && started {
                return Ok(());
            }
        }
        Err(BootError::Channel { reply, started })
    }

    pub(in crate::gen3::boot::scan) async fn associate(
        &mut self,
        nic: &Nic<'_>,
        cursor: &mut usize,
        request: &mut ScanRequest<'_>,
        ap: &Candidate,
        addr: [u8; 6],
    ) -> Result<(u16, bool, bool), BootError> {
        let seed = request
            .credentials
            .as_ref()
            .map(|keys| u64::from_le_bytes(keys.nonce[..8].try_into().unwrap()));
        let mut port: Option<ccmp::Port> = None;
        let mut started = false;
        let mut handshake = request
            .credentials
            .take()
            .map(|keys| Wpa2Handshake::new(*keys.pmk, ap.bssid, addr, *keys.nonce));
        let mut received = false;
        let mut final_index = None;
        let mut confirmed = false;
        let mut step = 0;
        self.reserve_channel(nic, cursor, request).await?;
        let mut encrypted = 0;
        let mut accepted_frames = 0;
        'exchange: for subtype in [AUTH, ASSOC] {
            nic.check_radio()?;
            self.management
                .as_mut()
                .ok_or(BootError::ScanConfig)?
                .send(nic, subtype, ap, addr, request.ssid)?;
            let mut status = 0xff;
            let mut associated = None;
            for _ in 0..self.rings.receive.len() {
                if !core::future::poll_fn(|_| request.waiter.poll_wait(&request.irq)).await {
                    if started {
                        request.waiter.progress(status, encrypted, accepted_frames);
                    }
                    if let Some(aid) = associated {
                        if !confirmed && handshake.is_some() {
                            return Err(BootError::HandshakeTimeout { step, tx: status });
                        }
                        return Ok((aid, received, confirmed));
                    }
                    return Err(BootError::Management {
                        subtype,
                        tx: status,
                        status: 0xffff,
                    });
                }
                let cause = nic.read(INT)?;
                if cause & ERRORS != 0 {
                    return Err(BootError::Fault {
                        command: 0x1c,
                        interrupt: cause,
                        index: *cursor,
                    });
                }
                let head = self.rings.head();
                if head < *cursor || head > self.rings.receive.len() {
                    return Err(BootError::Notification(head));
                }
                let tx = self.management.as_mut().ok_or(BootError::ScanConfig)?;
                let mut accepted = None;

                while *cursor < head {
                    let index = *cursor;
                    *cursor += 1;
                    let result = self.rings.packet(index, |group, cmd, seq, data| {
                        if group > 1 {
                            return None;
                        }
                        if cmd == 0x1c && data.len() >= 44 && data[36..38] == tx.id.to_le_bytes() {
                            status = data[40];
                            if final_index == Some(seq as u8) && status == 1 {
                                confirmed = true;
                            }
                        }
                        if cmd != MPDU {
                            return None;
                        }
                        if started {
                            if data.len() >= 86
                                && data[65] & 0x42 == 0x42
                                && data[74..80] == ap.bssid
                                && (data[68..74] == addr || data[68..74] == [0xff; 6])
                            {
                                encrypted += 1;
                            }
                            let frame = port.as_mut()?.receive(data)?;
                            accepted_frames += 1;
                            let packet = request.waiter.check_frame(frame)?;
                            let protected = port.as_mut()?.protect(&packet)?;
                            return tx.send(nic, 0x41, ap, addr, &protected).err().map(Err);
                        }
                        // The AP can send M1 in the same IRQ batch as the association response.
                        if associated.is_some() || (subtype == ASSOC && accepted.is_some()) {
                            let key = eapol_key(data, ap, addr)?;
                            if !received && !is_m1(key) {
                                return None;
                            }
                            received = true;
                            let state = handshake.as_mut()?;
                            if final_index.is_some() {
                                return None;
                            }
                            let action = match state.process(key) {
                                Ok(action) => action,
                                Err(error) => return Some(Err(BootError::Wpa(error))),
                            };
                            let result = match action {
                                HandshakeAction::SendM2(pdu) => {
                                    step = 2;
                                    status = 0xff;
                                    tx.send(nic, 8, ap, addr, &pdu)
                                }
                                HandshakeAction::InstallKeys(keys) => {
                                    // Do not open the data port until M4 is acknowledged.
                                    final_index = Some((usize::from(tx.producer) % COUNT) as u8);
                                    step = 4;
                                    status = 0xff;
                                    let result = tx.send(nic, 8, ap, addr, &keys.m4);
                                    port = Some(ccmp::Port::new(keys, addr, ap));
                                    result
                                }
                            };
                            return result.err().map(Err);
                        }
                        let (code, aid) = response(data, subtype, ap, addr)?;
                        Some(if code == 0 {
                            Ok(aid)
                        } else {
                            Err(BootError::Management {
                                subtype,
                                tx: status,
                                status: code,
                            })
                        })
                    })?;
                    if result.is_some() {
                        accepted = result;
                    }
                }
                if let Some(aid) = accepted {
                    if subtype == AUTH {
                        continue 'exchange;
                    }
                    associated = Some(aid);
                }
                if let Some(aid) = associated {
                    if confirmed && !started {
                        self.activate_station(nic, cursor, ap, aid)?;
                        status = 0xff;
                        let tx = self.management.as_mut().ok_or(BootError::ScanConfig)?;
                        if request.mode == super::super::ScanMode::Station {
                            tx.link = Some((
                                port.take().ok_or(BootError::ScanConfig)?,
                                ap.clone(),
                                addr,
                                *cursor,
                            ));
                            return Ok((aid, true, true));
                        }
                        let Some(frame) = request
                            .waiter
                            .begin_check(addr, seed.ok_or(BootError::ScanConfig)?)
                        else {
                            return Ok((aid, received, true));
                        };
                        let mpdu = port
                            .as_mut()
                            .and_then(|p| p.protect(&frame))
                            .ok_or(BootError::ScanConfig)?;
                        tx.send(nic, 0x41, ap, addr, &mpdu)?;
                        started = true;
                    }
                    if request.waiter.verified() || (received && handshake.is_none()) {
                        return Ok((aid, received, confirmed));
                    }
                    continue;
                }
                if !matches!(status, 0xff | 1 | 2) {
                    return Err(BootError::Management {
                        subtype,
                        tx: status,
                        status: 0xffff,
                    });
                }
            }
            return Err(BootError::Notification(*cursor));
        }
        Err(BootError::Notification(*cursor))
    }
}

impl Management {
    pub(in crate::gen3::boot) fn status(&self) -> Option<crate::gen3::StationInfo> {
        let (_, peer, ..) = self.link.as_ref()?;
        Some(crate::gen3::StationInfo {
            bssid: peer.bssid,
            tx_bps: self.rates.tx_bps(),
            signal_dbm: self.signal_dbm,
        })
    }

    // Only the current authenticated station can leave its own BSS. The
    // queue is retired immediately afterwards, so no slot can be reused.
    pub(in crate::gen3::boot) fn leave(&mut self, nic: &Nic<'_>) -> Result<(u16, u8), BootError> {
        if !self.can_send() {
            return Err(BootError::QueueFull(self.id));
        }
        let (_, peer, local, _) = self.link.as_ref().ok_or(BootError::ScanConfig)?;
        let index = (usize::from(self.producer) % COUNT) as u8;
        self.send(nic, DISASSOC, &peer.clone(), *local, &[])?;
        Ok((self.id, index))
    }

    pub(in crate::gen3::boot) fn can_send(&self) -> bool {
        self.pending & (1u128 << (usize::from(self.producer) % COUNT)) == 0
    }

    pub(in crate::gen3::boot) fn connected(&self) -> Option<([u8; 6], usize)> {
        self.link
            .as_ref()
            .map(|(_, _, local, cursor)| (*local, *cursor))
    }
    pub(in crate::gen3::boot) fn transmit(
        &mut self,
        nic: &Nic<'_>,
        frame: &[u8],
    ) -> Result<u8, BootError> {
        if !self.can_send() {
            return Err(BootError::ScanConfig);
        }
        let (port, peer, local, _) = self.link.as_mut().ok_or(BootError::ScanConfig)?;
        let packet = port.protect(frame).ok_or(BootError::ScanConfig)?;
        let peer = peer.clone();
        let local = *local;
        let index = (usize::from(self.producer) % COUNT) as u8;
        self.send(nic, 0x41, &peer, local, &packet)?;
        self.pending |= 1u128 << index;
        Ok(index)
    }
    pub(in crate::gen3::boot) fn decode(
        &mut self,
        cmd: u8,
        seq: u16,
        data: &[u8],
    ) -> Option<crate::gen3::StationEvent> {
        use crate::gen3::StationEvent;
        match cmd {
            MPDU => {
                let (port, peer, local, _) = self.link.as_mut()?;
                if peer_left(data, peer, *local) {
                    return Some(StationEvent::LinkLost);
                }
                let frame = port.receive(data)?;
                // API 72 RX_MPDU v3: chain energies precede the channel byte.
                // Sample only authenticated traffic from the current BSS.
                if let Some(energy) = data[40..42]
                    .iter()
                    .copied()
                    .filter(|v| (1..=127).contains(v))
                    .min()
                {
                    self.signal_dbm = Some(-(energy as i8));
                }
                Some(StationEvent::Receive(frame))
            }
            0xa2 if self.link.is_some() && missed_beacons(data) => Some(StationEvent::LinkLost),
            0x1c if data.len() >= 44 && data[36..38] == self.id.to_le_bytes() => {
                let index = seq as u8;
                if usize::from(index) >= COUNT || self.pending & (1u128 << index) == 0 {
                    return None;
                }
                self.pending &= !(1u128 << index);
                let new_rate_500kbps = self.rates.complete(usize::from(index), data[40], data[3]);
                Some(StationEvent::Complete {
                    index,
                    new_rate_500kbps,
                })
            }
            _ => None,
        }
    }

    fn send(
        &mut self,
        nic: &Nic<'_>,
        subtype: u8,
        ap: &Candidate,
        addr: [u8; 6],
        payload: &[u8],
    ) -> Result<(), BootError> {
        let index = usize::from(self.producer) % COUNT;
        nic.check_radio()?;
        if (self.link.is_none() && self.submitted >= 8)
            || match subtype {
                0x41 => !(25..=2016).contains(&payload.len()),
                8 => payload.len() > 192,
                _ => payload.len() > 32,
            }
        {
            return Err(BootError::ScanConfig);
        }
        let slot = index * 2048;
        if self.submitted >= COUNT {
            self.frames.complete_for_cpu(slot..slot + 2048);
            self.ring.complete_for_cpu(index * 256..(index + 1) * 256);
            self.lengths.complete_for_cpu(index * 2..index * 2 + 2);
        }
        self.submitted += 1;
        let mut packet = [0u8; 2048];
        // Short command header, TX_CMD v10, then the 24-byte management header.
        packet[0] = 0x1c;
        packet[2] = index as u8;
        packet[3] = (self.id & 31) as u8;
        packet[6] = 7; // explicit rate, no protection before keys, high priority
        packet[8..12].copy_from_slice(&(12u32 << 8).to_le_bytes());
        let rate = if self.link.is_some() && subtype == 0x41 {
            self.rates.select(index)
        } else {
            super::rate::BOOT_RATE
        };
        packet[20..24].copy_from_slice(&rate.to_le_bytes());
        packet[32] = subtype;
        packet[36..42].copy_from_slice(&ap.bssid);
        packet[42..48].copy_from_slice(&addr);
        packet[48..54].copy_from_slice(&ap.bssid);
        let body = if subtype == 0x41 {
            packet[32..32 + payload.len()].copy_from_slice(payload);
            packet[54..56].copy_from_slice(&(((self.submitted - 1) as u16) << 4).to_le_bytes());
            payload.len() - 24
        } else if subtype == 8 {
            packet[33] = 1; // To DS, plaintext until key installation
            packet[54..56].copy_from_slice(&(((self.submitted - 1) as u16) << 4).to_le_bytes());
            packet[56..64].copy_from_slice(&[0xaa, 0xaa, 3, 0, 0, 0, 0x88, 0x8e]);
            packet[64..64 + payload.len()].copy_from_slice(payload);
            8 + payload.len()
        } else if subtype == AUTH {
            packet[58] = 1; // Open System authentication transaction 1
            6
        } else if subtype == DISASSOC {
            packet[54..56].copy_from_slice(&(((self.submitted - 1) as u16) << 4).to_le_bytes());
            packet[56..58].copy_from_slice(&8u16.to_le_bytes()); // STA leaving this BSS
            2
        } else {
            packet[54] = 0x10;
            packet[56..62].copy_from_slice(&[0x11, 0x04, 10, 0, 0, payload.len() as u8]);
            packet[62..62 + payload.len()].copy_from_slice(payload);
            let ies = [
                1, 8, 0x82, 0x84, 0x8b, 0x96, 12, 18, 24, 36, 50, 4, 48, 72, 96, 108, 48, 20, 1, 0,
                0, 15, 172, 4, 1, 0, 0, 15, 172, 4, 1, 0, 0, 15, 172, 2, 0, 0,
            ];
            let start = 62 + payload.len();
            packet[start..start + ies.len()].copy_from_slice(&ies);
            6 + payload.len() + ies.len()
        };
        let length = (24 + body) as u16;
        packet[4..6].copy_from_slice(&length.to_le_bytes());
        for (n, b) in packet[..56 + body].iter().copied().enumerate() {
            self.frames.set_cpu(slot + n, b);
        }
        self.frames.prepare_for_device(slot..slot + 56 + body);
        let base = self.frames.dma_addr().as_u64() + slot as u64;
        let mut descriptor = [0u8; 32];
        descriptor[0] = 3;
        for (n, (offset, len)) in [(0, 20u16), (20, 36), (56, body as u16)]
            .into_iter()
            .enumerate()
        {
            let at = 2 + 10 * n;
            descriptor[at..at + 2].copy_from_slice(&len.to_le_bytes());
            descriptor[at + 2..at + 10].copy_from_slice(&(base + offset).to_le_bytes());
        }
        for (n, b) in descriptor.into_iter().enumerate() {
            self.ring.set_cpu(index * 256 + n, b);
        }
        self.ring.prepare_for_device(index * 256..(index + 1) * 256);
        for (n, b) in length.to_le_bytes().into_iter().enumerate() {
            self.lengths.set_cpu(index * 2 + n, b);
        }
        self.lengths.prepare_for_device(index * 2..index * 2 + 2);
        self.producer = self.producer.wrapping_add(1);
        fence(Ordering::SeqCst);
        nic.write(0x460, (u32::from(self.id) << 16) | u32::from(self.producer));
        Ok(())
    }
}

// MISSED_BEACON_NTFY_API_S_VER_3, MAC_CONTEXT 0. The short threshold
// only indicates a beacon loss; use the driver's long connection-loss limit.
fn missed_beacons(data: &[u8]) -> bool {
    data.len() == 20
        && data[..4] == [0; 4]
        && u32::from_le_bytes([data[8], data[9], data[10], data[11]]) > 16
}

fn peer_left(data: &[u8], peer: &Candidate, local: [u8; 6]) -> bool {
    let Some((desc, body)) = data.split_at_checked(64) else {
        return false;
    };
    let len = usize::from(u16::from_le_bytes([desc[0], desc[1]]));
    let pad = if desc[3] & 0x20 != 0 { 2 } else { 0 };
    len >= 26
        && len + pad <= body.len()
        && desc[12] & 3 == 3
        && desc[42] == peer.channel
        && matches!(body[0], 0xa0 | 0xc0)
        && body[1] & !0x08 == 0
        && body[22] & 0x0f == 0
        && (body[4..10] == local || body[4..10] == [0xff; 6])
        && body[10..16] == peer.bssid
        && body[16..22] == peer.bssid
}

fn response(data: &[u8], subtype: u8, ap: &Candidate, addr: [u8; 6]) -> Option<(u16, u16)> {
    let (desc, body) = data.split_at_checked(64)?;
    let len = usize::from(u16::from_le_bytes([desc[0], desc[1]]));
    let pad = if desc[3] & 0x20 != 0 { 2 } else { 0 };
    let frame = body.get(..len + pad)?;
    if len < 30
        || desc[12] & 3 != 3
        || desc[42] != ap.channel
        || frame[4..10] != addr
        || frame[10..16] != ap.bssid
        || frame[16..22] != ap.bssid
    {
        return None;
    }
    let fields = &frame[24 + pad..];
    if subtype == AUTH && frame[0] == AUTH && fields[..4] == [0, 0, 2, 0] {
        Some((u16::from_le_bytes([fields[4], fields[5]]), 0))
    } else if subtype == ASSOC && frame[0] == 0x10 {
        let code = u16::from_le_bytes([fields[2], fields[3]]);
        let aid = u16::from_le_bytes([fields[4], fields[5]]) & 0x3fff;
        (code != 0 || (1..=2007).contains(&aid)).then_some((code, aid))
    } else {
        None
    }
}

fn is_m1(key: &[u8]) -> bool {
    key.get(5..7) == Some(&[0, 0x8a])
}

// Only deliver intact From-DS EAPOL-Key frames from the selected authenticator.
fn eapol_key<'a>(data: &'a [u8], ap: &Candidate, addr: [u8; 6]) -> Option<&'a [u8]> {
    let (desc, body) = data.split_at_checked(64)?;
    let len = usize::from(u16::from_le_bytes([desc[0], desc[1]]));
    let pad = if desc[3] & 0x20 == 0 { 0 } else { 2 };
    let frame = body.get(..len + pad)?;
    if len < 24
        || desc[12] & 3 != 3
        || desc[42] != ap.channel
        || frame[1] & 0xc7 != 2
        || frame[22] & 15 != 0
        || frame[4..10] != addr
        || frame[10..16] != ap.bssid
        || frame[16..22] != ap.bssid
    {
        return None;
    }
    let header = match frame[0] {
        8 => 24,
        0x88 if len >= 26 && frame[24] & 0x80 == 0 => 26,
        _ => return None,
    };
    let key = frame
        .get(header + pad..)?
        .strip_prefix(&[0xaa, 0xaa, 3, 0, 0, 0, 0x88, 0x8e])?;
    if key.len() < 99
        || !matches!(key[0], 1 | 2)
        || key[1] != 3
        || key[4] != 2
        || key[7..9] != [0, 16]
    {
        return None;
    }
    let end = 4 + usize::from(u16::from_be_bytes([key[2], key[3]]));
    let extra = usize::from(u16::from_be_bytes([key[97], key[98]]));
    if end != 99 + extra || end != key.len() {
        return None;
    }
    Some(key)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn first_key<'a>(data: &'a [u8], ap: &Candidate, addr: [u8; 6]) -> Option<&'a [u8]> {
        eapol_key(data, ap, addr).filter(|key| is_m1(key))
    }

    #[test]
    fn first_message_requires_an_intact_from_ds_key_for_this_station() {
        let ap = Candidate {
            channel: 11,
            bssid: [2; 6],
            interval: 100,
            gp2: 0,
            tsf: 0,
            dtim: None,
            psk_ccmp: true,
            rates: Default::default(),
        };
        let local = [4; 6];
        for (subtype, header, pad) in [(8, 24, 0), (0x88, 26, 2)] {
            let mut data = [0u8; 64 + 28 + 8 + 99];
            data[0] = (header + 8 + 99) as u8;
            data[3] = if pad == 2 { 0x20 } else { 0 };
            data[12] = 3;
            data[42] = 11;
            data[64..66].copy_from_slice(&[subtype, 2]);
            data[68..74].copy_from_slice(&local);
            data[74..86].fill(2);
            let llc = 64 + header + pad;
            data[llc..llc + 8].copy_from_slice(&[0xaa, 0xaa, 3, 0, 0, 0, 0x88, 0x8e]);
            let key = llc + 8;
            data[key..key + 9].copy_from_slice(&[2, 3, 0, 95, 2, 0, 0x8a, 0, 16]);
            assert_eq!(first_key(&data, &ap, local), Some(&data[key..key + 99]));
            assert!(first_key(&data, &ap, [6; 6]).is_none());
            assert!(first_key(&data[..key + 98], &ap, local).is_none());
            for (offset, mask) in [(65, 1), (74, 1), (key + 6, 8), (key + 98, 1)] {
                data[offset] ^= mask;
                assert!(first_key(&data, &ap, local).is_none());
                data[offset] ^= mask;
            }
        }
    }

    #[test]
    fn loss_requires_matching_station_or_long_beacon_gap() {
        let mut notification = [0u8; 20];
        notification[4] = 18;
        notification[8] = 16;
        assert!(!missed_beacons(&notification));
        notification[8] = 17;
        assert!(missed_beacons(&notification));
        assert!(!missed_beacons(&notification[..19]));
        notification[0] = 1;
        assert!(!missed_beacons(&notification));

        let peer = Candidate {
            bssid: [2; 6],
            interval: 100,
            gp2: 0,
            tsf: 0,
            dtim: None,
            channel: 6,
            psk_ccmp: true,
            rates: Default::default(),
        };
        let local = [4; 6];
        let mut data = [0u8; 92];
        data[0] = 26;
        data[12] = 3;
        data[42] = 6;
        data[64] = 0xc0;
        data[68..74].copy_from_slice(&local);
        data[74..86].fill(2);
        assert!(peer_left(&data, &peer, local));
        for offset in [12, 42, 64, 65, 68, 74, 80, 86] {
            let mut invalid = data;
            invalid[offset] ^= 1;
            assert!(!peer_left(&invalid, &peer, local));
        }
        data[64] = 0xa0;
        data[68..74].fill(0xff);
        data[3] = 0x20;
        assert!(peer_left(&data, &peer, local));
        assert!(!peer_left(&data[..91], &peer, local));
    }

    #[test]
    fn association_requires_peer_address_channel_transaction_and_aid() {
        let ap = Candidate {
            channel: 11,
            bssid: [2; 6],
            interval: 100,
            gp2: 0,
            tsf: 0,
            dtim: None,
            psk_ccmp: true,
            rates: Default::default(),
        };
        let local = [4; 6];
        let mut data = [0u8; 94];
        data[0] = 30;
        data[12] = 3;
        data[42] = 11;
        data[64] = AUTH;
        data[68..74].copy_from_slice(&local);
        data[74..86].fill(2);
        data[90] = 1;
        assert_eq!(response(&data, AUTH, &ap, local), None);
        data[90] = 2;
        assert_eq!(response(&data, AUTH, &ap, local), Some((0, 0)));
        data[64] = 0x10;
        data[90] = 0;
        assert_eq!(response(&data, ASSOC, &ap, local), None);
        data[92..94].copy_from_slice(&[7, 0xc0]);
        assert_eq!(response(&data, ASSOC, &ap, local), Some((0, 7)));
        data[42] = 6;
        assert_eq!(response(&data, ASSOC, &ap, local), None);
        data[42] = 11;
        data[74] = 0;
        assert_eq!(response(&data, ASSOC, &ap, local), None);
    }
}
