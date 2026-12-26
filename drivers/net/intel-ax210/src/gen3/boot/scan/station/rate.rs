//! Legacy rate selection for the non-aggregated station queue.
const ANTENNA_A: u32 = 1 << 14;
const OFDM: u32 = 1 << 8;
// (500 kbit/s units in the rates IE, rate_n_flags v2 modulation and index).
const RATES: [(u8, u32); 12] = [
    (2, 0),
    (4, 1),
    (11, 2),
    (12, OFDM),
    (18, OFDM | 1),
    (22, 3),
    (24, OFDM | 2),
    (36, OFDM | 3),
    (48, OFDM | 4),
    (72, OFDM | 5),
    (96, OFDM | 6),
    (108, OFDM | 7),
];
pub(super) const BOOT_RATE: u32 = ANTENNA_A;

#[derive(Clone, Copy, Default)]
pub(super) struct Supported(u16);

impl Supported {
    pub(super) fn include(&mut self, ie: &[u8]) {
        for rate in ie {
            if let Some(index) = RATES.iter().position(|&(units, _)| units == rate & 0x7f) {
                self.0 |= 1 << index;
            }
        }
    }
}

pub(super) struct Control {
    supported: Supported,
    current: usize,
    successes: u8,
    failures: u8,
    probe: Option<usize>,
    // Subset of outstanding slots submitted at the current rate. Clear
    // on each change, even if we later return to that same rate.
    samples: u128,
}

impl Control {
    pub(super) fn new(mut supported: Supported) -> Self {
        if supported.0 == 0 {
            supported.0 = 1;
        }
        Self {
            current: supported.0.trailing_zeros() as usize,
            supported,
            successes: 0,
            failures: 0,
            probe: None,
            samples: 0,
        }
    }

    fn higher(&self) -> Option<usize> {
        (self.current + 1..RATES.len()).find(|&i| self.supported.0 & (1 << i) != 0)
    }

    pub(super) fn tx_bps(&self) -> u32 {
        u32::from(RATES[self.current].0) * 500_000
    }

    // Only called for a reserved slot after all fallible submission checks.
    pub(super) fn select(&mut self, index: usize) -> u32 {
        if self.successes >= 10
            && self.probe.is_none()
            && let Some(next) = self.higher()
        {
            self.probe = Some(index);
            self.successes = 0;
            return ANTENNA_A | RATES[next].1;
        }
        self.samples |= 1u128 << index;
        ANTENNA_A | RATES[self.current].1
    }

    // TX_RSP v6/v7: failure_frame counts unacknowledged attempts. Neither
    // DIRECT_DONE nor a locally cancelled transmit proves reception.
    pub(super) fn complete(&mut self, index: usize, status: u8, retries: u8) -> Option<u8> {
        let clean = status == 1 && retries == 0;
        if self.probe == Some(index) {
            self.probe = None;
            self.successes = 0;
            if !clean {
                return None;
            }
            self.current = self.higher()?;
        } else {
            let bit = 1u128 << index;
            if self.samples & bit == 0 {
                return None;
            }
            self.samples &= !bit;
            if clean {
                self.successes = self.successes.saturating_add(1);
                self.failures = 0;
                return None;
            }
            self.successes = 0;
            if !(matches!(status, 0x82 | 0x83) || (status == 1 && retries >= 2)) {
                self.failures = 0;
                return None;
            }
            self.failures = self.failures.saturating_add(1);
            if self.failures < 2 {
                return None;
            }
            self.current = (0..self.current)
                .rev()
                .find(|&i| self.supported.0 & (1 << i) != 0)?;
        }
        self.samples = 0;
        self.probe = None;
        self.successes = 0;
        self.failures = 0;
        Some(RATES[self.current].0)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_an_acknowledged_probe_promotes_an_advertised_rate() {
        // Basic CCK 1, basic OFDM 6, extended OFDM 24 and an unknown rate.
        let mut beacon = [0u8; 50];
        beacon[10] = 2;
        beacon[16] = 2;
        beacon[32] = 100;
        beacon[36..].copy_from_slice(&[
            0, 4, b't', b'e', b's', b't', 1, 2, 0x82, 0x8c, 50, 2, 48, 127,
        ]);
        let peer = super::super::Candidate::parse(&beacon, 0, b"test", 6).unwrap();
        let mut rate = Control::new(peer.rates);
        for _ in 0..12 {
            assert_eq!(rate.select(0), 0x4000);
            assert_eq!(rate.complete(0, 2, 0), None);
        }
        for probe_result in [0x82, 1] {
            for _ in 0..10 {
                assert_eq!(rate.select(1), 0x4000);
                assert_eq!(rate.complete(1, 1, 0), None);
            }
            assert_eq!(rate.select(127), 0x4100);
            assert_eq!(rate.tx_bps(), 1_000_000);
            assert_eq!(rate.select(2), 0x4000);
            assert_eq!(
                rate.complete(127, probe_result, 0),
                (probe_result == 1).then_some(12)
            );
            assert_eq!(rate.complete(2, 0x83, 0), None);
        }
        // A late failure from the old rate must not count toward fallback.
        assert_eq!(rate.select(0), 0x4100);
        assert_eq!(rate.complete(0, 0x82, 0), None);
        for _ in 0..10 {
            assert_eq!(rate.select(1), 0x4100);
            assert_eq!(rate.complete(1, 1, 0), None);
        }
        assert_eq!(rate.select(3), 0x4104);
        assert_eq!(rate.complete(3, 1, 0), Some(48));
        for _ in 0..12 {
            assert_eq!(rate.select(0), 0x4104);
            assert_eq!(rate.complete(0, 1, 0), None);
        }
        assert_eq!(rate.select(2), 0x4104);
        assert_eq!(rate.complete(2, 1, 2), None);
        assert_eq!(rate.select(3), 0x4104);
        assert_eq!(rate.complete(3, 0x83, 0), Some(12));
        assert_eq!(rate.select(4), 0x4100);
        assert_eq!(rate.tx_bps(), 6_000_000);
    }

    #[test]
    fn absent_or_unknown_rates_never_enable_a_faster_mode() {
        let mut supported = Supported::default();
        supported.include(&[0, 0xff, 0x7e]);
        let mut rate = Control::new(supported);
        for _ in 0..32 {
            assert_eq!(rate.select(0), BOOT_RATE);
            assert_eq!(rate.complete(0, 1, 0), None);
        }
    }
}
