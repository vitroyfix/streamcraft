#!/usr/bin/env python3
"""Unit tests for inspect/python/diag_pts.py and diag_out.py using synthetic bytes."""

from __future__ import annotations

import importlib.util
import io
import struct
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIAG_PTS_PATH = ROOT / "inspect" / "python" / "diag_pts.py"
DIAG_OUT_PATH = ROOT / "inspect" / "python" / "diag_out.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


diag_pts = _load(DIAG_PTS_PATH, "diag_pts")
diag_out = _load(DIAG_OUT_PATH, "diag_out")


def _encode_pts_dts_field(prefix_nibble: int, value: int) -> bytes:
    """Encode a 33-bit timestamp into the classic 5-byte PES PTS/DTS field."""
    v = value & ((1 << 33) - 1)
    b0 = (prefix_nibble << 4) | (((v >> 30) & 0x07) << 1) | 0x01
    b1 = (v >> 22) & 0xFF
    b2 = (((v >> 15) & 0x7F) << 1) | 0x01
    b3 = (v >> 7) & 0xFF
    b4 = ((v & 0x7F) << 1) | 0x01
    return bytes([b0, b1, b2, b3, b4])


def _build_pes(pts: int | None, dts: int | None, stream_id: int = 0xE0) -> bytes:
    body = bytearray()
    body += b"\x00\x00\x01"
    body.append(stream_id)
    # PES_packet_length placeholder filled later
    body += b"\x00\x00"
    body.append(0x80)  # marker bits
    if pts is not None and dts is not None:
        flags = 0xC0  # PTS + DTS
        ts = _encode_pts_dts_field(0x3, pts) + _encode_pts_dts_field(0x1, dts)
    elif pts is not None:
        flags = 0x80  # PTS only
        ts = _encode_pts_dts_field(0x2, pts)
    else:
        flags = 0x00
        ts = b""
    body.append(flags)
    body.append(len(ts))
    body += ts
    body += b"\x00" * 8  # dummy ES data
    pes_packet_length = len(body) - 6
    body[4:6] = struct.pack(">H", pes_packet_length)
    return bytes(body)


def _build_ts_packet(
    pid: int,
    *,
    payload: bytes = b"",
    pusi: bool = False,
    pcr_base: int | None = None,
    continuity: int = 0,
) -> bytes:
    """Build one 188-byte MPEG-TS packet."""
    packet = bytearray(188)
    packet[0] = 0x47
    packet[1] = ((0x40 if pusi else 0x00) | ((pid >> 8) & 0x1F))
    packet[2] = pid & 0xFF

    adapt = bytearray()
    if pcr_base is not None:
        # flags: PCR_flag
        adapt.append(0x10)
        b = pcr_base & ((1 << 33) - 1)
        adapt.append((b >> 25) & 0xFF)
        adapt.append((b >> 17) & 0xFF)
        adapt.append((b >> 9) & 0xFF)
        adapt.append((b >> 1) & 0xFF)
        # low bit of base + reserved(6)=0x3F? keep reserved 0b011111 + ext high bit 0
        adapt.append(((b & 0x01) << 7) | 0x7E)
        adapt.append(0x00)  # extension low 8 bits = 0

    has_adapt = len(adapt) > 0
    has_payload = len(payload) > 0
    if has_adapt and has_payload:
        afc = 0x03
    elif has_adapt:
        afc = 0x02
    else:
        afc = 0x01
    packet[3] = ((afc & 0x03) << 4) | (continuity & 0x0F)

    offset = 4
    if has_adapt:
        # adaptation_field_length includes flags+PCR (+ stuffing)
        stuffing_needed = 0
        available = 188 - 5 - len(adapt) - len(payload)
        if available < 0:
            raise ValueError("payload too large for TS packet")
        stuffing_needed = available if has_payload else max(0, 188 - 5 - len(adapt))
        adapt_field = bytes(adapt) + (b"\xff" * stuffing_needed)
        packet[4] = len(adapt_field)
        packet[5 : 5 + len(adapt_field)] = adapt_field
        offset = 5 + len(adapt_field)
    if has_payload:
        packet[offset : offset + len(payload)] = payload
    return bytes(packet)


def _box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + box_type + payload


