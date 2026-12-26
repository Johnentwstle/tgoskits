//! Bounded CCMP-128 data path for a single non-QoS station session.
//! Use RustCrypto for all encryption and tag verification.
use aes::Aes128;
use ccm::{
    Ccm, KeyInit,
    aead::{Aead, Payload},
    consts::{U8, U13},
};
use wifi_wpa2::HandshakeKeys;

use crate::gen3::alloc::vec::Vec;
type Cipher = Ccm<Aes128, U8, U13>;

pub(super) struct Port {
    keys: HandshakeKeys,
    local: [u8; 6],
    peer: [u8; 6],
    channel: u8,
    sent: u64,
    received: [[u64; 17]; 2],
}

impl Port {
    pub(super) fn new(keys: HandshakeKeys, local: [u8; 6], ap: &super::Candidate) -> Self {
        Self {
            keys,
            local,
            peer: ap.bssid,
            channel: ap.channel,
            sent: 0,
            received: [[0; 17]; 2],
        }
    }

    // The caller must reserve a new descriptor per packet. Never reuse a PN,
    // even if the subsequent submission fails.
    pub(super) fn protect(&mut self, frame: &[u8]) -> Option<Vec<u8>> {
        if frame.len() < 14
            || frame.len() > 1514
            || frame[6..12] != self.local
            || self.sent >= (1u64 << 48) - 1
        {
            return None;
        }
        self.sent += 1;
        let mut header = [0u8; 24];
        header[..2].copy_from_slice(&[8, 0x41]);
        header[4..10].copy_from_slice(&self.peer);
        header[10..16].copy_from_slice(&self.local);
        header[16..22].copy_from_slice(&frame[..6]);
        let pn = self.sent.to_le_bytes();
        let mut output = header.to_vec();
        output.extend_from_slice(&[pn[0], pn[1], 0, 0x20, pn[2], pn[3], pn[4], pn[5]]);
        let mut plain = Vec::from([0xaa, 0xaa, 3, 0, 0, 0]);
        plain.extend_from_slice(&frame[12..]);
        let (aad, nonce) = metadata(&header, self.sent, None);
        let cipher = Cipher::new((&self.keys.temporal_key).into());
        output.extend_from_slice(
            &cipher
                .encrypt(
                    &nonce.into(),
                    Payload {
                        msg: &plain,
                        aad: &aad[..22],
                    },
                )
                .ok()?,
        );
        Some(output)
    }

    pub(super) fn receive(&mut self, data: &[u8]) -> Option<Vec<u8>> {
        let (desc, body) = data.split_at_checked(64)?;
        let len = usize::from(u16::from_le_bytes([desc[0], desc[1]]));
        let pad = if desc[3] & 0x20 == 0 { 0 } else { 2 };
        let frame = body.get(..len + pad)?;
        if len < 48
            || desc[12] & 3 != 3
            || desc[42] != self.channel
            || frame[1] & 0xc7 != 0x42
            || frame[22] & 15 != 0
            || frame[10..16] != self.peer
        {
            return None;
        }
        let qos = match frame[0] {
            8 => None,
            0x88 if frame[24] & 0x80 == 0 => Some(frame[24] & 15),
            _ => return None,
        };
        let group = frame[4] & 1 != 0;
        if (!group && frame[4..10] != self.local) || (group && frame[4..10] != [0xff; 6]) {
            return None;
        }
        let offset = if qos.is_some() { 26 } else { 24 };
        // On Gen3 the two padding bytes (if present) follow the IV.
        // With firmware decryption disabled padding can precede the IV.
        let offset = if pad > 0 && frame[offset + 3] & 0x20 == 0 {
            offset + pad
        } else {
            offset
        };
        let iv = &frame[offset..offset + 8];
        let kid = if group { self.keys.group_key_index } else { 0 };
        if iv[2] != 0 || iv[3] != 0x20 | (kid << 6) {
            return None;
        }
        let pn = u64::from_le_bytes([iv[0], iv[1], iv[4], iv[5], iv[6], iv[7], 0, 0]);
        let last = &mut self.received[usize::from(group)][usize::from(qos.unwrap_or(16))];
        if pn <= *last {
            return None;
        }
        let key = if group {
            self.keys.group_key.as_slice()
        } else {
            &self.keys.temporal_key
        };
        let cipher = Cipher::new_from_slice(key).ok()?;
        let (aad, nonce) = metadata(frame, pn, qos);
        let plain = cipher
            .decrypt(
                &nonce.into(),
                Payload {
                    msg: &frame[if qos.is_some() { 26 } else { 24 } + 8 + pad..],
                    aad: &aad[..if qos.is_some() { 24 } else { 22 }],
                },
            )
            .ok()?;
        *last = pn;
        let payload = plain.strip_prefix(&[0xaa, 0xaa, 3, 0, 0, 0])?;
        if !matches!(payload.get(..2)?, [8, 0] | [8, 6]) {
            return None;
        }
        let mut eth = frame[4..10].to_vec();
        eth.extend_from_slice(&frame[16..22]);
        eth.extend_from_slice(payload);
        Some(eth)
    }
}

