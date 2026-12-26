//! Select one infrastructure BSS and bind an unassociated station to its PHY.
use super::{BootError, Nic, Plan, Prepared};

mod rate;

const BIND_START: usize = super::SCAN_START + super::SCAN_COMMANDS.len();
const ADD_STA: usize = BIND_START + 4;
const RESERVE: usize = ADD_STA + 2;
const ACTIVATE: usize = RESERVE + 1;

#[derive(Clone)]
pub(super) struct Candidate {
    pub(super) bssid: [u8; 6],
    interval: u16,
    pub(super) gp2: u32,
    tsf: u64,
    dtim: Option<(u8, u8)>,
    pub(super) channel: u8,
    pub(super) psk_ccmp: bool,
    rates: rate::Supported,
}

fn unicast(addr: &[u8; 6]) -> bool {
    addr[0] & 1 == 0 && *addr != [0; 6]
}

impl Candidate {
    pub(super) fn parse(frame: &[u8], pad: usize, ssid: &[u8], channel: u8) -> Option<Self> {
        let bssid = frame.get(16..22)?.try_into().ok()?;
        if !unicast(&bssid) || frame[10..16] != bssid {
            return None;
        }
        let fixed = frame.get(24 + pad..36 + pad)?;
        let interval = u16::from_le_bytes([fixed[8], fixed[9]]);
        if interval == 0 {
            return None;
        }
        let mut ies = &frame[36 + pad..];
        let mut dtim = None;
        let mut matched = false;
        let mut rates = rate::Supported::default();
        let mut rsn = None;
        while !ies.is_empty() {
            let (header, rest) = ies.split_at_checked(2)?;
            let (value, next) = rest.split_at_checked(usize::from(header[1]))?;
            match header[0] {
                0 if matched || value != ssid => return None,
                0 => matched = true,
                1 if (1..=8).contains(&value.len()) => rates.include(value),
                50 => rates.include(value),
                3 if value != [channel] => return None,
                5 if value.len() >= 4 && value[0] < value[1] => dtim = Some((value[0], value[1])),
                48 if rsn.is_some() => return None,
                48 => rsn = Some(value),
                _ => {}
            }
            ies = next;
        }
        matched.then(|| Self {
            bssid,
            rates,
            channel,
            interval,
            gp2: 0,
            tsf: u64::from_le_bytes(fixed[..8].try_into().unwrap()),
            dtim,
            psk_ccmp: fixed[10] & 0x13 == 0x11 && rsn.is_some_and(psk_ccmp),
        })
    }
}

fn suites<'a>(data: &mut &'a [u8]) -> Option<&'a [u8]> {
    let (count, rest) = data.split_at_checked(2)?;
    let len = usize::from(u16::from_le_bytes([count[0], count[1]])) * 4;
    let (list, tail) = rest.split_at_checked(len)?;
    *data = tail;
    Some(list)
}

fn psk_ccmp(data: &[u8]) -> bool {
    let Some(mut rest) = data.strip_prefix(&[1, 0, 0, 15, 172, 4]) else {
        return false;
    };
    let (Some(pairwise), Some(akm)) = (suites(&mut rest), suites(&mut rest)) else {
        return false;
    };
    pairwise.as_chunks::<4>().0.contains(&[0, 15, 172, 4])
        && akm.as_chunks::<4>().0.contains(&[0, 15, 172, 2])
}

pub(in crate::gen3::boot) fn device_address(nic: &Nic<'_>) -> Result<[u8; 6], BootError> {
    // TY uses the 22000 CSR base. Prefer the OEM strap, then the OTP.
    for base in [0x388, 0x380] {
        let [a, b, c, d] = u32::from_le(nic.bar.read(base)).to_be_bytes();
        let [_, _, e, f] = u32::from_le(nic.bar.read(base + 4)).to_be_bytes();
        let address = [a, b, c, d, e, f];
        if unicast(&address) {
            return Ok(address);
        }
    }
    Err(BootError::Address)
}

impl Prepared {
    // MAC_CONTEXT_CMD MODIFY after M4. Synchronize the associated station
    // with the AP's TIM and let the host perform both CCMP checks.
    fn activate_station(
        &mut self,
        nic: &Nic<'_>,
        cursor: &mut usize,
        ap: &Candidate,
        aid: u16,
    ) -> Result<(), BootError> {
        let Some((count, period)) = ap.dtim else {
            return Ok(());
        };
        let offset = u32::from(count) * u32::from(ap.interval) * 1024;
        const START: usize = 3136;
        self.descriptor(ACTIVATE, START, 148)?;
        let buffer = self.scan_commands.as_mut().ok_or(BootError::ScanConfig)?;
        buffer.complete_for_cpu(2560..2716);
        let mut cmd = [0u8; 156];
        for (index, b) in cmd.iter_mut().enumerate() {
            *b = buffer.read_cpu(2560 + index).ok_or(BootError::ScanConfig)?;
        }
        cmd[2] = ACTIVATE as u8;
        let mac = &mut cmd[8..];
        mac[4] = 2;
        mac[100] = 1;
        mac[104..108].copy_from_slice(&ap.gp2.wrapping_add(offset).to_le_bytes());
        mac[108..116].copy_from_slice(&ap.tsf.wrapping_add(u64::from(offset)).to_le_bytes());
        mac[124..128].copy_from_slice(&(u32::from(ap.interval) * u32::from(period)).to_le_bytes());
        mac[136..138].copy_from_slice(&aid.to_le_bytes());
        mac[140..144].copy_from_slice(&ap.gp2.to_le_bytes());
        for (index, b) in cmd.iter().enumerate() {
            buffer.set_cpu(START + index, *b);
        }
        buffer.prepare_for_device(START..START + cmd.len());
        nic.send(ACTIVATE)?;
        self.rings
            .wait_for(nic, cursor, 0x128, Some(ACTIVATE as u16), |_| Ok(()))
    }