def _build_minimal_mp4(
    timescale: int,
    stts_entries: list[tuple[int, int]],
    track_id: int = 1,
) -> bytes:
    """Build a tiny MP4 with moov/trak/.../stts (no media samples needed)."""
    # mdhd v0: version/flags + ctime + mtime + timescale + duration + lang + pre_defined
    mdhd_payload = (
        struct.pack(">I", 0)
        + struct.pack(">III", 0, 0, timescale)
        + struct.pack(">I", 0)
        + struct.pack(">HH", 0x55C4, 0)
    )
    mdhd = _box(b"mdhd", mdhd_payload)

    hdlr_payload = (
        struct.pack(">I", 0)
        + struct.pack(">I", 0)
        + b"vide"
        + struct.pack(">III", 0, 0, 0)
        + b"VideoHandler\x00"
    )
    hdlr = _box(b"hdlr", hdlr_payload)

    stts_payload = bytearray()
    stts_payload += struct.pack(">I", 0)  # version/flags
    stts_payload += struct.pack(">I", len(stts_entries))
    for count, delta in stts_entries:
        stts_payload += struct.pack(">II", count, delta)
    stts = _box(b"stts", bytes(stts_payload))

    stbl = _box(b"stbl", stts)
    minf = _box(b"minf", stbl)
    mdia = _box(b"mdia", mdhd + hdlr + minf)

    # tkhd v0
    tkhd_payload = bytearray()
    tkhd_payload += struct.pack(">I", 0x000003)  # version/flags track enabled/in movie
    tkhd_payload += struct.pack(">III", 0, 0, track_id)
    tkhd_payload += struct.pack(">I", 0)  # reserved
    tkhd_payload += struct.pack(">I", 0)  # duration
    tkhd_payload += struct.pack(">II", 0, 0)  # reserved
    tkhd_payload += struct.pack(">hh", 0, 0)  # layer, alternate
    tkhd_payload += struct.pack(">H", 0x0100)  # volume
    tkhd_payload += struct.pack(">H", 0)  # reserved
    tkhd_payload += struct.pack(">9I", *([0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000]))
    tkhd_payload += struct.pack(">II", 0, 0)  # width/height 16.16
    tkhd = _box(b"tkhd", bytes(tkhd_payload))

    trak = _box(b"trak", tkhd + mdia)
    moov = _box(b"moov", trak)
    ftyp = _box(b"ftyp", b"isom" + struct.pack(">I", 0x200) + b"isomiso2mp41")
    return ftyp + moov


class TestDiagPts(unittest.TestCase):
    def test_pts_dts_and_jump_detection(self):
        pid = 0x100
        # Regular 3000-tick steps (~33.3 ms), then a >45000 jump.
        timestamps = [90_000, 93_000, 96_000, 96_000 + 60_000]
        packets = bytearray()
        for i, pts in enumerate(timestamps):
            pes = _build_pes(pts=pts, dts=pts - 3000)
            packets += _build_ts_packet(pid, payload=pes, pusi=True, continuity=i)

        report = diag_pts.analyze_mpegts(bytes(packets))
        rows = report["pes"][str(pid)]
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["pts"], 90_000)
        self.assertEqual(rows[0]["dts"], 87_000)
        self.assertIsNone(rows[0]["step"])
        self.assertFalse(rows[0]["jump"])
        self.assertEqual(rows[1]["step"], 3000)
        self.assertFalse(rows[1]["jump"])
        self.assertEqual(rows[3]["step"], 60_000)
        self.assertTrue(rows[3]["jump"])
        self.assertGreaterEqual(report["jump_count"], 1)

    def test_pcr_steps(self):
        pid = 0x100
        bases = [1_000_000, 1_003_000, 1_003_000 + 90_000]
        packets = bytearray()
        for i, base in enumerate(bases):
            packets += _build_ts_packet(pid, pcr_base=base, continuity=i)
        report = diag_pts.analyze_mpegts(bytes(packets))
        rows = report["pcr"][str(pid)]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["pcr_base"], 1_000_000)
        self.assertEqual(rows[1]["step_base"], 3000)
        self.assertFalse(rows[1]["jump"])
        self.assertEqual(rows[2]["step_base"], 90_000)
        self.assertTrue(rows[2]["jump"])

    def test_cli_json(self):
        pid = 0x101
        pes = _build_pes(pts=1000, dts=None)
        data = _build_ts_packet(pid, payload=pes, pusi=True)
        path = Path("/tmp/streamstitch_diag_pts_unit.ts")
        path.write_bytes(data)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = diag_pts.main([str(path), "--json"])
        self.assertEqual(rc, 0)
        self.assertIn('"pts": 1000', buf.getvalue())


class TestDiagOut(unittest.TestCase):
    def test_stts_outliers(self):
        # Most frames 1000 ticks; one giant 5_760_000-tick frame (64 s at 90 kHz).
        mp4 = _build_minimal_mp4(
            timescale=90_000,
            stts_entries=[(3, 1000), (1, 5_760_000), (2, 1000)],
            track_id=1,
        )
        report = diag_out.analyze_mp4(mp4)
        self.assertEqual(len(report["tracks"]), 1)
        track = report["tracks"][0]
        self.assertEqual(track["timescale"], 90_000)
        self.assertEqual(track["sample_count"], 6)
        self.assertEqual(track["modal_duration"], 1000)
        self.assertEqual(track["outlier_count"], 1)
        durations = [f["duration"] for f in track["frames"]]
        self.assertEqual(durations, [1000, 1000, 1000, 5_760_000, 1000, 1000])
        self.assertTrue(track["frames"][3]["outlier"])
        self.assertAlmostEqual(track["frames"][3]["duration_sec"], 64.0)

    def test_cli_json(self):
        mp4 = _build_minimal_mp4(timescale=1000, stts_entries=[(2, 40)], track_id=7)
        path = Path("/tmp/streamstitch_diag_out_unit.mp4")
        path.write_bytes(mp4)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = diag_out.main([str(path), "--json"])
        self.assertEqual(rc, 0)
        self.assertIn('"track_id": 7', buf.getvalue())


if __name__ == "__main__":
    unittest.main()