// IEEE 802.11 CCMP AAD excludes Duration and mutable sequence bits.
fn metadata(header: &[u8], pn: u64, qos: Option<u8>) -> ([u8; 24], [u8; 13]) {
    let mut aad = [0; 24];
    aad[0] = header[0] & 0x8f;
    aad[1] = header[1] & 0xc7;
    aad[2..20].copy_from_slice(&header[4..22]);
    aad[20] = header[22] & 15;
    aad[22] = qos.unwrap_or(0);
    let mut nonce = [0; 13];
    nonce[0] = aad[22];
    nonce[1..7].copy_from_slice(&header[10..16]);
    nonce[7..].copy_from_slice(&pn.to_be_bytes()[2..]);
    (aad, nonce)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::gen3::alloc::vec;

    #[test]
    fn accept_only_fresh_authenticated_frames_and_keep_tx_numbers_unique() {
        let ap = super::super::Candidate {
            channel: 11,
            bssid: [2; 6],
            interval: 100,
            gp2: 0,
            tsf: 0,
            dtim: None,
            psk_ccmp: true,
            rates: Default::default(),
        };
        let keys = HandshakeKeys {
            m4: vec![],
            temporal_key: [9; 16],
            group_key: vec![5; 16],
            group_key_index: 1,
        };
        let mut port = Port::new(keys, [4; 6], &ap);
        let mut input = vec![0; 64 + 24 + 8];
        input[0] = 24 + 8 + 9 + 8;
        input[12] = 3;
        input[42] = 11;
        input[64..66].copy_from_slice(&[8, 0x42]);
        input[68..74].fill(4);
        input[74..80].fill(2);
        input[80..86].fill(6);
        input[88] = 1;
        input[91] = 0x20;
        let mut aad = [0; 22];
        aad[..2].copy_from_slice(&[8, 0x42]);
        aad[2..8].fill(4);
        aad[8..14].fill(2);
        aad[14..20].fill(6);
        let nonce = [0, 2, 2, 2, 2, 2, 2, 0, 0, 0, 0, 0, 1];
        let cipher = Cipher::new((&[9; 16]).into());
        let bytes = cipher
            .encrypt(
                &nonce.into(),
                Payload {
                    msg: &[0xaa, 0xaa, 3, 0, 0, 0, 8, 6, 7],
                    aad: &aad,
                },
            )
            .unwrap();
        input.extend_from_slice(&bytes);
        input[96] ^= 1;
        assert!(port.receive(&input).is_none());
        input[96] ^= 1;
        let mut frame = port.receive(&input).unwrap();
        assert_eq!(&frame[12..], &[8, 6, 7]);
        assert!(port.receive(&input).is_none());
        frame[..6].fill(6);
        frame[6..12].fill(4);
        assert_eq!(port.protect(&frame).unwrap()[24], 1);
        assert_eq!(port.protect(&frame).unwrap()[24], 2);
    }
}
