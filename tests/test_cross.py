#!/usr/bin/env python3
"""Cross-language checks: TypeScript (and optional Rust) vs Python reference."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from make_cross_fixtures import write_cross_fixtures  # noqa: E402

STREAM_UTILS = ROOT / "packages" / "stream-utils" / "src" / "index.ts"
REPAIR_RUST = ROOT / "target" / "debug" / "repair-rust"
ENCODE_RUST = ROOT / "target" / "debug" / "encode-rust"
PTS_MOD = 1 << 33


def _node_available() -> bool:
    return shutil.which("node") is not None


def _write_ts_runner(tmp: Path) -> Path:
    """Write a small TS harness that imports stream-utils via an absolute path."""
    import_path = STREAM_UTILS.resolve().as_posix()
    runner = tmp / "cross_runner.ts"
    runner.write_text(
        textwrap.dedent(
            f"""\
            import {{ readFileSync, writeFileSync }} from "node:fs";
            import {{ fixTimestamps, pngToSegment }} from "{import_path}";

            const [cmd, inputPath, outputPath] = process.argv.slice(2);
            if (!cmd || !inputPath || !outputPath) {{
              console.error("usage: cross_runner.ts <fix|png> <input> <output>");
              process.exit(2);
            }}
            const data = new Uint8Array(readFileSync(inputPath));
            if (cmd === "fix") {{
              writeFileSync(outputPath, fixTimestamps(data));
            }} else if (cmd === "png") {{
              const segment = await pngToSegment(data);
              writeFileSync(outputPath, segment);
            }} else {{
              console.error(`unknown command: ${{cmd}}`);
              process.exit(2);
            }}
            """
        ),
        encoding="utf-8",
    )
    return runner


def _run_node_ts(runner: Path, cmd: str, input_path: Path, output_path: Path) -> None:
    proc = subprocess.run(
        [
            "node",
            "--experimental-strip-types",
            str(runner),
            cmd,
            str(input_path),
            str(output_path),
        ],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"node runner failed ({proc.returncode}):\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )


class TestCrossLanguage(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="streamstitch_cross_")
        cls.fx = Path(cls._tmpdir.name)
        write_cross_fixtures(cls.fx)
        cls.runner = _write_ts_runner(cls.fx) if _node_available() else None

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmpdir.cleanup()

    def test_python_fixtures_exist(self) -> None:
        for name in (
            "ts_jump_64s.in.ts",
            "ts_jump_64s.python.ts",
            "ts_jump_0p6s.in.ts",
            "ts_jump_0p6s.python.ts",
            "carrier_segment.ts",
            "carrier_filter0.png",
            "carrier_filter4.png",
            "manifest.json",
        ):
            path = self.fx / name
            self.assertTrue(path.is_file(), f"missing {name}")
            self.assertGreater(path.stat().st_size, 0)

        # Jump inputs must differ from Python-fixed outputs (damage was present).
        self.assertNotEqual(
            (self.fx / "ts_jump_64s.in.ts").read_bytes(),
            (self.fx / "ts_jump_64s.python.ts").read_bytes(),
        )
        self.assertNotEqual(
            (self.fx / "ts_jump_0p6s.in.ts").read_bytes(),
            (self.fx / "ts_jump_0p6s.python.ts").read_bytes(),
        )

    def test_typescript_fix_timestamps_byte_identical(self) -> None:
        if not _node_available():
            self.skipTest("node not found on PATH; skipping TypeScript cross-check")
        assert self.runner is not None

        for stem in ("ts_jump_64s", "ts_jump_0p6s"):
            with self.subTest(stem=stem):
                out = self.fx / f"{stem}.typescript.ts"
                _run_node_ts(
                    self.runner,
                    "fix",
                    self.fx / f"{stem}.in.ts",
                    out,
                )
                self.assertEqual(
                    out.read_bytes(),
                    (self.fx / f"{stem}.python.ts").read_bytes(),
                    f"TypeScript fixTimestamps diverged from Python for {stem}",
                )

    def test_typescript_png_to_segment_byte_identical(self) -> None:
        if not _node_available():
            self.skipTest("node not found on PATH; skipping TypeScript cross-check")
        assert self.runner is not None

        want = (self.fx / "carrier_segment.ts").read_bytes()
        for name in ("carrier_filter0.png", "carrier_filter4.png"):
            with self.subTest(png=name):
                out = self.fx / f"{name}.typescript.ts"
                _run_node_ts(self.runner, "png", self.fx / name, out)
                self.assertEqual(
                    out.read_bytes(),
                    want,
                    f"TypeScript pngToSegment diverged from original segment for {name}",
                )

    def test_rust_repair_byte_identical_if_built(self) -> None:
        if not REPAIR_RUST.is_file():
            self.skipTest(
                f"Rust binary not found at {REPAIR_RUST}; skipping repair cross-check"
            )
        for stem in ("ts_jump_64s", "ts_jump_0p6s"):
            with self.subTest(stem=stem):
                out = self.fx / f"{stem}.rust.ts"
                proc = subprocess.run(
                    [str(REPAIR_RUST), str(self.fx / f"{stem}.in.ts"), str(out)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"repair-rust failed:\n{proc.stderr}",
                )
                self.assertEqual(
                    out.read_bytes(),
                    (self.fx / f"{stem}.python.ts").read_bytes(),
                    f"Rust repair-rust diverged from Python for {stem}",
                )

    def test_rust_encode_unpack_byte_identical_if_built(self) -> None:
        if not ENCODE_RUST.is_file():
            self.skipTest(
                f"Rust binary not found at {ENCODE_RUST}; skipping encode cross-check"
            )
        want = (self.fx / "carrier_segment.ts").read_bytes()
        for name in ("carrier_filter0.png", "carrier_filter4.png"):
            with self.subTest(png=name):
                out = self.fx / f"{name}.rust.ts"
                proc = subprocess.run(
                    [str(ENCODE_RUST), "unpack", str(self.fx / name), str(out)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"encode-rust unpack failed:\n{proc.stderr}",
                )
                self.assertEqual(
                    out.read_bytes(),
                    want,
                    f"Rust encode-rust unpack diverged for {name}",
                )


SPARSE_STEMS = ("ts_sparse_healthy", "ts_sparse_jump")


def _pes_timelines(data: bytes) -> dict[int, list[int]]:
    """Map PID -> list of PES timeline timestamps (DTS, else PTS) in stream order."""
    tsfix = sys.modules["tsfix"]
    buf = bytearray(data)
    out: dict[int, list[int]] = {}
    for base in range(0, len(buf) - len(buf) % 188, 188):
        if buf[base] != 0x47 or not (buf[base + 1] >> 6) & 0x01:
            continue
        payload = tsfix._payload_offset(buf, base)
        if payload is None or payload >= base + 188:
            continue
        parsed = tsfix._parse_pes_timestamps(buf, payload, base + 188)
        if parsed is None:
            continue
        pid = ((buf[base + 1] & 0x1F) << 8) | buf[base + 2]
        out.setdefault(pid, []).append(parsed[4])
    return out


class TestSparseTrack(unittest.TestCase):
    """A sparse subtitle PID (0xBD) must not drive jump detection."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="streamstitch_sparse_")
        cls.fx = Path(cls._tmpdir.name)
        write_cross_fixtures(cls.fx)
        cls.runner = _write_ts_runner(cls.fx) if _node_available() else None

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmpdir.cleanup()

    def _outputs(self, stem: str) -> dict[str, bytes]:
        """tsfix output for ``stem`` from every available implementation."""
        outs = {"python": (self.fx / f"{stem}.python.ts").read_bytes()}
        src = self.fx / f"{stem}.in.ts"
        if self.runner is not None:
            dst = self.fx / f"{stem}.typescript.ts"
            _run_node_ts(self.runner, "fix", src, dst)
            outs["typescript"] = dst.read_bytes()
        if REPAIR_RUST.is_file():
            dst = self.fx / f"{stem}.rust.ts"
            proc = subprocess.run(
                [str(REPAIR_RUST), str(src), str(dst)], capture_output=True, text=True
            )
            self.assertEqual(proc.returncode, 0, f"repair-rust failed:\n{proc.stderr}")
            outs["rust"] = dst.read_bytes()
        return outs

    def test_healthy_stream_unchanged(self) -> None:
        src = (self.fx / "ts_sparse_healthy.in.ts").read_bytes()
        for lang, out in self._outputs("ts_sparse_healthy").items():
            with self.subTest(lang=lang):
                self.assertEqual(out, src, f"{lang} changed a healthy stream")

    def test_jump_closed_and_cues_keep_spacing(self) -> None:
        from make_cross_fixtures import (
            JUMP_0P6S,
            SPARSE_SUB_PID,
            SPARSE_VIDEO_PID,
        )

        src = _pes_timelines((self.fx / "ts_sparse_jump.in.ts").read_bytes())
        for lang, out in self._outputs("ts_sparse_jump").items():
            with self.subTest(lang=lang):
                got = _pes_timelines(out)
                video = got[SPARSE_VIDEO_PID]
                steps = {(b - a) % PTS_MOD for a, b in zip(video, video[1:])}
                self.assertEqual(steps, {3600}, f"{lang}: video gap not closed")

                cues_in = src[SPARSE_SUB_PID]
                cues_out = got[SPARSE_SUB_PID]
                self.assertEqual(cues_out[0], cues_in[0], f"{lang}: pre-splice cue moved")
                for k in range(1, len(cues_in)):
                    shift = (cues_in[k] - cues_out[k]) % PTS_MOD
                    self.assertEqual(
                        shift, JUMP_0P6S, f"{lang}: cue {k} not shifted like the video"
                    )

    def test_languages_byte_identical(self) -> None:
        for stem in SPARSE_STEMS:
            outs = self._outputs(stem)
            for lang, out in outs.items():
                with self.subTest(stem=stem, lang=lang):
                    self.assertEqual(out, outs["python"], f"{lang} diverged from Python")


if __name__ == "__main__":
    unittest.main()
