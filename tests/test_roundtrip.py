#!/usr/bin/env python3
"""Round-trip tests for the PNG carrier encoder/decoder."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "encode" / "python"))

import pack_png_ts  # noqa: E402


def _synthetic_ts(n_packets: int = 8, seed: int = 0) -> bytes:
    """Build a minimal-looking MPEG-TS byte string (188-byte packets)."""
    packets = bytearray()
    for i in range(n_packets):
        pkt = bytearray(188)
        pkt[0] = 0x47
        pkt[1] = 0x00
        pkt[2] = i & 0xFF
        pkt[3] = 0x10 | (i & 0x0F)
        for j in range(4, 188):
            pkt[j] = (seed + i * 17 + j * 3) & 0xFF
        packets.extend(pkt)
    return bytes(packets)


class TestPngEncodeDecode(unittest.TestCase):
    def test_png_roundtrip_all_filter_types(self) -> None:
        width, height = 16, 12
        rgb = bytes((x * 7 + y * 13) & 0xFF for y in range(height) for x in range(width * 3))
        for filter_type in range(5):
            with self.subTest(filter_type=filter_type):
                png = pack_png_ts.encode_png(rgb, width, height, filter_type=filter_type)
                decoded, w, h = pack_png_ts.decode_png(png)
                self.assertEqual((w, h), (width, height))
                self.assertEqual(decoded, rgb)

    def test_carrier_payload_roundtrip_in_process(self) -> None:
        original = _synthetic_ts(12, seed=99)
        for filter_type in range(5):
            with self.subTest(filter_type=filter_type):
                png = pack_png_ts.segment_to_png(original, filter_type=filter_type)
                restored = pack_png_ts.png_to_segment(png)
                self.assertEqual(restored, original)

    def test_pack_is_byte_deterministic(self) -> None:
        original = _synthetic_ts(12, seed=42)
        for filter_type in range(5):
            with self.subTest(filter_type=filter_type):
                png_a = pack_png_ts.segment_to_png(original, filter_type=filter_type)
                png_b = pack_png_ts.segment_to_png(original, filter_type=filter_type)
                self.assertEqual(png_a, png_b)
                self.assertEqual(
                    pack_png_ts.decode_png(png_a)[0],
                    pack_png_ts.decode_png(png_b)[0],
                )


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not available")
class TestMp4Roundtrip(unittest.TestCase):
    def test_mp4_pack_unpack_bytes_identical(self) -> None:
        original = _synthetic_ts(24, seed=7)
        with tempfile.TemporaryDirectory(prefix="test_roundtrip_") as tmp:
            tmp_dir = Path(tmp)
            mp4_path = tmp_dir / "carrier.mp4"
            out_path = tmp_dir / "out.ts"
            pack_png_ts.pack_segments_to_mp4([original], mp4_path)
            segments = pack_png_ts.unpack_mp4_to_segments(mp4_path)
            self.assertEqual(len(segments), 1)
            self.assertEqual(segments[0], original)

            # Also exercise the CLI entrypoints.
            ts_in = tmp_dir / "in.ts"
            ts_in.write_bytes(original)
            self.assertEqual(
                pack_png_ts.main(["pack", str(ts_in), "-o", str(mp4_path)]),
                0,
            )
            self.assertEqual(
                pack_png_ts.main(["unpack", str(mp4_path), "-o", str(out_path)]),
                0,
            )
            self.assertEqual(out_path.read_bytes(), original)
            self.assertGreater(mp4_path.stat().st_size, 0)

    def test_mp4_multi_segment_roundtrip(self) -> None:
        segments = [_synthetic_ts(4, seed=s) for s in (1, 2, 3)]
        with tempfile.TemporaryDirectory(prefix="test_roundtrip_") as tmp:
            tmp_dir = Path(tmp)
            mp4_path = tmp_dir / "carrier.mp4"
            pack_png_ts.pack_segments_to_mp4(segments, mp4_path)
            restored = pack_png_ts.unpack_mp4_to_segments(mp4_path)
            self.assertEqual(restored, segments)

    def test_mp4_different_size_segments_roundtrip(self) -> None:
        # Different packet counts → different gzip sizes → would pick unequal
        # auto dimensions without shared_frame_dimensions (ffmpeg then scales).
        segments = [
            _synthetic_ts(4, seed=1),
            _synthetic_ts(48, seed=2),
            _synthetic_ts(12, seed=3),
        ]
        self.assertNotEqual(len(segments[0]), len(segments[1]))
        self.assertNotEqual(len(segments[1]), len(segments[2]))

        scratch = Path("/tmp/enc-review")
        scratch.mkdir(parents=True, exist_ok=True)
        mp4_path = scratch / "diff_sizes_carrier.mp4"
        out_dir = scratch / "diff_sizes_un"
        if out_dir.exists():
            shutil.rmtree(out_dir)

        pack_png_ts.pack_segments_to_mp4(segments, mp4_path)
        restored = pack_png_ts.unpack_mp4_to_segments(mp4_path)
        self.assertEqual(len(restored), len(segments))
        for i, (got, want) in enumerate(zip(restored, segments)):
            self.assertEqual(got, want, f"segment {i} mismatch")

        # Also via CLI into /tmp/enc-review.
        self.assertEqual(
            pack_png_ts.main(
                ["unpack", str(mp4_path), "-o", str(out_dir)]
            ),
            0,
        )
        for i, want in enumerate(segments):
            path = out_dir / f"segment_{i:06d}.ts"
            self.assertEqual(path.read_bytes(), want)


if __name__ == "__main__":
    unittest.main()
