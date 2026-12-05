#!/usr/bin/env python3
"""Repair MPEG-TS timestamp jumps in place (188-byte packets, shared offset)."""

from __future__ import annotations

import argparse
import sys
from collections import deque
from typing import Deque, Dict, Optional

TS_PACKET_SIZE = 188
PTS_MOD = 1 << 33
JUMP_THRESHOLD = 45000  # 0.5 s at 90 kHz
# Recent positive steps kept per PID; typical = median of this window.
_RECENT_STEPS = 8

# Stream IDs whose PES header has no PTS/DTS fields (ISO 13818-1).
_NO_PTS_DTS_STREAM_IDS = frozenset(
    {0xBC, 0xBE, 0xBF, 0xF0, 0xF1, 0xF2, 0xF8, 0xFF}
)
# Only these PES stream IDs drive jump detection (ISO 13818-1 Table 2-22).
# Other timestamped PES (e.g. 0xBD subtitles, 0xFD) still receive the offset.
_VIDEO_STREAM_ID_MIN, _VIDEO_STREAM_ID_MAX = 0xE0, 0xEF
_AUDIO_STREAM_ID_MIN, _AUDIO_STREAM_ID_MAX = 0xC0, 0xDF


def _detects_jumps(stream_id: int) -> bool:
    """True for MPEG video (0xE0-0xEF) and audio (0xC0-0xDF) stream IDs."""
    return (
        _VIDEO_STREAM_ID_MIN <= stream_id <= _VIDEO_STREAM_ID_MAX
        or _AUDIO_STREAM_ID_MIN <= stream_id <= _AUDIO_STREAM_ID_MAX
    )


def _read_pts(buf: bytearray, off: int) -> int:
    b0 = buf[off]
    b1 = buf[off + 1]
    b2 = buf[off + 2]
    b3 = buf[off + 3]
    b4 = buf[off + 4]
    return (
        ((b0 & 0x0E) << 29)
        | (b1 << 22)
        | ((b2 & 0xFE) << 14)
        | (b3 << 7)
        | ((b4 & 0xFE) >> 1)
    )


def _write_pts(buf: bytearray, off: int, ts: int, prefix: int) -> None:
    ts &= PTS_MOD - 1
    buf[off] = ((prefix & 0xF) << 4) | (((ts >> 30) & 0x7) << 1) | 0x01
    buf[off + 1] = (ts >> 22) & 0xFF
    buf[off + 2] = (((ts >> 15) & 0x7F) << 1) | 0x01
    buf[off + 3] = (ts >> 7) & 0xFF
    buf[off + 4] = ((ts & 0x7F) << 1) | 0x01


def _pts_prefix(buf: bytearray, off: int) -> int:
    """Return the original 4-bit PTS/DTS prefix nibble at off."""
    return (buf[off] >> 4) & 0x0F


def _median(values: list[int]) -> int:
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def _typical_for(pid: int, recent_steps: Dict[int, Deque[int]]) -> int:
    """Median of pid's recent normal steps; else median of other PIDs'; else 0."""
    samples = recent_steps.get(pid)
    if samples:
        return _median(list(samples))
    others = [_median(list(v)) for v in recent_steps.values() if v]
    if not others:
        return 0
    return _median(others)


def _signed_delta(prev: int, curr: int) -> int:
    """Signed step on the 33-bit timeline in (-2^32, 2^32]."""
    raw = (curr - prev) % PTS_MOD
    if raw > (PTS_MOD >> 1):
        return raw - PTS_MOD
    return raw