    pub(super) fn bind_station(
        &mut self,
        nic: &Nic<'_>,
        cursor: &mut usize,
        plan: &Plan,
        station: &Candidate,
        mode: super::ScanMode,
    ) -> Result<[u8; 6], BootError> {
        // Unused tail of the pinned command page, after the 1940-byte scan.
        // PHY 0, MAC 0, TSF 0. Never mark the station associated here.
        let addr = device_address(nic)?;
        let lmac = u8::from(station.channel >= 14);
        let mut mac = [0u8; 148];
        mac[4] = 1; // ADD
        let listener = mode == super::ScanMode::Monitor;
        mac[8] = if listener { 2 } else { 5 }; // LISTENER or BSS_STA
        mac[16..22].copy_from_slice(&addr);
        mac[24..30].copy_from_slice(&station.bssid);
        mac[32] = if lmac == 0 { 0xf } else { 0 };
        mac[36] = 0x15;
        if listener {
            // Keep the station union clear and request beacons only. No
            // promiscuous data, CRC trailer or probe-request filters.
            mac[52] = 0x40;
        } else {
            mac[52] = if matches!(mode, super::ScanMode::Associate | super::ScanMode::Station) {
                0x5c
            } else {
                0x44
            };
            mac[116..118].copy_from_slice(&station.interval.to_le_bytes());
            mac[132] = 10;
        }
        let mut phy = [0u8; 32];
        phy[4] = 1; // ADD the selected channel directly.
        phy[8] = station.channel;
        phy[12] = 1 - lmac;
        phy[16] = lmac;
        let mut rlc = [0u8; 32];
        rlc[4..8].copy_from_slice(&(0x1400 | plan.rx << 1).to_le_bytes());
        let mut binding = [0u8; 28];
        binding[4] = 1;
        binding[12..20].fill(0xff); // unused MAC slots
        binding[24] = lmac;
        for (i, (start, command, body)) in [
            (2752, 0x108u16, phy.as_slice()),
            (2816, 0x508, &rlc),
            (2560, 0x128, &mac),
            (2880, 0x12b, &binding),
        ]
        .into_iter()
        .enumerate()
        {
            let index = BIND_START + i;
            self.descriptor(index, start, body.len())?;
            let buffer = self.scan_commands.as_mut().ok_or(BootError::ScanConfig)?;
            let [cmd, group] = command.to_le_bytes();
            let header = [
                cmd,
                group,
                index as u8,
                0,
                body.len() as u8,
                0,
                0,
                if group == 5 { 2 } else { 0 },
            ];
            for (offset, byte) in header.into_iter().chain(body.iter().copied()).enumerate() {
                buffer.set_cpu(start + offset, byte);
            }
            buffer.prepare_for_device(start..start + 8 + body.len());
            nic.send(index)?;
            self.rings
                .wait_for(nic, cursor, command, Some(index as u16), |data| {
                    if command == 0x12b {
                        let status = data.try_into().map(u32::from_le_bytes).unwrap_or(u32::MAX);
                        if status != 0 {
                            return Err(BootError::Binding(status));
                        }
                    }
                    Ok(())
                })?;
        }
        Ok(addr)
    }
}

mod management;
pub(in crate::gen3) use management::Management;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn station_requires_matching_channel_and_complete_security_suites() {
        let mut beacon = [0u8; 65];
        beacon[10] = 2;
        beacon[16] = 2;
        beacon[32] = 100;
        beacon[34] = 0x11;
        beacon[36..45].copy_from_slice(&[0, 4, b't', b'e', b's', b't', 3, 1, 11]);
        beacon[45..].copy_from_slice(&[
            48, 18, 1, 0, 0, 15, 172, 4, 1, 0, 0, 15, 172, 4, 1, 0, 0, 15, 172, 2,
        ]);
        let candidate = |data: &[u8]| Candidate::parse(data, 0, b"test", 11);
        let target = candidate(&beacon).unwrap();
        assert!(target.psk_ccmp);
        let mut data = [0u8; 64 + 65];
        data[0] = 65;
        data[12] = 3;
        data[42] = 11;
        data[64..].copy_from_slice(&beacon);
        data[64] = 0x80;
        data[68..74].fill(0xff);
        data[88] = 42;
        let timestamp = |bytes: &[u8]| super::super::target_beacon(bytes, &target, b"test");
        assert_eq!(timestamp(&data), Some(42));
        data[64] = 0x50;
        assert_eq!(timestamp(&data), None);
        data[64] = 0x80;
        data[74] = 4;
        data[80] = 4;
        assert_eq!(timestamp(&data), None);
        assert!(candidate(&beacon[..64]).is_none());
        beacon[59] = 2;
        assert!(!candidate(&beacon).unwrap().psk_ccmp);
        beacon[59] = 1;
        beacon[64] = 8;
        assert!(!candidate(&beacon).unwrap().psk_ccmp);
        beacon[44] = 6;
        assert!(candidate(&beacon).is_none());
    }
}
