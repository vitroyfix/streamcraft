//! Timestamp jump repair for MPEG-TS (byte-identical to the Python reference).
//!
//! Per PID, `typical` is the median of the last few positive normal steps.
//! A step on PID X is a jump only if `signed_step > typical[X] + 45000` or
//! `signed_step < -45000` (with cold-start / other-PID fallback). Then
//! `(unsigned_step - typical)` is added to the shared offset. Only video
//! (0xE0-0xEF) and audio (0xC0-0xDF) PES drive jump detection; every
//! timestamped PES and every PCR still gets the offset. PES is rewritten
//! before PCR in the same packet; PTS/DTS prefix nibbles are preserved.

use std::collections::{HashMap, VecDeque};

use crate::pcr;
use crate::pes::{self, PtsDts};
use crate::ts::{
    payload, payload_unit_start, pid, wrap33, TsError, PTS_DTS_MOD, TS_PACKET_SIZE, TS_SYNC,
};

/// Jump threshold: 0.5 seconds at 90 kHz.
pub const JUMP_THRESHOLD: u64 = 45_000;
/// Recent positive steps kept per PID; typical = median of this window.
pub const RECENT_STEPS: usize = 8;
/// Only these PES stream IDs drive jump detection (ISO 13818-1 Table 2-22).
/// Other timestamped PES (e.g. 0xBD subtitles, 0xFD) still receive the offset.
pub const VIDEO_STREAM_IDS: core::ops::RangeInclusive<u8> = 0xe0..=0xef;
pub const AUDIO_STREAM_IDS: core::ops::RangeInclusive<u8> = 0xc0..=0xdf;

