#!/usr/bin/env python3
"""Repair MPEG-TS timestamp jumps in place (188-byte packets, shared offset)."""

from __future__ import annotations

import argparse
import sys
from typing import Optional

TS_PACKET_SIZE = 188
PTS_MOD = 1 << 33
JUMP_THRESHOLD = 45000  # 0.5 s at 90 kHz

# Stream IDs whose PES header has no PTS/DTS fields (ISO 13818-1).
_NO_PTS_DTS_STREAM_IDS = frozenset(
    {0xBC, 0xBE, 0xBF, 0xF0, 0xF1, 0xF2, 0xF8, 0xFF}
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


def _typical_for(pid: int, typical_step: dict[int, int]) -> int:
    """Last normal step for pid; fall back to another PID's step or 0."""
    if pid in typical_step:
        return typical_step[pid]
    if not typical_step:
        return 0
    # No rate ratio is known yet, so borrow another PID's typical unchanged
    # (median if several). Prefer establishing a real per-PID sample first.
    others = sorted(typical_step.values())
    return others[len(others) // 2]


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
    Maintains one shared offset across PIDs. typical_step is tracked per PID
    (last normal step). When the step on PID X exceeds 45000 ticks, adds
    (step - typical_step[X]) to the shared offset (falling back to another
    PID's typical or 0 if X has none yet). Subtracts the offset from every
    PTS, DTS, and PCR base, modulo 2^33. Rewrites bytes in place; packet
    count is unchanged. PTS/DTS prefix nibbles are preserved.
    """
    if len(data) < TS_PACKET_SIZE:
        return data

    buf = bytearray(data)
    n = len(buf) - (len(buf) % TS_PACKET_SIZE)

    offset = 0
    # Per-PID last normal step; offset itself stays shared across PIDs.
    typical_step: dict[int, int] = {}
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
                    if pid in prev_out:
                        step = (corrected - prev_out[pid]) % PTS_MOD
                        if step > JUMP_THRESHOLD:
                            typ = _typical_for(pid, typical_step)
                            offset = (offset + step - typ) % PTS_MOD
                            corrected = (timeline - offset) % PTS_MOD
                        else:
                            typical_step[pid] = step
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
