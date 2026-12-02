#!/usr/bin/env python3
"""Report per-frame sample durations from an MP4 by parsing moov/stts boxes."""

from __future__ import annotations

import argparse
import json
import shutil
import struct
import subprocess
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass
class FrameDuration:
    track_id: int
    sample_index: int
    duration: int
    duration_sec: float
    outlier: bool


@dataclass
class TrackReport:
    track_id: int
    timescale: int
    sample_count: int
    modal_duration: int | None
    frames: list[FrameDuration]
    outlier_count: int


def _iter_boxes(data: bytes, start: int = 0, end: int | None = None):
    """Yield (type: bytes, header_size, payload_start, payload_end) for ISO BMFF boxes."""
    if end is None:
        end = len(data)
    offset = start
    while offset + 8 <= end:
        size = struct.unpack(">I", data[offset : offset + 4])[0]
        box_type = data[offset + 4 : offset + 8]
        header_size = 8
        if size == 1:
            if offset + 16 > end:
                break
            size = struct.unpack(">Q", data[offset + 8 : offset + 16])[0]
            header_size = 16
        elif size == 0:
            size = end - offset
        if size < header_size or offset + size > end:
            break
        payload_start = offset + header_size
        payload_end = offset + size
        yield box_type, header_size, payload_start, payload_end
        offset = payload_end


def _find_boxes(data: bytes, path: list[bytes], start: int = 0, end: int | None = None):
    """Recursively find boxes matching a type path like [b'moov', b'trak']."""
    if not path:
        return
    target = path[0]
    for box_type, _hs, ps, pe in _iter_boxes(data, start, end):
        if box_type != target:
            continue
        if len(path) == 1:
            yield ps, pe
        else:
            yield from _find_boxes(data, path[1:], ps, pe)


def _parse_mdhd(payload: bytes) -> int:
    """Return the media timescale from an mdhd box payload."""
    if len(payload) < 8:
        raise ValueError("mdhd too short")
    version = payload[0]
    if version == 1:
        if len(payload) < 32:
            raise ValueError("mdhd v1 too short")
        return struct.unpack(">I", payload[20:24])[0]
    if len(payload) < 20:
        raise ValueError("mdhd v0 too short")
    return struct.unpack(">I", payload[12:16])[0]


def _parse_tkhd_track_id(payload: bytes) -> int:
    if len(payload) < 16:
        raise ValueError("tkhd too short")
    version = payload[0]
    if version == 1:
        return struct.unpack(">I", payload[20:24])[0]
    return struct.unpack(">I", payload[12:16])[0]


def _parse_stts(payload: bytes) -> list[tuple[int, int]]:
    """Return list of (sample_count, sample_delta) from stts payload."""
    if len(payload) < 8:
        raise ValueError("stts too short")
    entry_count = struct.unpack(">I", payload[4:8])[0]
    entries: list[tuple[int, int]] = []
    offset = 8
    for _ in range(entry_count):
        if offset + 8 > len(payload):
            raise ValueError("stts truncated")
        sample_count, sample_delta = struct.unpack(">II", payload[offset : offset + 8])
        entries.append((sample_count, sample_delta))
        offset += 8
    return entries


def expand_stts(entries: list[tuple[int, int]]) -> list[int]:
    durations: list[int] = []
    for count, delta in entries:
        durations.extend([delta] * count)
    return durations


def flag_outliers(durations: list[int]) -> list[bool]:
    """Flag samples whose duration differs from the modal (most common) duration."""
    if not durations:
        return []
    modal = Counter(durations).most_common(1)[0][0]
    return [d != modal for d in durations]