/// True for MPEG video (0xE0-0xEF) and audio (0xC0-0xDF) stream IDs.
fn detects_jumps(stream_id: u8) -> bool {
    VIDEO_STREAM_IDS.contains(&stream_id) || AUDIO_STREAM_IDS.contains(&stream_id)
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TsFixStats {
    pub packets: usize,
    pub pes_timestamps: usize,
    pub jumps: usize,
    pub final_offset: u64,
    pub pcrs_adjusted: usize,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TsFixError {
    Ts(TsError),
}

impl core::fmt::Display for TsFixError {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        match self {
            TsFixError::Ts(e) => write!(f, "{e}"),
        }
    }
}

impl From<TsError> for TsFixError {
    fn from(value: TsError) -> Self {
        TsFixError::Ts(value)
    }
}

type RecentSteps = HashMap<u16, VecDeque<i64>>;

fn median(values: &[i64]) -> i64 {
    let mut ordered = values.to_vec();
    ordered.sort_unstable();
    ordered[ordered.len() / 2]
}

fn deque_median(samples: &VecDeque<i64>) -> i64 {
    let tmp: Vec<i64> = samples.iter().copied().collect();
    median(&tmp)
}

/// Median of pid's recent normal steps; else median of other PIDs'; else 0.
fn typical_for(pid: u16, recent_steps: &RecentSteps) -> i64 {
    if let Some(samples) = recent_steps.get(&pid) {
        if !samples.is_empty() {
            return deque_median(samples);
        }
    }
    let others: Vec<i64> = recent_steps
        .values()
        .filter(|v| !v.is_empty())
        .map(deque_median)
        .collect();
    if others.is_empty() {
        0
    } else {
        median(&others)
    }
}

/// Signed step on the 33-bit timeline in (-2^32, 2^32].
fn signed_delta(prev: u64, curr: u64) -> i64 {
    let raw = wrap33(curr.wrapping_sub(prev));
    if raw > (PTS_DTS_MOD >> 1) {
        (raw as i64) - (PTS_DTS_MOD as i64)
    } else {
        raw as i64
    }
}

/// Jump iff signed_step > typical + JUMP_THRESHOLD or signed_step < -JUMP_THRESHOLD.
/// Cold start (no samples anywhere): only a large backward step is a jump.
fn is_jump(step_signed: i64, pid: u16, recent_steps: &RecentSteps) -> bool {
    let thr = JUMP_THRESHOLD as i64;
    if let Some(samples) = recent_steps.get(&pid) {
        if !samples.is_empty() {
            let typ = deque_median(samples);
            return step_signed > typ + thr || step_signed < -thr;
        }
    }
    let others: Vec<i64> = recent_steps
        .values()
        .filter(|v| !v.is_empty())
        .map(deque_median)
        .collect();
    if !others.is_empty() {
        let typ = median(&others);
        return step_signed > typ + thr || step_signed < -thr;
    }
    step_signed < -thr
}

fn push_recent(recent_steps: &mut RecentSteps, pid: u16, step_signed: i64) {
    let bucket = recent_steps
        .entry(pid)
        .or_insert_with(|| VecDeque::with_capacity(RECENT_STEPS));
    if bucket.len() == RECENT_STEPS {
        bucket.pop_front();
    }
    bucket.push_back(step_signed);
}

/// Repair timestamp jumps in-place. Trailing non-aligned bytes are left untouched.
pub fn fix_timestamps(data: &mut [u8]) -> Result<TsFixStats, TsFixError> {
    if data.len() < TS_PACKET_SIZE {
        return Ok(TsFixStats {
            packets: 0,
            pes_timestamps: 0,
            jumps: 0,
            final_offset: 0,
            pcrs_adjusted: 0,
        });
    }

    let n = data.len() - (data.len() % TS_PACKET_SIZE);
    let mut offset: u64 = 0;
    let mut recent_steps: RecentSteps = HashMap::new();
    let mut prev_out: HashMap<u16, u64> = HashMap::new();

    let mut packets = 0usize;
    let mut pes_timestamps = 0usize;
    let mut jumps = 0usize;
    let mut pcrs_adjusted = 0usize;

    let mut base = 0usize;
    while base < n {
        packets += 1;
        if data[base] != TS_SYNC {
            base += TS_PACKET_SIZE;
            continue;
        }

        let packet_pid = pid(&data[base..base + TS_PACKET_SIZE]);
        let pusi = (data[base + 1] >> 6) & 0x01 != 0;
        let packet_end = base + TS_PACKET_SIZE;

        // PES first so a jump updates offset before PCR in the same packet.
        if pusi {
            if let Some(payload_off) = payload_offset_abs(data, base) {
                if payload_off < packet_end {
                    if let Some(parsed) =
                        parse_pes_timestamps(data, payload_off, packet_end)
                    {
                        let (pts, dts, pts_off, dts_off, timeline) = parsed;
                        pes_timestamps += 1;

                        if detects_jumps(data[payload_off + 3]) {
                            let mut corrected = wrap33(timeline.wrapping_sub(offset));
                            if let Some(&prev) = prev_out.get(&packet_pid) {
                                let step = wrap33(corrected.wrapping_sub(prev));
                                let step_signed = signed_delta(prev, corrected);
                                if is_jump(step_signed, packet_pid, &recent_steps) {
                                    let typ = typical_for(packet_pid, &recent_steps);
                                    // Match Python: (offset + step - typ) % 2^33
                                    offset = {
                                        let v =
                                            (offset as i128) + (step as i128) - (typ as i128);
                                        let m = PTS_DTS_MOD as i128;
                                        (((v % m) + m) % m) as u64
                                    };
                                    corrected = wrap33(timeline.wrapping_sub(offset));
                                    jumps += 1;
                                } else if step_signed > 0 {
                                    push_recent(&mut recent_steps, packet_pid, step_signed);
                                }
                            }
                            prev_out.insert(packet_pid, corrected);
                        }

                        if let (Some(pts_v), Some(off)) = (pts, pts_off) {
                            let prefix = (data[off] >> 4) & 0x0f;
                            pes::encode_timestamp(
                                prefix,
                                wrap33(pts_v.wrapping_sub(offset)),
                                &mut data[off..off + 5],
                            );
                        }
                        if let (Some(dts_v), Some(off)) = (dts, dts_off) {
                            let prefix = (data[off] >> 4) & 0x0f;
                            pes::encode_timestamp(
                                prefix,
                                wrap33(dts_v.wrapping_sub(offset)),
                                &mut data[off..off + 5],
                            );
                        }
                    }
                }
            }
        }

        if let Some(pcr_off) = pcr_offset_abs(data, base) {
            if pcr_off + 6 <= packet_end {
                let pcr_base = read_pcr_base_at(data, pcr_off);
                write_pcr_base_at(data, pcr_off, wrap33(pcr_base.wrapping_sub(offset)));
                pcrs_adjusted += 1;
            }
        }

        base += TS_PACKET_SIZE;
    }

    Ok(TsFixStats {
        packets,
        pes_timestamps,
        jumps,
        final_offset: offset,
        pcrs_adjusted,
    })
}

fn payload_offset_abs(buf: &[u8], base: usize) -> Option<usize> {
    let afc = (buf[base + 3] >> 4) & 0x03;
    if afc == 0 || afc == 2 {
        return None;
    }
    if afc == 1 {
        return Some(base + 4);
    }
    let adapt_len = buf[base + 4] as usize;
    Some(base + 5 + adapt_len)
}

fn pcr_offset_abs(buf: &[u8], base: usize) -> Option<usize> {
    let afc = (buf[base + 3] >> 4) & 0x03;
    if afc != 2 && afc != 3 {
        return None;
    }
    let adapt_len = buf[base + 4] as usize;
    if adapt_len < 7 {
        return None;
    }
    let flags = buf[base + 5];
    if flags & 0x10 == 0 {
        return None;
    }
    Some(base + 6)
}

fn read_pcr_base_at(buf: &[u8], off: usize) -> u64 {
    (u64::from(buf[off]) << 25)
        | (u64::from(buf[off + 1]) << 17)
        | (u64::from(buf[off + 2]) << 9)
        | (u64::from(buf[off + 3]) << 1)
        | (u64::from(buf[off + 4]) >> 7)
}

fn write_pcr_base_at(buf: &mut [u8], off: usize, pcr_base: u64) {
    let pcr_base = wrap33(pcr_base);
    let reserved = (buf[off + 4] >> 1) & 0x3f;
    let ext_hi = buf[off + 4] & 0x01;
    buf[off] = ((pcr_base >> 25) & 0xff) as u8;
    buf[off + 1] = ((pcr_base >> 17) & 0xff) as u8;
    buf[off + 2] = ((pcr_base >> 9) & 0xff) as u8;
    buf[off + 3] = ((pcr_base >> 1) & 0xff) as u8;
    buf[off + 4] = (((pcr_base & 1) as u8) << 7) | (reserved << 1) | ext_hi;
}

fn parse_pes_timestamps(
    buf: &[u8],
    pes_off: usize,
    limit: usize,
) -> Option<(Option<u64>, Option<u64>, Option<usize>, Option<usize>, u64)> {
    if pes_off + 9 > limit {
        return None;
    }
    if buf[pes_off] != 0x00 || buf[pes_off + 1] != 0x00 || buf[pes_off + 2] != 0x01 {
        return None;
    }
    let stream_id = buf[pes_off + 3];
    if !pes::has_optional_pes_header(stream_id) {
        return None;
    }
    let flags = buf[pes_off + 7];
    let pts_dts_flags = (flags >> 6) & 0x03;
    let hdr_len = buf[pes_off + 8] as usize;
    let data_start = pes_off + 9;
    if data_start + hdr_len > limit {
        return None;
    }

    let (pts, dts, pts_off, dts_off) = match pts_dts_flags {
        0x02 => {
            if hdr_len < 5 {
                return None;
            }
            let pts = pes::decode_timestamp(&buf[data_start..data_start + 5])?;
            (Some(pts), None, Some(data_start), None)
        }
        0x03 => {
            if hdr_len < 10 {
                return None;
            }
            let pts = pes::decode_timestamp(&buf[data_start..data_start + 5])?;
            let dts = pes::decode_timestamp(&buf[data_start + 5..data_start + 10])?;
            (Some(pts), Some(dts), Some(data_start), Some(data_start + 5))
        }
        _ => return None,
    };

    let timeline = dts.or(pts)?;
    Some((pts, dts, pts_off, dts_off, timeline))
}

/// Collect timeline entries for inspect.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TimelineEvent {
    pub packet_index: usize,
    pub pid: u16,
    pub pts_dts: Option<PtsDts>,
    pub pcr: Option<pcr::Pcr>,
    pub byte_offset: usize,
}