def _is_jump(
    step_signed: int, pid: int, recent_steps: Dict[int, Deque[int]]
) -> bool:
    """
    Jump iff signed_step > typical + JUMP_THRESHOLD (forward splice) or
    signed_step < -JUMP_THRESHOLD (large backward). typical is the median of
    that PID's recent positive steps. Before this PID has samples, compare
    against other PIDs' medians; on a cold start only a large backward step
    is a jump (the first forward step establishes typical).
    """
    samples = recent_steps.get(pid)
    if samples:
        typ = _median(list(samples))
        return step_signed > typ + JUMP_THRESHOLD or step_signed < -JUMP_THRESHOLD
    others = [_median(list(v)) for v in recent_steps.values() if v]
    if others:
        typ = _median(others)
        return step_signed > typ + JUMP_THRESHOLD or step_signed < -JUMP_THRESHOLD
    return step_signed < -JUMP_THRESHOLD


def _read_pcr_base(buf: bytearray, off: int) -> int:
    return (
        (buf[off] << 25)
        | (buf[off + 1] << 17)
        | (buf[off + 2] << 9)
        | (buf[off + 3] << 1)
        | (buf[off + 4] >> 7)
    )


def _write_pcr_base(buf: bytearray, off: int, pcr_base: int) -> None:
    pcr_base &= PTS_MOD - 1
    reserved = (buf[off + 4] >> 1) & 0x3F
    ext_hi = buf[off + 4] & 0x01
    buf[off] = (pcr_base >> 25) & 0xFF
    buf[off + 1] = (pcr_base >> 17) & 0xFF
    buf[off + 2] = (pcr_base >> 9) & 0xFF
    buf[off + 3] = (pcr_base >> 1) & 0xFF
    buf[off + 4] = ((pcr_base & 0x01) << 7) | (reserved << 1) | ext_hi
    # buf[off + 5] (extension low) unchanged


def _payload_offset(buf: bytearray, base: int) -> Optional[int]:
    """Return index of first payload byte, or None if no payload."""
    afc = (buf[base + 3] >> 4) & 0x03
    if afc == 0 or afc == 2:
        return None
    if afc == 1:
        return base + 4
    # adaptation + payload
    adapt_len = buf[base + 4]
    return base + 5 + adapt_len


def _pcr_offset(buf: bytearray, base: int) -> Optional[int]:
    """Return index of PCR base (6 bytes total field), or None."""
    afc = (buf[base + 3] >> 4) & 0x03
    if afc != 2 and afc != 3:
        return None
    adapt_len = buf[base + 4]
    # flags byte + 6-byte PCR must fit inside the adaptation field
    if adapt_len < 7:
        return None
    flags = buf[base + 5]
    if not (flags & 0x10):
        return None
    # PCR starts immediately after flags
    return base + 6


def _parse_pes_timestamps(
    buf: bytearray, pes_off: int, limit: int
) -> Optional[tuple[Optional[int], Optional[int], Optional[int], Optional[int], int]]:
    """
    Parse PTS/DTS from a PES header starting at pes_off.

    Returns (pts, dts, pts_off, dts_off, timeline_ts) where timeline_ts is
    DTS if present else PTS. Offsets are absolute indices into buf.
    """
    if pes_off + 9 > limit:
        return None
    if buf[pes_off] != 0x00 or buf[pes_off + 1] != 0x00 or buf[pes_off + 2] != 0x01:
        return None
    stream_id = buf[pes_off + 3]
    if stream_id in _NO_PTS_DTS_STREAM_IDS:
        return None
    flags = buf[pes_off + 7]
    pts_dts_flags = (flags >> 6) & 0x03
    hdr_len = buf[pes_off + 8]
    data_start = pes_off + 9
    if data_start + hdr_len > limit:
        return None

    pts = dts = None
    pts_off = dts_off = None

    if pts_dts_flags == 0x02:
        if hdr_len < 5:
            return None
        pts_off = data_start
        pts = _read_pts(buf, pts_off)
    elif pts_dts_flags == 0x03:
        if hdr_len < 10:
            return None
        pts_off = data_start
        dts_off = data_start + 5
        pts = _read_pts(buf, pts_off)
        dts = _read_pts(buf, dts_off)
    else:
        return None

    timeline = dts if dts is not None else pts
    if timeline is None:
        return None
    return pts, dts, pts_off, dts_off, timeline


