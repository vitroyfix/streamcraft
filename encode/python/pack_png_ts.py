#!/usr/bin/env python3
"""Pack MPEG-TS segments into a PNG-frame carrier MP4 and unpack them again."""

from __future__ import annotations

import argparse
import gzip
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAGIC = b"TIKTIKPX"
HEADER_SIZE = 12  # magic (8) + length (4)
BPP = 3  # 8-bit RGB


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(data, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _filter_row(filter_type: int, raw: bytes, prev: bytes, bpp: int = BPP) -> bytes:
    n = len(raw)
    out = bytearray(n)
    if filter_type == 0:
        out[:] = raw
    elif filter_type == 1:  # Sub
        for i in range(n):
            left = raw[i - bpp] if i >= bpp else 0
            out[i] = (raw[i] - left) & 0xFF
    elif filter_type == 2:  # Up
        for i in range(n):
            up = prev[i] if prev else 0
            out[i] = (raw[i] - up) & 0xFF
    elif filter_type == 3:  # Average
        for i in range(n):
            left = raw[i - bpp] if i >= bpp else 0
            up = prev[i] if prev else 0
            out[i] = (raw[i] - ((left + up) // 2)) & 0xFF
    elif filter_type == 4:  # Paeth
        for i in range(n):
            left = raw[i - bpp] if i >= bpp else 0
            up = prev[i] if prev else 0
            up_left = prev[i - bpp] if prev and i >= bpp else 0
            out[i] = (raw[i] - _paeth_predictor(left, up, up_left)) & 0xFF
    else:
        raise ValueError(f"unsupported PNG filter type: {filter_type}")
    return bytes(out)


def _unfilter_row(filter_type: int, filt: bytes, prev: bytes, bpp: int = BPP) -> bytes:
    n = len(filt)
    out = bytearray(n)
    if filter_type == 0:
        out[:] = filt
    elif filter_type == 1:  # Sub
        for i in range(n):
            left = out[i - bpp] if i >= bpp else 0
            out[i] = (filt[i] + left) & 0xFF
    elif filter_type == 2:  # Up
        for i in range(n):
            up = prev[i] if prev else 0
            out[i] = (filt[i] + up) & 0xFF
    elif filter_type == 3:  # Average
        for i in range(n):
            left = out[i - bpp] if i >= bpp else 0
            up = prev[i] if prev else 0
            out[i] = (filt[i] + ((left + up) // 2)) & 0xFF
    elif filter_type == 4:  # Paeth
        for i in range(n):
            left = out[i - bpp] if i >= bpp else 0
            up = prev[i] if prev else 0
            up_left = prev[i - bpp] if prev and i >= bpp else 0
            out[i] = (filt[i] + _paeth_predictor(left, up, up_left)) & 0xFF
    else:
        raise ValueError(f"unsupported PNG filter type: {filter_type}")
    return bytes(out)


def encode_png(
    rgb: bytes,
    width: int,
    height: int,
    filter_type: int = 0,
) -> bytes:
    """Encode raw 8-bit RGB pixels into a non-interlaced PNG.

    ``filter_type`` must be 0–4 and is applied to every scanline.
    """
    if width <= 0 or height <= 0:
        raise ValueError("width and height must be positive")
    if filter_type not in range(5):
        raise ValueError("filter_type must be 0–4")
    expected = width * height * BPP
    if len(rgb) != expected:
        raise ValueError(f"rgb length {len(rgb)} != width*height*3 ({expected})")

    stride = width * BPP
    filtered = bytearray()
    prev = b""
    for y in range(height):
        row = rgb[y * stride : (y + 1) * stride]
        filtered.append(filter_type)
        filtered.extend(_filter_row(filter_type, row, prev))
        prev = row

    compressed = zlib.compress(bytes(filtered), level=9)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"".join(
        [
            PNG_SIGNATURE,
            _png_chunk(b"IHDR", ihdr),
            _png_chunk(b"IDAT", compressed),
            _png_chunk(b"IEND", b""),
        ]
    )


def decode_png(data: bytes) -> Tuple[bytes, int, int]:
    """Decode an 8-bit RGB non-interlaced PNG into raw pixels.

    Concatenates all IDAT chunks, zlib-inflates, and unfilters types 0–4.
    """
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("missing PNG signature")
    pos = len(PNG_SIGNATURE)
    width = height = None
    idat = bytearray()

    while pos + 12 <= len(data):
        length = struct.unpack_from(">I", data, pos)[0]
        pos += 4
        chunk_type = data[pos : pos + 4]
        pos += 4
        chunk_data = data[pos : pos + length]
        pos += length
        crc_expected = struct.unpack_from(">I", data, pos)[0]
        pos += 4
        crc_actual = zlib.crc32(chunk_type)
        crc_actual = zlib.crc32(chunk_data, crc_actual) & 0xFFFFFFFF
        if crc_actual != crc_expected:
            raise ValueError(f"bad CRC for {chunk_type!r}")

        if chunk_type == b"IHDR":
            if length != 13:
                raise ValueError("invalid IHDR length")
            width, height, bit_depth, color_type, compression, filtr, interlace = struct.unpack(
                ">IIBBBBB", chunk_data
            )
            if bit_depth != 8 or color_type != 2 or compression != 0 or filtr != 0 or interlace != 0:
                raise ValueError(
                    "only 8-bit RGB non-interlaced PNGs with standard filter/compression are supported"
                )
        elif chunk_type == b"IDAT":
            idat.extend(chunk_data)
        elif chunk_type == b"IEND":
            break

    if width is None or height is None:
        raise ValueError("PNG missing IHDR")
    if not idat:
        raise ValueError("PNG missing IDAT")

    raw = zlib.decompress(bytes(idat))
    stride = width * BPP
    expected = height * (1 + stride)
    if len(raw) != expected:
        raise ValueError(f"inflated size {len(raw)} != expected {expected}")

    rgb = bytearray(height * stride)
    prev = b""
    offset = 0
    for y in range(height):
        filter_type = raw[offset]
        offset += 1
        filt = raw[offset : offset + stride]
        offset += stride
        row = _unfilter_row(filter_type, filt, prev)
        rgb[y * stride : (y + 1) * stride] = row
        prev = row
    return bytes(rgb), width, height


def choose_dimensions(nbytes: int, width: Optional[int] = None, height: Optional[int] = None) -> Tuple[int, int]:
    """Pick frame dimensions that can hold ``nbytes`` of RGB payload."""
    if nbytes <= 0:
        raise ValueError("payload size must be positive")
    if width is not None and height is not None:
        if width * height * BPP < nbytes:
            raise ValueError(
                f"frame {width}x{height} holds {width * height * BPP} bytes, need {nbytes}"
            )
        return width, height
    if width is not None:
        h = max(1, math.ceil(nbytes / (width * BPP)))
        return width, h
    if height is not None:
        w = max(1, math.ceil(nbytes / (height * BPP)))
        return w, height
    side = max(1, math.ceil(math.sqrt(nbytes / BPP)))
    while side * side * BPP < nbytes:
        side += 1
    return side, side


def compress_segment(segment: bytes) -> bytes:
    """Gzip one MPEG-TS segment with a deterministic header (mtime=0)."""
    return gzip.compress(segment, compresslevel=9, mtime=0)


def carrier_payload(segment: bytes) -> bytes:
    """Build magic + length + gzip blob for one segment (no padding)."""
    blob = compress_segment(segment)
    return MAGIC + struct.pack(">I", len(blob)) + blob


def build_frame_pixels(
    segment: bytes,
    width: Optional[int] = None,
    height: Optional[int] = None,
) -> Tuple[bytes, int, int]:
    """Gzip a TS segment and embed it in zero-padded RGB frame pixels."""
    payload = carrier_payload(segment)
    w, h = choose_dimensions(len(payload), width, height)
    pixels = payload + (b"\x00" * (w * h * BPP - len(payload)))
    return pixels, w, h


def shared_frame_dimensions(
    segments: Sequence[bytes],
    width: Optional[int] = None,
    height: Optional[int] = None,
) -> Tuple[int, int]:
    """Choose one width/height that fits every segment's carrier payload."""
    if not segments:
        raise ValueError("need at least one segment")
    max_payload = max(len(carrier_payload(segment)) for segment in segments)
    return choose_dimensions(max_payload, width, height)


def extract_segment_from_pixels(rgb: bytes) -> bytes:
    """Pull the gzipped MPEG-TS segment out of RGB frame pixels."""
    if len(rgb) < HEADER_SIZE:
        raise ValueError("frame too small for carrier header")
    if rgb[:8] != MAGIC:
        raise ValueError(f"bad carrier magic: {rgb[:8]!r}")
    length = struct.unpack_from(">I", rgb, 8)[0]
    end = HEADER_SIZE + length
    if end > len(rgb):
        raise ValueError(f"payload length {length} exceeds frame size {len(rgb)}")
    return gzip.decompress(rgb[HEADER_SIZE:end])


def segment_to_png(
    segment: bytes,
    filter_type: int = 0,
    width: Optional[int] = None,
    height: Optional[int] = None,
) -> bytes:
    pixels, w, h = build_frame_pixels(segment, width, height)
    return encode_png(pixels, w, h, filter_type=filter_type)


def png_to_segment(png_data: bytes) -> bytes:
    rgb, _, _ = decode_png(png_data)
    return extract_segment_from_pixels(rgb)


def _require_ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise RuntimeError("ffmpeg not found on PATH")
    return path


def _run_ffmpeg(args: Sequence[str]) -> None:
    ffmpeg = _require_ffmpeg()
    cmd = [ffmpeg, "-y", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            "ffmpeg failed ({rc}): {err}".format(rc=proc.returncode, err=proc.stderr.strip())
        )


def frames_to_mp4(png_paths: Sequence[Path], output_mp4: Path, fps: int = 1) -> None:
    """Assemble PNG frames into an MP4 using a lossless PNG video codec.

    Uses ``-fps_mode passthrough`` so ffmpeg neither drops, duplicates, nor
    scales frames — every input PNG becomes exactly one output frame.
    """
    if not png_paths:
        raise ValueError("no PNG frames to assemble")
    output_mp4 = Path(output_mp4)
    output_mp4.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="pack_png_ts_") as tmp:
        tmp_dir = Path(tmp)
        for i, src in enumerate(png_paths, start=1):
            dest = tmp_dir / f"frame_{i:06d}.png"
            shutil.copyfile(src, dest)
        pattern = str(tmp_dir / "frame_%06d.png")
        _run_ffmpeg(
            [
                "-framerate",
                str(fps),
                "-i",
                pattern,
                "-fps_mode",
                "passthrough",
                "-vsync",
                "passthrough",
                "-c:v",
                "png",
                "-pix_fmt",
                "rgb24",
                str(output_mp4),
            ]
        )


def mp4_to_frames(input_mp4: Path, output_dir: Path) -> List[Path]:
    """Extract PNG frames from a carrier MP4 with ``ffmpeg -c copy``."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    pattern = str(output_dir / "frame_%06d.png")
    _run_ffmpeg(["-i", str(input_mp4), "-c", "copy", pattern])
    frames = sorted(output_dir.glob("frame_*.png"))
    if not frames:
        raise RuntimeError(f"no PNG frames extracted from {input_mp4}")
    return frames


def pack_segments_to_mp4(
    segments: Sequence[bytes],
    output_mp4: Path | str,
    filter_type: int = 0,
    width: Optional[int] = None,
    height: Optional[int] = None,
    fps: int = 1,
) -> None:
    if not segments:
        raise ValueError("need at least one segment")
    # One shared geometry for every frame so ffmpeg never scales later frames
    # to the first frame's size (which would destroy carrier payloads).
    frame_w, frame_h = shared_frame_dimensions(segments, width, height)
    with tempfile.TemporaryDirectory(prefix="pack_png_ts_") as tmp:
        tmp_dir = Path(tmp)
        paths: List[Path] = []
        for i, segment in enumerate(segments, start=1):
            png_bytes = segment_to_png(
                segment,
                filter_type=filter_type,
                width=frame_w,
                height=frame_h,
            )
            path = tmp_dir / f"frame_{i:06d}.png"
            path.write_bytes(png_bytes)
            paths.append(path)
        frames_to_mp4(paths, Path(output_mp4), fps=fps)


def unpack_mp4_to_segments(input_mp4: Path | str) -> List[bytes]:
    with tempfile.TemporaryDirectory(prefix="pack_png_ts_") as tmp:
        frames = mp4_to_frames(Path(input_mp4), Path(tmp))
        segments: List[bytes] = []
        for frame_path in frames:
            segments.append(png_to_segment(frame_path.read_bytes()))
        return segments


def _read_inputs(paths: Iterable[str]) -> List[bytes]:
    return [Path(p).read_bytes() for p in paths]


def cmd_pack(args: argparse.Namespace) -> int:
    segments = _read_inputs(args.inputs)
    pack_segments_to_mp4(
        segments,
        args.output,
        filter_type=args.filter,
        width=args.width,
        height=args.height,
        fps=args.fps,
    )
    return 0


def cmd_unpack(args: argparse.Namespace) -> int:
    segments = unpack_mp4_to_segments(args.input)
    out = Path(args.output)
    if len(segments) == 1 and not out.exists():
        # Single segment: write directly to the given path (file or create parent).
        if out.suffix or not str(out).endswith(os.sep):
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(segments[0])
            return 0
    # Multiple segments, or output is an existing/intended directory.
    if out.exists() and out.is_file() and len(segments) > 1:
        raise SystemExit("multiple segments extracted; output must be a directory")
    if out.suffix and len(segments) == 1:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(segments[0])
        return 0
    out.mkdir(parents=True, exist_ok=True)
    for i, segment in enumerate(segments):
        (out / f"segment_{i:06d}.ts").write_bytes(segment)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Pack MPEG-TS segments into a PNG-frame carrier MP4 (and unpack)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    pack = sub.add_parser("pack", help="Pack MPEG-TS segment(s) into a carrier MP4")
    pack.add_argument("inputs", nargs="+", help="Input MPEG-TS segment file(s)")
    pack.add_argument("-o", "--output", required=True, help="Output MP4 path")
    pack.add_argument("--width", type=int, default=None, help="PNG frame width (auto if omitted)")
    pack.add_argument("--height", type=int, default=None, help="PNG frame height (auto if omitted)")
    pack.add_argument(
        "--filter",
        type=int,
        default=0,
        choices=range(5),
        help="PNG filter type 0–4 applied to every scanline (default: 0)",
    )
    pack.add_argument("--fps", type=int, default=1, help="Carrier MP4 frame rate (default: 1)")
    pack.set_defaults(func=cmd_pack)

    unpack = sub.add_parser("unpack", help="Unpack MPEG-TS segment(s) from a carrier MP4")
    unpack.add_argument("input", help="Input carrier MP4")
    unpack.add_argument("-o", "--output", required=True, help="Output .ts file or directory")
    unpack.set_defaults(func=cmd_unpack)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