def analyze_mp4(data: bytes) -> dict[str, Any]:
    tracks: list[TrackReport] = []
    for trak_start, trak_end in _find_boxes(data, [b"moov", b"trak"]):
        tkhd = list(_find_boxes(data, [b"tkhd"], trak_start, trak_end))
        mdhd = list(_find_boxes(data, [b"mdia", b"mdhd"], trak_start, trak_end))
        stts = list(
            _find_boxes(data, [b"mdia", b"minf", b"stbl", b"stts"], trak_start, trak_end)
        )
        if not tkhd or not mdhd or not stts:
            continue
        track_id = _parse_tkhd_track_id(data[tkhd[0][0] : tkhd[0][1]])
        timescale = _parse_mdhd(data[mdhd[0][0] : mdhd[0][1]])
        entries = _parse_stts(data[stts[0][0] : stts[0][1]])
        durations = expand_stts(entries)
        outlier_flags = flag_outliers(durations)
        modal = Counter(durations).most_common(1)[0][0] if durations else None
        frames = [
            FrameDuration(
                track_id=track_id,
                sample_index=i,
                duration=dur,
                duration_sec=(dur / timescale) if timescale else 0.0,
                outlier=outlier_flags[i],
            )
            for i, dur in enumerate(durations)
        ]
        tracks.append(
            TrackReport(
                track_id=track_id,
                timescale=timescale,
                sample_count=len(durations),
                modal_duration=modal,
                frames=frames,
                outlier_count=sum(outlier_flags),
            )
        )

    tracks.sort(key=lambda t: t.track_id)
    return {
        "tracks": [
            {
                "track_id": t.track_id,
                "timescale": t.timescale,
                "sample_count": t.sample_count,
                "modal_duration": t.modal_duration,
                "outlier_count": t.outlier_count,
                "frames": [asdict(f) for f in t.frames],
            }
            for t in tracks
        ],
        "outlier_count": sum(t.outlier_count for t in tracks),
    }


def ffprobe_frame_durations(path: Path) -> dict[str, Any] | None:
    """Optional cross-check via ffprobe packet durations (best-effort)."""
    if shutil.which("ffprobe") is None:
        return None
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_packets",
        "-show_entries",
        "packet=pts_time,duration_time,stream_index",
        "-of",
        "json",
        str(path),
    ]
    try:
        proc = subprocess.run(cmd, check=True, capture_output=True, text=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    payload = json.loads(proc.stdout or "{}")
    packets = payload.get("packets") or []
    durations = []
    for pkt in packets:
        dur = pkt.get("duration_time")
        if dur is None:
            continue
        try:
            durations.append(float(dur))
        except (TypeError, ValueError):
            continue
    return {"video_packet_duration_times": durations, "count": len(durations)}


def format_human_report(report: dict[str, Any], ffprobe: dict[str, Any] | None = None) -> str:
    lines: list[str] = []
    lines.append("MP4 per-frame duration report")
    lines.append("")
    if not report["tracks"]:
        lines.append("Tracks: (none with stts)")
    for track in report["tracks"]:
        lines.append(
            f"Track {track['track_id']}: timescale={track['timescale']}, "
            f"samples={track['sample_count']}, modal_duration={track['modal_duration']}, "
            f"outliers={track['outlier_count']}"
        )
        lines.append(
            f"{'sample':>8} {'duration':>12} {'seconds':>14} {'outlier':>8}"
        )
        for frame in track["frames"]:
            mark = "YES" if frame["outlier"] else ""
            lines.append(
                f"{frame['sample_index']:8d} {frame['duration']:12d} "
                f"{frame['duration_sec']:14.6f} {mark:>8}"
            )
        lines.append("")

    lines.append(f"Total outliers flagged: {report['outlier_count']}")
    if ffprobe is not None:
        lines.append("")
        lines.append(
            f"ffprobe cross-check: {ffprobe.get('count', 0)} video packets with duration_time"
        )
        times = ffprobe.get("video_packet_duration_times") or []
        if times:
            uniq = sorted(set(round(t, 6) for t in times))
            lines.append(f"ffprobe unique duration_time values: {uniq[:20]}")
    return "\n".join(lines).rstrip() + "\n"


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Report per-frame durations from an MP4 (moov/stts parser)."
    )
    parser.add_argument("input", type=Path, help="Path to an MP4 file")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of a human table",
    )
    parser.add_argument(
        "--ffprobe",
        action="store_true",
        help="Optionally cross-check packet durations with ffprobe",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    data = args.input.read_bytes()
    report = analyze_mp4(data)
    ffprobe_data = ffprobe_frame_durations(args.input) if args.ffprobe else None
    if ffprobe_data is not None:
        report["ffprobe"] = ffprobe_data
    if args.json:
        json.dump(report, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(format_human_report(report, ffprobe_data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
