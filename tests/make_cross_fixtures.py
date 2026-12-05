#!/usr/bin/env python3
"""Write deterministic synthetic cross-language fixtures (TS + PNG + Python refs)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
TS_PACKET_SIZE = 188
PTS_MOD = 1 << 33
JUMP_64S = 64 * 90000
JUMP_0P6S = 54_000  # 0.6 s at 90 kHz — just above the 45000-tick threshold


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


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
    packet[1] = (1 << 6) | ((pid >> 8) & 0x1F)
    packet[2] = pid & 0xFF

    pes = bytearray()
    pes += b"\x00\x00\x01"
    pes.append(stream_id)
    pes += b"\x00\x00"
    pes.append(0x80)
    if pts is not None and dts is not None:
        pes.append(0xC0)
        pes.append(10)
        pes += _write_pts_bytes(pts, 0x3)
        pes += _write_pts_bytes(dts, 0x1)
    elif pts is not None:
        pes.append(0x80)
        pes.append(5)
        pes += _write_pts_bytes(pts, 0x2)
    else:
        pes.append(0x00)
        pes.append(0)
    pes_len = len(pes) - 6
    pes[4] = (pes_len >> 8) & 0xFF
    pes[5] = pes_len & 0xFF
    pes += b"\x00" * 8

    if pcr_base is not None:
        adapt_body = bytes([0x10]) + _write_pcr_bytes(pcr_base)
        room = TS_PACKET_SIZE - 4 - 1 - len(adapt_body) - len(pes)
        if room < 0:
            raise ValueError("PES too large for packet")
        adapt_field = bytes([len(adapt_body) + room]) + adapt_body + (b"\xff" * room)
        packet[3] = 0x30 | (continuity & 0x0F)
        packet[4 : 4 + len(adapt_field)] = adapt_field
        payload_at = 4 + len(adapt_field)
        packet[payload_at : payload_at + len(pes)] = pes
    else:
        leftover = TS_PACKET_SIZE - 4 - len(pes)
        if leftover < 0:
            raise ValueError("PES too large for packet")
        if leftover == 0:
            packet[3] = 0x10 | (continuity & 0x0F)
            packet[4 : 4 + len(pes)] = pes
        elif leftover == 1:
            packet[3] = 0x30 | (continuity & 0x0F)
            packet[4] = 0
            packet[5 : 5 + len(pes)] = pes
        else:
            packet[3] = 0x30 | (continuity & 0x0F)
            stuff = leftover - 1
            packet[4] = stuff
            if stuff > 0:
                packet[5] = 0x00
                for j in range(6, 5 + stuff):
                    packet[j] = 0xFF
            packet[5 + stuff : 5 + stuff + len(pes)] = pes
    return bytes(packet)


def build_jump_stream(
    jump_ticks: int,
    *,
    pid: int = 0x100,
    step: int = 3600,
    n_before: int = 3,
    n_after: int = 2,
    base_ts: int = 10_000,
) -> bytes:
    """Synthetic MPEG-TS with a single forward DTS/PTS jump of ``jump_ticks``."""
    packets: list[bytes] = []
    for i in range(n_before + n_after):
        ts = base_ts + i * step
        if i >= n_before:
            ts += jump_ticks
        packets.append(
            make_pes_packet(pid, i, pts=ts, dts=ts - 3000, pcr_base=ts)
        )
    return b"".join(packets)


CLOCK_HZ = 90_000
SPARSE_FPS = 25
SPARSE_VIDEO_PID = 0x100
SPARSE_SUB_PID = 0x200
SPARSE_VIDEO_STREAM_ID = 0xE0
SPARSE_SUB_STREAM_ID = 0xBD  # private_stream_1 (subtitles / metadata)
SPARSE_CUE_SECONDS = (0, 2, 4, 6, 8, 10, 12, 14, 16, 26)
SPARSE_DURATION_S = 27
SPARSE_SPLICE_S = 1.5
SPARSE_BASE_TS = 90_000
SPARSE_DTS_LEAD = 3000  # DTS (and PCR) run this far ahead of PTS


def build_sparse_track_stream(jump_ticks: int = 0) -> bytes:
    """Healthy 25 fps video (0xE0) plus a sparse subtitle PID (0xBD).

    Subtitle cues sit at SPARSE_CUE_SECONDS. Every video packet carries a PCR.
    With ``jump_ticks`` > 0, every timestamp at or after SPARSE_SPLICE_S on
    every PID is pushed forward by ``jump_ticks`` (one real splice).
    """
    step = CLOCK_HZ // SPARSE_FPS
    cue_frames = {sec * SPARSE_FPS for sec in SPARSE_CUE_SECONDS}
    splice_frame = round(SPARSE_SPLICE_S * SPARSE_FPS)
    packets: list[bytes] = []
    sub_cc = 0
    for frame in range(SPARSE_DURATION_S * SPARSE_FPS):
        ts = SPARSE_BASE_TS + frame * step
        if frame >= splice_frame:
            ts += jump_ticks
        packets.append(
            make_pes_packet(
                SPARSE_VIDEO_PID,
                frame,
                pts=ts,
                dts=ts - SPARSE_DTS_LEAD,
                pcr_base=ts - SPARSE_DTS_LEAD,
                stream_id=SPARSE_VIDEO_STREAM_ID,
            )
        )
        if frame in cue_frames:
            packets.append(
                make_pes_packet(
                    SPARSE_SUB_PID, sub_cc, pts=ts, stream_id=SPARSE_SUB_STREAM_ID
                )
            )
            sub_cc += 1
    return b"".join(packets)


def build_carrier_segment(n_packets: int = 8, seed: int = 42) -> bytes:
    """Deterministic fake TS payload (sync + patterned body) for PNG packing."""
    out = bytearray()
    for i in range(n_packets):
        pkt = bytearray(TS_PACKET_SIZE)
        pkt[0] = 0x47
        pkt[1] = 0x00
        pkt[2] = (0x100 + i) & 0xFF
        pkt[3] = 0x10 | (i & 0x0F)
        for j in range(4, TS_PACKET_SIZE):
            pkt[j] = (seed + i * 17 + j * 3) & 0xFF
        out.extend(pkt)
    return bytes(out)


def write_cross_fixtures(out_dir: Path) -> dict:
    """Generate inputs and Python reference outputs under ``out_dir``.

    Returns a small manifest describing each artifact.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    tsfix = _load_module(ROOT / "repair" / "python" / "tsfix.py", "tsfix")
    pack = _load_module(ROOT / "encode" / "python" / "pack_png_ts.py", "pack_png_ts")

    jump_64 = build_jump_stream(JUMP_64S)
    jump_0p6 = build_jump_stream(JUMP_0P6S)
    fixed_64 = tsfix.fix_timestamps(jump_64)
    fixed_0p6 = tsfix.fix_timestamps(jump_0p6)
    sparse_healthy = build_sparse_track_stream()
    sparse_jump = build_sparse_track_stream(JUMP_0P6S)

    segment = build_carrier_segment()
    png0 = pack.segment_to_png(segment, filter_type=0)
    png4 = pack.segment_to_png(segment, filter_type=4)

    files = {
        "ts_jump_64s.in.ts": jump_64,
        "ts_jump_64s.python.ts": fixed_64,
        "ts_jump_0p6s.in.ts": jump_0p6,
        "ts_jump_0p6s.python.ts": fixed_0p6,
        "ts_sparse_healthy.in.ts": sparse_healthy,
        "ts_sparse_healthy.python.ts": tsfix.fix_timestamps(sparse_healthy),
        "ts_sparse_jump.in.ts": sparse_jump,
        "ts_sparse_jump.python.ts": tsfix.fix_timestamps(sparse_jump),
        "carrier_segment.ts": segment,
        "carrier_filter0.png": png0,
        "carrier_filter4.png": png4,
    }
    for name, data in files.items():
        (out_dir / name).write_bytes(data)

    manifest = {
        "damage": {
            "ts_jump_64s.in.ts": f"one forward DTS/PTS jump of {JUMP_64S} ticks (~64 s)",
            "ts_jump_0p6s.in.ts": f"one forward DTS/PTS jump of {JUMP_0P6S} ticks (0.6 s)",
            "ts_sparse_healthy.in.ts": "none: 25 fps video (0xE0) + sparse subtitle cues (0xBD)",
            "ts_sparse_jump.in.ts": (
                f"one forward jump of {JUMP_0P6S} ticks at {SPARSE_SPLICE_S} s on all PIDs"
            ),
            "carrier_*.png": "PNG carrier frames embedding carrier_segment.ts",
        },
        "python_reference": {
            "ts_jump_64s.python.ts": "fix_timestamps(ts_jump_64s.in.ts)",
            "ts_jump_0p6s.python.ts": "fix_timestamps(ts_jump_0p6s.in.ts)",
            "ts_sparse_healthy.python.ts": "fix_timestamps(ts_sparse_healthy.in.ts)",
            "ts_sparse_jump.python.ts": "fix_timestamps(ts_sparse_jump.in.ts)",
            "carrier_filter0.png": "segment_to_png(carrier_segment.ts, filter_type=0)",
            "carrier_filter4.png": "segment_to_png(carrier_segment.ts, filter_type=4)",
        },
        "sizes": {name: len(data) for name, data in files.items()},
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return manifest


def build_parser() -> argparse.ArgumentParser:
    default_out = ROOT / "fixtures" / "out" / "cross"
    parser = argparse.ArgumentParser(
        description=(
            "Write small deterministic synthetic MPEG-TS / PNG carrier fixtures "
            "and Python reference outputs for cross-language checks."
        )
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        default=default_out,
        help=f"output directory (default: {default_out})",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    manifest = write_cross_fixtures(args.output_dir)
    print(f"wrote {len(manifest['sizes'])} fixtures to {args.output_dir}")
    for name, size in sorted(manifest["sizes"].items()):
        print(f"  {name}: {size} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
