//! PES header PTS / DTS read and write (33-bit, 90 kHz).

use crate::ts::{wrap33, PTS_DTS_MASK};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PtsDts {
    pub pts: Option<u64>,
    pub dts: Option<u64>,
}

impl PtsDts {
    /// Timestamp used by tsfix: DTS if present, otherwise PTS.
    pub fn primary(&self) -> Option<u64> {
        self.dts.or(self.pts)
    }
}

/// True when `stream_id` carries an optional PES header (PTS/DTS possible).
pub fn has_optional_pes_header(stream_id: u8) -> bool {
    !matches!(
        stream_id,
        0xbc | // program_stream_map
        0xbe | // padding_stream
        0xbf | // private_stream_2
        0xf0 | // ECM
        0xf1 | // EMM
        0xff | // program_stream_directory
        0xf2 | // DSMCC
        0xf8 // ITU-T H.222.1 type E
    )
}

/// Decode a 5-byte PES timestamp field.
pub fn decode_timestamp(bytes: &[u8]) -> Option<u64> {
    if bytes.len() < 5 {
        return None;
    }
    // marker bits in positions: byte0 bits0, byte2 bit0, byte4 bit0 should be 1
    let mut ts = 0u64;
    ts |= (u64::from(bytes[0] & 0x0e)) << 29;
    ts |= u64::from(bytes[1]) << 22;
    ts |= (u64::from(bytes[2] & 0xfe)) << 14;
    ts |= u64::from(bytes[3]) << 7;
    ts |= u64::from(bytes[4] & 0xfe) >> 1;
    Some(ts & PTS_DTS_MASK)
}

/// Encode `ts` into 5 bytes with the given 4-bit prefix (e.g. 0b0010 / 0b0011 / 0b0001).
pub fn encode_timestamp(prefix: u8, ts: u64, out: &mut [u8]) {
    debug_assert!(out.len() >= 5);
    let ts = wrap33(ts);
    out[0] = ((prefix & 0x0f) << 4) | ((((ts >> 30) as u8) & 0x07) << 1) | 0x01;
    out[1] = ((ts >> 22) & 0xff) as u8;
    out[2] = ((((ts >> 15) as u8) & 0x7f) << 1) | 0x01;
    out[3] = ((ts >> 7) & 0xff) as u8;
    out[4] = (((ts as u8) & 0x7f) << 1) | 0x01;
}

/// Read PTS/DTS from the start of a PES packet (must begin with 0x000001).
pub fn read_pts_dts(pes: &[u8]) -> Option<PtsDts> {
    if pes.len() < 9 {
        return None;
    }
    if pes[0] != 0x00 || pes[1] != 0x00 || pes[2] != 0x01 {
        return None;
    }
    let stream_id = pes[3];
    if !has_optional_pes_header(stream_id) {
        return Some(PtsDts {
            pts: None,
            dts: None,
        });
    }
    let pts_dts_flags = (pes[7] >> 6) & 0x03;
    let mut off = 9usize;
    match pts_dts_flags {
        0b10 => {
            let pts = decode_timestamp(pes.get(off..off + 5)?)?;
            Some(PtsDts {
                pts: Some(pts),
                dts: None,
            })
        }
        0b11 => {
            let pts = decode_timestamp(pes.get(off..off + 5)?)?;
            off += 5;
            let dts = decode_timestamp(pes.get(off..off + 5)?)?;
            Some(PtsDts {
                pts: Some(pts),
                dts: Some(dts),
            })
        }
        _ => Some(PtsDts {
            pts: None,
            dts: None,
        }),
    }
}

/// Original 4-bit PTS/DTS prefix nibble at the start of a 5-byte timestamp field.
pub fn timestamp_prefix(bytes: &[u8]) -> u8 {
    (bytes[0] >> 4) & 0x0f
}

/// Subtract `offset` (mod 2^33) from PTS and/or DTS fields in-place.
/// Preserves the original PTS/DTS prefix nibbles. Returns true if rewritten.
pub fn apply_offset(pes: &mut [u8], offset: u64) -> bool {
    if pes.len() < 9 {
        return false;
    }
    if pes[0] != 0x00 || pes[1] != 0x00 || pes[2] != 0x01 {
        return false;
    }
    if !has_optional_pes_header(pes[3]) {
        return false;
    }
    let pts_dts_flags = (pes[7] >> 6) & 0x03;
    let mut changed = false;
    match pts_dts_flags {
        0b10 => {
            if pes.len() >= 14 {
                if let Some(ts) = decode_timestamp(&pes[9..14]) {
                    let prefix = timestamp_prefix(&pes[9..14]);
                    encode_timestamp(prefix, wrap33(ts.wrapping_sub(offset)), &mut pes[9..14]);
                    changed = true;
                }
            }
        }
        0b11 => {
            if pes.len() >= 19 {
                if let Some(pts) = decode_timestamp(&pes[9..14]) {
                    let prefix = timestamp_prefix(&pes[9..14]);
                    encode_timestamp(prefix, wrap33(pts.wrapping_sub(offset)), &mut pes[9..14]);
                    changed = true;
                }
                if let Some(dts) = decode_timestamp(&pes[14..19]) {
                    let prefix = timestamp_prefix(&pes[14..19]);
                    encode_timestamp(prefix, wrap33(dts.wrapping_sub(offset)), &mut pes[14..19]);
                    changed = true;
                }
            }
        }
        _ => {}
    }
    changed
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pts_encode_decode() {
        let mut buf = [0u8; 5];
        let ts = 0x1_2345_6789u64 & PTS_DTS_MASK;
        encode_timestamp(0b0010, ts, &mut buf);
        assert_eq!(decode_timestamp(&buf), Some(ts));
        assert_eq!(buf[0] >> 4, 0b0010);
        assert_eq!(buf[0] & 1, 1);
        assert_eq!(buf[2] & 1, 1);
        assert_eq!(buf[4] & 1, 1);
    }

    #[test]
    fn read_write_pts_only() {
        let mut pes = vec![
            0x00, 0x00, 0x01, 0xe0, // video
            0x00, 0x00, // length
            0x80, // '10' + flags
            0x80, // PTS only
            0x05, // header data length
            0, 0, 0, 0, 0,
        ];
        encode_timestamp(0b0010, 90_000, &mut pes[9..14]);
        let got = read_pts_dts(&pes).unwrap();
        assert_eq!(got.pts, Some(90_000));
        assert_eq!(got.dts, None);
        assert!(apply_offset(&mut pes, 1000));
        let got = read_pts_dts(&pes).unwrap();
        assert_eq!(got.pts, Some(89_000));
    }

    #[test]
    fn primary_prefers_dts() {
        let v = PtsDts {
            pts: Some(1),
            dts: Some(2),
        };
        assert_eq!(v.primary(), Some(2));
    }
}
