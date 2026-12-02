#!/usr/bin/env python3
"""Repair MPEG-TS timestamp jumps, then remux to MP4 with stream copy."""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional


def _load_tsfix():
    path = Path(__file__).resolve().parent / "tsfix.py"
    spec = importlib.util.spec_from_file_location("tsfix", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load tsfix from {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fix_video(input_ts: str, output_mp4: str) -> None:
    """Run tsfix on input_ts, then ffmpeg stream-copy remux to output_mp4."""
    tsfix = _load_tsfix()
    with open(input_ts, "rb") as f:
        data = f.read()
    fixed = tsfix.fix_timestamps(data)

    fd, tmp_path = tempfile.mkstemp(suffix=".ts")
    os.close(fd)
    try:
        with open(tmp_path, "wb") as f:
            f.write(fixed)
        cmd = [
            "ffmpeg",
            "-y",
            "-f",
            "mpegts",
            "-i",
            tmp_path,
            "-c",
            "copy",
            "-bsf:a",
            "aac_adtstoasc",
            "-avoid_negative_ts",
            "make_zero",
            "-movflags",
            "+faststart",
            output_mp4,
        ]
        subprocess.run(cmd, check=True)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Repair MPEG-TS timestamp jumps and remux to MP4 (stream copy)."
    )
    parser.add_argument("input", help="Input MPEG-TS path")
    parser.add_argument("output", help="Output MP4 path")
    args = parser.parse_args(argv)
    fix_video(args.input, args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