pub fn inspect_timeline(data: &[u8]) -> Result<Vec<TimelineEvent>, TsFixError> {
    let mut out = Vec::new();
    let n = data.len() / TS_PACKET_SIZE;
    for i in 0..n {
        let start = i * TS_PACKET_SIZE;
        let packet = &data[start..start + TS_PACKET_SIZE];
        if packet[0] != TS_SYNC {
            continue;
        }
        let pcr_val = pcr::read_pcr(packet);
        let mut pts_dts = None;
        if payload_unit_start(packet) {
            if let Ok(pl) = payload(packet) {
                pts_dts = pes::read_pts_dts(pl).filter(|p| p.pts.is_some() || p.dts.is_some());
            }
        }
        if pcr_val.is_some() || pts_dts.as_ref().is_some_and(|p| p.pts.is_some() || p.dts.is_some())
        {
            out.push(TimelineEvent {
                packet_index: i,
                pid: pid(packet),
                pts_dts,
                pcr: pcr_val,
                byte_offset: start,
            });
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pes::{encode_timestamp, read_pts_dts};
    use crate::ts::TS_SYNC;

    fn pes_packet(pid: u16, stream_id: u8, pts: u64, dts: Option<u64>) -> [u8; 188] {
        let mut pkt = [0xffu8; 188];
        pkt[0] = TS_SYNC;
        pkt[1] = 0x40 | (((pid >> 8) as u8) & 0x1f);
        pkt[2] = (pid & 0xff) as u8;
        pkt[3] = 0x10;
        let pl = &mut pkt[4..];
        pl[0] = 0x00;
        pl[1] = 0x00;
        pl[2] = 0x01;
        pl[3] = stream_id;
        pl[4] = 0x00;
        pl[5] = 0x00;
        pl[6] = 0x80;
        if let Some(d) = dts {
            pl[7] = 0xc0;
            pl[8] = 10;
            encode_timestamp(0b0011, pts, &mut pl[9..14]);
            encode_timestamp(0b0001, d, &mut pl[14..19]);
        } else {
            pl[7] = 0x80;
            pl[8] = 5;
            encode_timestamp(0b0010, pts, &mut pl[9..14]);
        }
        pkt
    }

    fn pcr_packet(pid: u16, base: u64) -> [u8; 188] {
        let mut pkt = [0xffu8; 188];
        pkt[0] = TS_SYNC;
        pkt[1] = ((pid >> 8) as u8) & 0x1f;
        pkt[2] = (pid & 0xff) as u8;
        pkt[3] = 0x20;
        pkt[4] = 183;
        pkt[5] = 0x10;
        pcr::write_pcr(
            &mut pkt,
            pcr::Pcr {
                base,
                extension: 0,
            },
        );
        pkt
    }

    #[test]
    fn removes_forward_jump() {
        let mut buf = Vec::new();
        buf.extend_from_slice(&pes_packet(0x100, 0xe0, 0, Some(0)));
        buf.extend_from_slice(&pes_packet(0x100, 0xe0, 3000, Some(3000)));
        buf.extend_from_slice(&pes_packet(0x100, 0xe0, 67_000, Some(67_000)));
        buf.extend_from_slice(&pcr_packet(0x100, 67_000));

        let stats = fix_timestamps(&mut buf).unwrap();
        assert_eq!(stats.jumps, 1);
        assert_eq!(stats.pes_timestamps, 3);
        // typ=3000, unsigned step=64000 → offset=61000
        assert_eq!(stats.final_offset, 61_000);

        let p2 = read_pts_dts(&buf[376 + 4..564]).unwrap();
        assert_eq!(p2.dts, Some(6000));
        let pcr_val = pcr::read_pcr(&buf[564..752]).unwrap();
        assert_eq!(pcr_val.base, wrap33(67_000 - 61_000));
    }

    #[test]
    fn audio_half_second_cadence_is_not_a_jump() {
        // AAC-like PES every 0.5 s (45000 ticks). Old absolute >45000 test would
        // fire; cadence-relative test must not.
        let audio_pid = 0x101;
        let step = 45_000u64;
        let mut buf = Vec::new();
        for i in 0..10u64 {
            buf.extend_from_slice(&pes_packet(audio_pid, 0xc0, i * step, None));
        }
        // Real splice after established cadence.
        buf.extend_from_slice(&pes_packet(
            audio_pid,
            0xc0,
            9 * step + 64 * 90_000,
            None,
        ));

        let stats = fix_timestamps(&mut buf).unwrap();
        assert_eq!(stats.jumps, 1);
        // After 9 normal steps of 45000, typ≈45000; unsigned jump step =
        // 64*90000, offset = 5760000 - 45000 = 5715000
        assert_eq!(stats.final_offset, 64 * 90_000 - 45_000);

        // All pre-jump timestamps unchanged (offset applied only after jump).
        for i in 0..10u64 {
            let off = (i as usize) * 188 + 4;
            let got = read_pts_dts(&buf[off..off + 184]).unwrap();
            assert_eq!(got.pts, Some(i * step));
        }
        let last = read_pts_dts(&buf[10 * 188 + 4..11 * 188]).unwrap();
        assert_eq!(last.pts, Some(10 * step));
    }

    #[test]
    fn cold_start_forward_step_establishes_typical() {
        let mut recent = RecentSteps::new();
        // No samples anywhere: forward 45000 is not a jump.
        assert!(!is_jump(45_000, 0x100, &recent));
        assert!(is_jump(-50_000, 0x100, &recent));
        push_recent(&mut recent, 0x100, 45_000);
        // With typical 45000, need > 90000 to jump forward.
        assert!(!is_jump(45_000, 0x100, &recent));
        assert!(!is_jump(90_000, 0x100, &recent));
        assert!(is_jump(90_001, 0x100, &recent));
    }

    #[test]
    fn preserves_pts_prefix_nibble() {
        let mut pkt = pes_packet(0x100, 0xe0, 90_000, None);
        pkt[4 + 9] = (pkt[4 + 9] & 0x0f) | (0x0a << 4);
        let mut buf = pkt.to_vec();
        fix_timestamps(&mut buf).unwrap();
        assert_eq!((buf[4 + 9] >> 4) & 0x0f, 0x0a);
    }

    #[test]
    fn no_jump_small_steps() {
        let mut buf = Vec::new();
        for i in 0..5u64 {
            buf.extend_from_slice(&pes_packet(0x101, 0xe0, i * 3000, None));
        }
        let stats = fix_timestamps(&mut buf).unwrap();
        assert_eq!(stats.jumps, 0);
        assert_eq!(stats.final_offset, 0);
    }

    #[test]
    fn typical_for_median_of_window_and_fallback() {
        let mut recent = RecentSteps::new();
        for s in [100i64, 300, 200, 400] {
            push_recent(&mut recent, 1, s);
        }
        // sorted [100,200,300,400], len//2 = 2 → 300
        assert_eq!(typical_for(1, &recent), 300);
        // PID 9 falls back to median of other PIDs' medians (=300)
        assert_eq!(typical_for(9, &recent), 300);
        assert_eq!(typical_for(9, &RecentSteps::new()), 0);
    }

    #[test]
    fn signed_delta_wrap() {
        let half = (PTS_DTS_MOD >> 1) as u64;
        assert_eq!(signed_delta(10, 20), 10);
        assert_eq!(signed_delta(20, 10), -10);
        assert_eq!(signed_delta(0, half), half as i64);
        assert_eq!(signed_delta(0, half + 1), (half as i64) + 1 - (PTS_DTS_MOD as i64));
    }
}
