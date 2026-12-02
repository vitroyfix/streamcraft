#!/usr/bin/env python3
"""Unit tests for repair/python/tsfix.py using synthetic TS packets."""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

TS_PACKET_SIZE = 188
PTS_MOD = 1 << 33
JUMP_TICKS = 64 * 90000  # 64 seconds at 90 kHz


def _load_tsfix():
    path = Path(__file__).resolve().parents[1] / "repair" / "python" / "tsfix.py"
    spec = importlib.util.spec_from_file_location("tsfix", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tsfix = _load_tsfix()


def _write_pts_bytes(ts: int, prefix: int) -> bytes:
    ts &= PTS_MOD - 1
    return bytes(
        [
            ((prefix & 0xF) << 4) | (((ts >> 30) & 0x7) << 1) | 0x01,
            (ts >> 22) & 0xFF,
            (((ts >> 15) & 0x7F) << 1) | 0x01,
            (ts >> 7) & 0xFF,
            ((ts & 0x7F) << 1) | 0x01,
        ]
    )


def _write_pcr_bytes(pcr_base: int, pcr_ext: int = 0) -> bytes:
    pcr_base &= PTS_MOD - 1
    pcr_ext &= 0x1FF
    return bytes(
        [
            (pcr_base >> 25) & 0xFF,
            (pcr_base >> 17) & 0xFF,
            (pcr_base >> 9) & 0xFF,
            (pcr_base >> 1) & 0xFF,
            ((pcr_base & 0x01) << 7) | 0x7E | ((pcr_ext >> 8) & 0x01),
            pcr_ext & 0xFF,
        ]
    )


def make_pes_packet(
    pid: int,
    continuity: int,
    pts: int | None = None,
    dts: int | None = None,
    pcr_base: int | None = None,
    stream_id: int = 0xE0,
) -> bytes:
    """Build one 188-byte TS packet with optional PCR and PES PTS/DTS."""
    packet = bytearray(TS_PACKET_SIZE)
    packet[0] = 0x47
    pusi = 1
    packet[1] = (pusi << 6) | ((pid >> 8) & 0x1F)
    packet[2] = pid & 0xFF

    pes = bytearray()
    pes += b"\x00\x00\x01"
    pes.append(stream_id)
    # length filled later
    pes += b"\x00\x00"
    pes.append(0x80)  # '10' + no scramble / priority flags
    if pts is not None and dts is not None:
        pes.append(0xC0)  # PTS+DTS
        pes.append(10)
        pes += _write_pts_bytes(pts, 0x3)
        pes += _write_pts_bytes(dts, 0x1)
    elif pts is not None:
        pes.append(0x80)  # PTS only
        pes.append(5)
        pes += _write_pts_bytes(pts, 0x2)
    else:
        pes.append(0x00)
        pes.append(0)
    pes_len = len(pes) - 6
    pes[4] = (pes_len >> 8) & 0xFF
    pes[5] = pes_len & 0xFF
    # pad PES payload a little
    pes += b"\x00" * 8

    if pcr_base is not None:
        adapt_flags = 0x10  # PCR_flag
        adapt_body = bytes([adapt_flags]) + _write_pcr_bytes(pcr_base)
        adapt_len = len(adapt_body)
        # stuff adaptation so header + adapt + pes == 188
        header = 4
        room = TS_PACKET_SIZE - header - 1 - adapt_len - len(pes)
        if room < 0:
            raise ValueError("PES too large for packet")
        stuffing = b"\xff" * room
        adapt_field = bytes([adapt_len + room]) + adapt_body + stuffing
        packet[3] = 0x30 | (continuity & 0x0F)  # adapt + payload
        packet[4:4 + len(adapt_field)] = adapt_field
        payload_at = 4 + len(adapt_field)
        packet[payload_at : payload_at + len(pes)] = pes
    else:
        packet[3] = 0x10 | (continuity & 0x0F)  # payload only
        # optional padding via adaptation would be needed if pes short —
        # fill remainder with pes then zeros already present
        if 4 + len(pes) > TS_PACKET_SIZE:
            raise ValueError("PES too large for packet")
        # Use adaptation stuffing when payload does not fill the packet.
        leftover = TS_PACKET_SIZE - 4 - len(pes)
        if leftover == 0:
            packet[4 : 4 + len(pes)] = pes
        else:
            # adaptation_field_length + flags + stuffing
            if leftover == 1:
                packet[3] = 0x30 | (continuity & 0x0F)
                packet[4] = 0  # length 0 means single stuffing byte consumed
                packet[5 : 5 + len(pes)] = pes
            else:
                packet[3] = 0x30 | (continuity & 0x0F)
                stuff = leftover - 1
                packet[4] = stuff
                if stuff > 0:
                    packet[5] = 0x00  # no PCR
                    for j in range(6, 5 + stuff):
                        packet[j] = 0xFF
                packet[5 + stuff : 5 + stuff + len(pes)] = pes
    return bytes(packet)


def read_timeline(data: bytes) -> list[tuple[int, int]]:
    """Return (pid, dts_or_pts) for each PES start after fix helpers."""
    out = []
    n = len(data) - (len(data) % TS_PACKET_SIZE)
    for base in range(0, n, TS_PACKET_SIZE):
        if data[base] != 0x47:
            continue
        pid = ((data[base + 1] & 0x1F) << 8) | data[base + 2]
        pusi = (data[base + 1] >> 6) & 0x01
        if not pusi:
            continue
        afc = (data[base + 3] >> 4) & 0x03
        if afc & 1 == 0:
            continue
        if afc == 1:
            payload = base + 4
        else:
            payload = base + 5 + data[base + 4]
        parsed = tsfix._parse_pes_timestamps(bytearray(data), payload, base + TS_PACKET_SIZE)
        if parsed is None:
            continue
        _pts, _dts, _po, _do, timeline = parsed
        out.append((pid, timeline))
    return out


class TestTsfix(unittest.TestCase):
    def test_removes_single_jump_pts_only(self):
        pid = 0x100
        step = 3600
        stamps = [10_000 + i * step for i in range(5)]
        # Inject 64 s jump before index 3
        stamps = [s if i < 3 else s + JUMP_TICKS for i, s in enumerate(stamps)]
        packets = [
            make_pes_packet(pid, i, pts=stamps[i], pcr_base=stamps[i])
            for i in range(5)
        ]
        raw = b"".join(packets)
        self.assertEqual(len(raw), 5 * TS_PACKET_SIZE)

        fixed = tsfix.fix_timestamps(raw)
        self.assertEqual(len(fixed), len(raw))

        timelines = read_timeline(fixed)
        self.assertEqual(len(timelines), 5)
        for i in range(1, 5):
            delta = (timelines[i][1] - timelines[i - 1][1]) % PTS_MOD
            self.assertLessEqual(delta, 45000, f"step[{i}]={delta}")
            self.assertAlmostEqual(delta, step, delta=1)

    def test_removes_jump_with_dts(self):
        pid = 0x101
        step = 3000
        base_ts = 50_000
        packets = []
        for i in range(6):
            dts = base_ts + i * step
            if i >= 3:
                dts += JUMP_TICKS
            pts = dts + 6000
            packets.append(make_pes_packet(pid, i, pts=pts, dts=dts, pcr_base=dts))
        fixed = tsfix.fix_timestamps(b"".join(packets))
        timelines = read_timeline(fixed)
        for i in range(1, len(timelines)):
            delta = (timelines[i][1] - timelines[i - 1][1]) % PTS_MOD
            self.assertLessEqual(delta, 45000)
            self.assertEqual(delta, step)

    def test_shared_offset_across_pids(self):
        """Video jump updates shared offset; audio after splice stays continuous."""
        vpid, apid = 0x100, 0x101
        vstep, astep = 3600, 1920
        packets = []
        cc = {vpid: 0, apid: 0}

        def add(pid, pts, step_hint):
            packets.append(
                make_pes_packet(
                    pid,
                    cc[pid],
                    pts=pts,
                    pcr_base=pts if pid == vpid else None,
                    stream_id=0xE0 if pid == vpid else 0xC0,
                )
            )
            cc[pid] = (cc[pid] + 1) & 0x0F

        # Pre-jump
        add(vpid, 10000, vstep)
        add(apid, 10000, astep)
        add(vpid, 10000 + vstep, vstep)
        add(apid, 10000 + astep, astep)
        # Jump on both PIDs by 64 s
        add(vpid, 10000 + 2 * vstep + JUMP_TICKS, vstep)
        add(apid, 10000 + 2 * astep + JUMP_TICKS, astep)
        add(vpid, 10000 + 3 * vstep + JUMP_TICKS, vstep)
        add(apid, 10000 + 3 * astep + JUMP_TICKS, astep)

        fixed = tsfix.fix_timestamps(b"".join(packets))
        timelines = read_timeline(fixed)
        by_pid: dict[int, list[int]] = {}
        for pid, ts in timelines:
            by_pid.setdefault(pid, []).append(ts)
        for pid, step in ((vpid, vstep), (apid, astep)):
            series = by_pid[pid]
            for i in range(1, len(series)):
                delta = (series[i] - series[i - 1]) % PTS_MOD
                self.assertLessEqual(delta, 45000, f"pid={pid:#x} i={i} delta={delta}")
                self.assertEqual(delta, step)

    def test_video_jump_right_after_audio_uses_video_typical(self):
        """Interleaved A/V: jump on video immediately after an audio packet.

        A global last-step would pick audio's 1920 and leave a 1680-tick gap;
        per-PID typical_step must restore video's exact 3600-tick cadence.
        """
        vpid, apid = 0x100, 0x101
        vstep, astep = 3600, 1920
        v0 = 90_000
        a0 = 90_000
        packets = [
            make_pes_packet(vpid, 0, pts=v0, stream_id=0xE0),
            make_pes_packet(apid, 0, pts=a0, stream_id=0xC0),
            make_pes_packet(vpid, 1, pts=v0 + vstep, stream_id=0xE0),
            # Audio immediately before the video jump (sets last global step
            # to 1920 if someone mistakenly tracked a single typical).
            make_pes_packet(apid, 1, pts=a0 + astep, stream_id=0xC0),
            make_pes_packet(
                vpid, 2, pts=v0 + 2 * vstep + JUMP_TICKS, stream_id=0xE0
            ),
            make_pes_packet(
                vpid, 3, pts=v0 + 3 * vstep + JUMP_TICKS, stream_id=0xE0
            ),
        ]
        fixed = tsfix.fix_timestamps(b"".join(packets))
        video_ts = [ts for pid, ts in read_timeline(fixed) if pid == vpid]
        self.assertEqual(len(video_ts), 4)
        for i in range(1, len(video_ts)):
            delta = (video_ts[i] - video_ts[i - 1]) % PTS_MOD
            self.assertEqual(
                delta,
                vstep,
                f"video step[{i}]={delta} (would be {astep} with global typical)",
            )

    def test_preserves_pts_dts_prefix_nibbles(self):
        pid = 0x100
        dts0, dts1 = 50_000, 50_000 + 3000 + JUMP_TICKS
        packets = [
            make_pes_packet(pid, 0, pts=dts0 + 6000, dts=dts0),
            make_pes_packet(pid, 1, pts=dts1 + 6000, dts=dts1),
        ]
        raw = b"".join(packets)
        # Capture original prefixes from the first packet's PES header.
        raw_ba = bytearray(raw)
        payload0 = tsfix._payload_offset(raw_ba, 0)
        parsed0 = tsfix._parse_pes_timestamps(raw_ba, payload0, TS_PACKET_SIZE)
        assert parsed0 is not None
        _pts, _dts, pts_off, dts_off, _tl = parsed0
        orig_pts_prefix = tsfix._pts_prefix(raw_ba, pts_off)
        orig_dts_prefix = tsfix._pts_prefix(raw_ba, dts_off)

        fixed = bytearray(tsfix.fix_timestamps(raw))
        payload0 = tsfix._payload_offset(fixed, 0)
        parsed0 = tsfix._parse_pes_timestamps(fixed, payload0, TS_PACKET_SIZE)
        assert parsed0 is not None
        _pts, _dts, pts_off, dts_off, _tl = parsed0
        self.assertEqual(tsfix._pts_prefix(fixed, pts_off), orig_pts_prefix)
        self.assertEqual(tsfix._pts_prefix(fixed, dts_off), orig_dts_prefix)

    def test_half_second_audio_pes_not_treated_as_jumps(self):
        """AAC-like ~0.5 s PES cadence (45k–67k ticks) must not shift audio."""
        apid, vpid = 0x102, 0x101
        # Varying half-second-ish audio steps, all within typical+45000.
        audio_steps = [16_718, 50_155, 54_335, 66_874, 45_975, 50_155, 37_617]
        vstep = 3000
        packets = []
        v_ts = 900_000
        a_ts = 891_380
        packets.append(make_pes_packet(vpid, 0, pts=v_ts, stream_id=0xE0))
        packets.append(make_pes_packet(apid, 0, pts=a_ts, stream_id=0xC0))
        cc_v, cc_a = 1, 1
        for i, a_step in enumerate(audio_steps):
            v_ts += vstep
            a_ts += a_step
            packets.append(make_pes_packet(vpid, cc_v, pts=v_ts, stream_id=0xE0))
            packets.append(make_pes_packet(apid, cc_a, pts=a_ts, stream_id=0xC0))
            cc_v = (cc_v + 1) & 0x0F
            cc_a = (cc_a + 1) & 0x0F
        raw = b"".join(packets)
        fixed = tsfix.fix_timestamps(raw)
        self.assertEqual(fixed, raw)
        audio = [ts for pid, ts in read_timeline(fixed) if pid == apid]
        for i in range(1, len(audio)):
            delta = (audio[i] - audio[i - 1]) % PTS_MOD
            self.assertEqual(delta, audio_steps[i - 1])

    def test_jump_relative_to_typical_still_removed(self):
        """A splice ~typical+45000+ must still update the shared offset."""
        pid = 0x100
        step = 3600
        # 0.6 s excess over typical → above typical+45000
        jump = step + tsfix.JUMP_THRESHOLD + 9_000
        stamps = [10_000 + i * step for i in range(4)]
        stamps[3] = stamps[2] + jump
        packets = [make_pes_packet(pid, i, pts=stamps[i]) for i in range(4)]
        fixed = tsfix.fix_timestamps(b"".join(packets))
        timelines = [ts for _pid, ts in read_timeline(fixed)]
        for i in range(1, len(timelines)):
            delta = (timelines[i] - timelines[i - 1]) % PTS_MOD
            self.assertEqual(delta, step)

    def test_short_adaptation_with_pcr_flag_unchanged(self):
        """PCR flag set but adapt_len < 7 must not be treated as PCR."""
        pid = 0x100
        packet = bytearray(TS_PACKET_SIZE)
        packet[0] = 0x47
        packet[1] = (0 << 6) | ((pid >> 8) & 0x1F)  # no PUSI
        packet[2] = pid & 0xFF
        packet[3] = 0x20  # adaptation only
        packet[4] = 3  # too short for flags+PCR
        packet[5] = 0x10  # PCR_flag set spuriously
        packet[6:9] = b"\xaa\xbb\xcc"
        for i in range(9, TS_PACKET_SIZE):
            packet[i] = 0xFF
        raw = bytes(packet)
        self.assertIsNone(tsfix._pcr_offset(bytearray(raw), 0))
        fixed = tsfix.fix_timestamps(raw)
        self.assertEqual(fixed, raw)

    def test_packet_count_unchanged(self):
        packets = [
            make_pes_packet(0x100, i, pts=1000 + i * 3600 + (JUMP_TICKS if i >= 2 else 0))
            for i in range(4)
        ]
        raw = b"".join(packets)
        fixed = tsfix.fix_timestamps(raw)
        self.assertEqual(len(fixed) // TS_PACKET_SIZE, len(raw) // TS_PACKET_SIZE)


if __name__ == "__main__":
    unittest.main()
