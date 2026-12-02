#!/usr/bin/env python3
"""Report per-PID PES PTS/DTS timelines and PCR values from an MPEG-TS file."""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterator

TS_PACKET_SIZE = 188
SYNC_BYTE = 0x47
PTS_CLOCK_HZ = 90_000
JUMP_THRESHOLD_TICKS = 45_000  # 0.5 s at 90 kHz
PTS_MOD = 1 << 33


@dataclass
class PesTimestamp:
    packet_index: int
    pid: int
    pts: int | None
    dts: int | None
    step: int | None
    jump: bool


@dataclass
class PcrSample:
    packet_index: int
    pid: int
    pcr_base: int
    pcr_ext: int
    pcr_27mhz: int
    step_base: int | None
    jump: bool


def _read_timestamp_33(data: bytes, offset: int) -> int:
    """Decode a 33-bit PTS/DTS value from the classic 5-byte PES encoding."""
    b0, b1, b2, b3, b4 = data[offset : offset + 5]
    return (
        ((b0 & 0x0E) << 29)
        | ((b1 & 0xFF) << 22)
        | ((b2 & 0xFE) << 14)
        | ((b3 & 0xFF) << 7)
        | ((b4 & 0xFE) >> 1)
    )


def _parse_pes_timestamps(payload: bytes) -> tuple[int | None, int | None]:
    """Return (pts, dts) from a PES packet payload that begins at a PES start."""
    if len(payload) < 9:
        return None, None
    if payload[0:3] != b"\x00\x00\x01":
        return None, None

    # Optional PES header starts at byte 6 when stream_id is not special.
    stream_id = payload[3]
    if stream_id in (0xBE, 0xBF, 0xF0, 0xF1, 0xF2, 0xF8, 0xFF):
        # padding / private / ECM / EMM / DSM-CC / etc. without PTS
        return None, None
    if len(payload) < 9:
        return None, None

    flags = payload[7]
    pts_dts_flags = (flags >> 6) & 0x03
    header_data_length = payload[8]
    ts_start = 9
    if ts_start + header_data_length > len(payload):
        return None, None

    pts: int | None = None
    dts: int | None = None
    if pts_dts_flags in (0x02, 0x03) and len(payload) >= ts_start + 5:
        pts = _read_timestamp_33(payload, ts_start)
        if pts_dts_flags == 0x03 and len(payload) >= ts_start + 10:
            dts = _read_timestamp_33(payload, ts_start + 5)
    return pts, dts


def _parse_pcr(adaptation: bytes) -> tuple[int, int, int] | None:
    """Return (pcr_base, pcr_ext, pcr_27mhz) if the adaptation field carries PCR."""
    if len(adaptation) < 1:
        return None
    # adaptation[0] is already consumed as length; remaining bytes follow.
    if len(adaptation) < 7:
        return None
    flags = adaptation[0]
    if (flags & 0x10) == 0:
        return None
    # PCR: 33-bit base, 6 reserved, 9-bit extension
    b = adaptation[1:7]
    pcr_base = (b[0] << 25) | (b[1] << 17) | (b[2] << 9) | (b[3] << 1) | (b[4] >> 7)
    pcr_ext = ((b[4] & 0x01) << 8) | b[5]
    return pcr_base, pcr_ext, pcr_base * 300 + pcr_ext


def _signed_step(prev: int, cur: int, modulus: int = PTS_MOD) -> int:
    """Smallest signed delta on a modular timeline."""
    raw = (cur - prev) % modulus
    if raw > modulus // 2:
        raw -= modulus
    return raw


def iter_ts_packets(data: bytes) -> Iterator[tuple[int, bytes]]:
    """Yield (packet_index, packet_bytes) for sync-aligned 188-byte packets."""
    # Find first sync byte on a plausible packet boundary.
    start = 0
    limit = len(data) - TS_PACKET_SIZE + 1
    while start <= limit:
        if data[start] == SYNC_BYTE:
            if start + TS_PACKET_SIZE <= len(data) and (
                start + TS_PACKET_SIZE >= len(data)
                or data[start + TS_PACKET_SIZE] == SYNC_BYTE
            ):
                break
        start += 1
    else:
        return

    index = 0
    offset = start
    while offset + TS_PACKET_SIZE <= len(data):
        packet = data[offset : offset + TS_PACKET_SIZE]
        if packet[0] != SYNC_BYTE:
            offset += 1
            continue
        yield index, packet
        index += 1
        offset += TS_PACKET_SIZE


