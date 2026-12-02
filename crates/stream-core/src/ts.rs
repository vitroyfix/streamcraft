//! MPEG-TS 188-byte packet helpers.

pub const TS_PACKET_SIZE: usize = 188;
pub const TS_SYNC: u8 = 0x47;
pub const PTS_DTS_MOD: u64 = 1 << 33;
pub const PTS_DTS_MASK: u64 = PTS_DTS_MOD - 1;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TsError {
    BadSync,
    Truncated,
    BadLength,
}

impl core::fmt::Display for TsError {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        match self {
            TsError::BadSync => write!(f, "TS sync byte missing"),
            TsError::Truncated => write!(f, "truncated TS data"),
            TsError::BadLength => write!(f, "invalid TS field length"),
        }
    }
}

#[inline]
pub fn wrap33(v: u64) -> u64 {
    v & PTS_DTS_MASK
}

#[inline]
pub fn is_sync(packet: &[u8]) -> bool {
    !packet.is_empty() && packet[0] == TS_SYNC
}

#[inline]
pub fn pid(packet: &[u8]) -> u16 {
    (((packet[1] & 0x1f) as u16) << 8) | packet[2] as u16
}

#[inline]
pub fn payload_unit_start(packet: &[u8]) -> bool {
    packet[1] & 0x40 != 0
}

#[inline]
pub fn adaptation_field_control(packet: &[u8]) -> u8 {
    (packet[3] >> 4) & 0x03
}

#[inline]
pub fn continuity_counter(packet: &[u8]) -> u8 {
    packet[3] & 0x0f
}

/// Byte offset of the payload inside a 188-byte packet, if any.
pub fn payload_offset(packet: &[u8]) -> Result<Option<usize>, TsError> {
    if packet.len() < TS_PACKET_SIZE {
        return Err(TsError::Truncated);
    }
    if !is_sync(packet) {
        return Err(TsError::BadSync);
    }
    let afc = adaptation_field_control(packet);
    let mut off = 4usize;
    if afc == 0 {
        return Ok(None);
    }
    if afc == 2 || afc == 3 {
        if packet.len() < 5 {
            return Err(TsError::Truncated);
        }
        let af_len = packet[4] as usize;
        off = 5 + af_len;
        if off > TS_PACKET_SIZE {
            return Err(TsError::BadLength);
        }
    }
    if afc == 1 || afc == 3 {
        if off >= TS_PACKET_SIZE {
            Ok(None)
        } else {
            Ok(Some(off))
        }
    } else {
        Ok(None)
    }
}

pub fn payload<'a>(packet: &'a [u8]) -> Result<&'a [u8], TsError> {
    match payload_offset(packet)? {
        Some(off) => Ok(&packet[off..TS_PACKET_SIZE]),
        None => Ok(&[]),
    }
}

pub fn payload_mut<'a>(packet: &'a mut [u8]) -> Result<&'a mut [u8], TsError> {
    match payload_offset(packet)? {
        Some(off) => Ok(&mut packet[off..TS_PACKET_SIZE]),
        None => Ok(&mut []),
    }
}

/// Iterate 188-byte packets in `data`. Trailing partial bytes are ignored.
pub fn packets(data: &[u8]) -> impl Iterator<Item = &[u8]> {
    data.chunks_exact(TS_PACKET_SIZE)
}

/// Iterate mutable 188-byte packets.
pub fn packets_mut(data: &mut [u8]) -> impl Iterator<Item = &mut [u8]> {
    data.chunks_exact_mut(TS_PACKET_SIZE)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_packet(pusi: bool, afc: u8, af_len: u8, payload_byte: u8) -> [u8; 188] {
        let mut pkt = [0xffu8; 188];
        pkt[0] = TS_SYNC;
        pkt[1] = if pusi { 0x40 } else { 0x00 };
        pkt[2] = 0x11; // PID 0x11
        pkt[3] = (afc << 4) | 0x01;
        let mut off = 4usize;
        if afc == 2 || afc == 3 {
            pkt[4] = af_len;
            off = 5 + af_len as usize;
        }
        if afc == 1 || afc == 3 {
            for b in pkt.iter_mut().take(188).skip(off) {
                *b = payload_byte;
            }
        }
        pkt
    }

    #[test]
    fn payload_no_adaptation() {
        let pkt = sample_packet(true, 1, 0, 0xab);
        assert_eq!(pid(&pkt), 0x11);
        assert!(payload_unit_start(&pkt));
        let p = payload(&pkt).unwrap();
        assert_eq!(p.len(), 184);
        assert!(p.iter().all(|&b| b == 0xab));
    }

    #[test]
    fn payload_with_adaptation() {
        let pkt = sample_packet(false, 3, 10, 0xcd);
        let p = payload(&pkt).unwrap();
        assert_eq!(p.len(), 188 - 5 - 10);
        assert!(p.iter().all(|&b| b == 0xcd));
    }
}
