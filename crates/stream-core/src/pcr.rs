//! Program Clock Reference (PCR) in the TS adaptation field.

use crate::ts::{adaptation_field_control, wrap33, PTS_DTS_MASK, TS_PACKET_SIZE};

/// PCR = base (33-bit, 90 kHz) + extension (9-bit, 27 MHz).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Pcr {
    pub base: u64,
    pub extension: u16,
}

impl Pcr {
    pub fn from_27mhz(ticks: u64) -> Self {
        Self {
            base: wrap33(ticks / 300),
            extension: (ticks % 300) as u16,
        }
    }

    pub fn to_27mhz(self) -> u64 {
        self.base * 300 + u64::from(self.extension)
    }
}

/// Read PCR from a TS packet's adaptation field, if the PCR flag is set.
pub fn read_pcr(packet: &[u8]) -> Option<Pcr> {
    if packet.len() < TS_PACKET_SIZE {
        return None;
    }
    let afc = adaptation_field_control(packet);
    if afc != 2 && afc != 3 {
        return None;
    }
    let af_len = packet[4] as usize;
    if af_len < 7 {
        return None;
    }
    let flags = packet[5];
    if flags & 0x10 == 0 {
        return None;
    }
    // 6 bytes starting at packet[6]
    let b = &packet[6..12];
    let base = (u64::from(b[0]) << 25)
        | (u64::from(b[1]) << 17)
        | (u64::from(b[2]) << 9)
        | (u64::from(b[3]) << 1)
        | (u64::from(b[4]) >> 7);
    let extension = ((u16::from(b[4] & 0x01)) << 8) | u16::from(b[5]);
    Some(Pcr {
        base: base & PTS_DTS_MASK,
        extension: extension & 0x1ff,
    })
}

/// Rewrite PCR base (mod 2^33), preserving reserved bits and extension.
/// Returns false if the packet has no PCR.
pub fn write_pcr_base(packet: &mut [u8], base: u64) -> bool {
    if read_pcr(packet).is_none() {
        return false;
    }
    let base = wrap33(base);
    let reserved = (packet[10] >> 1) & 0x3f;
    let ext_hi = packet[10] & 0x01;
    packet[6] = ((base >> 25) & 0xff) as u8;
    packet[7] = ((base >> 17) & 0xff) as u8;
    packet[8] = ((base >> 9) & 0xff) as u8;
    packet[9] = ((base >> 1) & 0xff) as u8;
    packet[10] = (((base & 1) as u8) << 7) | (reserved << 1) | ext_hi;
    // packet[11] (extension low) unchanged
    true
}

pub fn write_pcr(packet: &mut [u8], pcr: Pcr) -> bool {
    if packet.len() < TS_PACKET_SIZE {
        return false;
    }
    let afc = adaptation_field_control(packet);
    if afc != 2 && afc != 3 {
        return false;
    }
    let af_len = packet[4] as usize;
    if af_len < 7 {
        return false;
    }
    if packet[5] & 0x10 == 0 {
        return false;
    }
    let base = wrap33(pcr.base);
    let ext = pcr.extension & 0x1ff;
    // Preserve the 6 reserved bits already in the PCR field (Python _write_pcr_base).
    let reserved = (packet[10] >> 1) & 0x3f;
    packet[6] = ((base >> 25) & 0xff) as u8;
    packet[7] = ((base >> 17) & 0xff) as u8;
    packet[8] = ((base >> 9) & 0xff) as u8;
    packet[9] = ((base >> 1) & 0xff) as u8;
    packet[10] = (((base & 1) as u8) << 7) | (reserved << 1) | (((ext >> 8) as u8) & 0x01);
    packet[11] = (ext & 0xff) as u8;
    true
}

/// Subtract `offset` from PCR base mod 2^33, preserving reserved/extension bits.
pub fn apply_offset(packet: &mut [u8], offset: u64) -> bool {
    let Some(pcr) = read_pcr(packet) else {
        return false;
    };
    write_pcr_base(packet, wrap33(pcr.base.wrapping_sub(offset)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ts::TS_SYNC;

    fn packet_with_pcr(base: u64, ext: u16) -> [u8; 188] {
        let mut pkt = [0xffu8; 188];
        pkt[0] = TS_SYNC;
        pkt[1] = 0x00;
        pkt[2] = 0x00;
        pkt[3] = 0x20; // adaptation only, CC=0
        pkt[4] = 183; // fill rest
        pkt[5] = 0x10; // PCR flag
        write_pcr(
            &mut pkt,
            Pcr {
                base,
                extension: ext,
            },
        );
        pkt
    }

    #[test]
    fn pcr_roundtrip() {
        let mut pkt = packet_with_pcr(0x1_aaaa_bbbb, 0x123);
        let p = read_pcr(&pkt).unwrap();
        assert_eq!(p.base, 0x1_aaaa_bbbb & PTS_DTS_MASK);
        assert_eq!(p.extension, 0x123);
        assert!(apply_offset(&mut pkt, 100));
        let p2 = read_pcr(&pkt).unwrap();
        assert_eq!(p2.base, wrap33(p.base - 100));
        assert_eq!(p2.extension, 0x123);
    }

    #[test]
    fn pcr_27mhz() {
        let p = Pcr::from_27mhz(300 * 90_000 + 42);
        assert_eq!(p.base, 90_000);
        assert_eq!(p.extension, 42);
        assert_eq!(p.to_27mhz(), 300 * 90_000 + 42);
    }

    #[test]
    fn pcr_preserves_reserved_bits() {
        let mut pkt = packet_with_pcr(1000, 0);
        // Force a non-all-ones reserved pattern (bits 6..1 of byte 10).
        pkt[10] = (pkt[10] & 0x81) | (0b010101 << 1);
        let reserved_before = (pkt[10] >> 1) & 0x3f;
        assert!(write_pcr_base(&mut pkt, 2000));
        let reserved_after = (pkt[10] >> 1) & 0x3f;
        assert_eq!(reserved_before, reserved_after);
        assert_eq!(read_pcr(&pkt).unwrap().base, 2000);
    }
}