def analyze_mpegts(data: bytes) -> dict[str, Any]:
    """Walk TS packets and collect PES timestamps and PCR samples per PID."""
    pes_by_pid: dict[int, list[PesTimestamp]] = defaultdict(list)
    pcr_by_pid: dict[int, list[PcrSample]] = defaultdict(list)
    last_timeline: dict[int, int] = {}
    last_pcr_base: dict[int, int] = {}

    for packet_index, packet in iter_ts_packets(data):
        pid = ((packet[1] & 0x1F) << 8) | packet[2]
        pusi = (packet[1] & 0x40) != 0
        adaptation_field_control = (packet[3] >> 4) & 0x03

        payload_start = 4
        if adaptation_field_control in (0x02, 0x03):
            adapt_len = packet[4]
            adapt_bytes = packet[5 : 5 + adapt_len]
            payload_start = 5 + adapt_len
            if adapt_len > 0:
                pcr = _parse_pcr(adapt_bytes)
                if pcr is not None:
                    pcr_base, pcr_ext, pcr_27 = pcr
                    prev = last_pcr_base.get(pid)
                    step = None if prev is None else _signed_step(prev, pcr_base)
                    jump = step is not None and abs(step) > JUMP_THRESHOLD_TICKS
                    pcr_by_pid[pid].append(
                        PcrSample(
                            packet_index=packet_index,
                            pid=pid,
                            pcr_base=pcr_base,
                            pcr_ext=pcr_ext,
                            pcr_27mhz=pcr_27,
                            step_base=step,
                            jump=jump,
                        )
                    )
                    last_pcr_base[pid] = pcr_base

        if adaptation_field_control in (0x01, 0x03) and pusi and payload_start < TS_PACKET_SIZE:
            payload = packet[payload_start:]
            pts, dts = _parse_pes_timestamps(payload)
            if pts is None and dts is None:
                continue
            timeline = dts if dts is not None else pts
            assert timeline is not None
            prev = last_timeline.get(pid)
            step = None if prev is None else _signed_step(prev, timeline)
            jump = step is not None and abs(step) > JUMP_THRESHOLD_TICKS
            pes_by_pid[pid].append(
                PesTimestamp(
                    packet_index=packet_index,
                    pid=pid,
                    pts=pts,
                    dts=dts,
                    step=step,
                    jump=jump,
                )
            )
            last_timeline[pid] = timeline

    return {
        "jump_threshold_ticks": JUMP_THRESHOLD_TICKS,
        "clock_hz": PTS_CLOCK_HZ,
        "pes": {str(pid): [asdict(x) for x in rows] for pid, rows in sorted(pes_by_pid.items())},
        "pcr": {str(pid): [asdict(x) for x in rows] for pid, rows in sorted(pcr_by_pid.items())},
        "jump_count": sum(1 for rows in pes_by_pid.values() for x in rows if x.jump)
        + sum(1 for rows in pcr_by_pid.values() for x in rows if x.jump),
    }


def format_human_report(report: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(
        f"MPEG-TS timeline (clock={report['clock_hz']} Hz, "
        f"jump > {report['jump_threshold_ticks']} ticks)"
    )
    lines.append("")

    pes: dict[str, list[dict[str, Any]]] = report["pes"]
    if not pes:
        lines.append("PES: (none)")
    else:
        for pid, rows in pes.items():
            lines.append(f"PES PID {pid} ({len(rows)} samples)")
            lines.append(
                f"{'idx':>8} {'PTS':>12} {'DTS':>12} {'step':>12} {'jump':>6}"
            )
            for row in rows:
                pts = "-" if row["pts"] is None else str(row["pts"])
                dts = "-" if row["dts"] is None else str(row["dts"])
                step = "-" if row["step"] is None else str(row["step"])
                jump = "YES" if row["jump"] else ""
                lines.append(
                    f"{row['packet_index']:8d} {pts:>12} {dts:>12} {step:>12} {jump:>6}"
                )
            lines.append("")

    pcr: dict[str, list[dict[str, Any]]] = report["pcr"]
    if not pcr:
        lines.append("PCR: (none)")
    else:
        for pid, rows in pcr.items():
            lines.append(f"PCR PID {pid} ({len(rows)} samples)")
            lines.append(
                f"{'idx':>8} {'pcr_base':>12} {'ext':>6} {'step_base':>12} {'jump':>6}"
            )
            for row in rows:
                step = "-" if row["step_base"] is None else str(row["step_base"])
                jump = "YES" if row["jump"] else ""
                lines.append(
                    f"{row['packet_index']:8d} {row['pcr_base']:12d} "
                    f"{row['pcr_ext']:6d} {step:>12} {jump:>6}"
                )
            lines.append("")

    lines.append(f"Total jumps flagged: {report['jump_count']}")
    return "\n".join(lines).rstrip() + "\n"


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Report PES PTS/DTS and PCR timelines from an MPEG-TS file."
    )
    parser.add_argument("input", type=Path, help="Path to an MPEG-TS file")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of a human table",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    data = args.input.read_bytes()
    report = analyze_mpegts(data)
    if args.json:
        json.dump(report, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(format_human_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