def fix_timestamps(data: bytes) -> bytes:
    """
    Remove large timestamp jumps from an MPEG-TS byte string.

    Walks 188-byte packets. At each PES start, reads DTS (or PTS if no DTS).
    Maintains one shared offset across PIDs. Per PID, typical is the median of
    the last few positive normal steps. A step on PID X is a jump only if
    step > typical[X] + 45000 or step < -45000 (with fallback before samples
    exist); then (unsigned_step - typical) is added to the shared offset.
    Only video (0xE0-0xEF) and audio (0xC0-0xDF) PES drive jump detection.
    Subtracts the offset from every PTS, DTS, and PCR base, modulo 2^33.
    Rewrites bytes in place; packet count is unchanged. PTS/DTS prefix
    nibbles are preserved.
    """
    if len(data) < TS_PACKET_SIZE:
        return data

    buf = bytearray(data)
    n = len(buf) - (len(buf) % TS_PACKET_SIZE)

    offset = 0
    # Per-PID recent positive normal steps; offset stays shared across PIDs.
    recent_steps: Dict[int, Deque[int]] = {}
    # Last *corrected* timeline timestamp per PID (avoids double-counting a
    # splice that appears on every PID once the shared offset is updated).
    prev_out: dict[int, int] = {}

    for base in range(0, n, TS_PACKET_SIZE):
        if buf[base] != 0x47:
            continue

        pid = ((buf[base + 1] & 0x1F) << 8) | buf[base + 2]
        pusi = (buf[base + 1] >> 6) & 0x01
        packet_end = base + TS_PACKET_SIZE

        # Update shared offset from PES timeline before rewriting PCR/PTS/DTS
        # so a jump packet applies the new offset to PCR and PES together.
        if pusi:
            payload = _payload_offset(buf, base)
            if payload is not None and payload < packet_end:
                parsed = _parse_pes_timestamps(buf, payload, packet_end)
                if parsed is not None:
                    pts, dts, pts_off, dts_off, timeline = parsed
                    corrected = (timeline - offset) % PTS_MOD
                    if _detects_jumps(buf[payload + 3]):
                        if pid in prev_out:
                            step = (corrected - prev_out[pid]) % PTS_MOD
                            step_signed = _signed_delta(prev_out[pid], corrected)
                            if _is_jump(step_signed, pid, recent_steps):
                                typ = _typical_for(pid, recent_steps)
                                offset = (offset + step - typ) % PTS_MOD
                                corrected = (timeline - offset) % PTS_MOD
                            elif step_signed > 0:
                                bucket = recent_steps.get(pid)
                                if bucket is None:
                                    bucket = deque(maxlen=_RECENT_STEPS)
                                    recent_steps[pid] = bucket
                                bucket.append(step_signed)
                        prev_out[pid] = corrected

                    if pts is not None and pts_off is not None:
                        pts_prefix = _pts_prefix(buf, pts_off)
                        _write_pts(
                            buf, pts_off, (pts - offset) % PTS_MOD, pts_prefix
                        )
                    if dts is not None and dts_off is not None:
                        dts_prefix = _pts_prefix(buf, dts_off)
                        _write_pts(
                            buf, dts_off, (dts - offset) % PTS_MOD, dts_prefix
                        )

        pcr_off = _pcr_offset(buf, base)
        if pcr_off is not None and pcr_off + 6 <= packet_end:
            pcr_base = _read_pcr_base(buf, pcr_off)
            _write_pcr_base(buf, pcr_off, (pcr_base - offset) % PTS_MOD)

    return bytes(buf)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Remove large PTS/DTS/PCR jumps from an MPEG-TS file."
    )
    parser.add_argument("input", help="Input MPEG-TS path")
    parser.add_argument("output", help="Output MPEG-TS path")
    args = parser.parse_args(argv)

    with open(args.input, "rb") as f:
        data = f.read()
    fixed = fix_timestamps(data)
    with open(args.output, "wb") as f:
        f.write(fixed)
    return 0


if __name__ == "__main__":
    sys.exit(main())
