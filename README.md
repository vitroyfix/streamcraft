<p align="center">
  <img src="assets/icon.svg" alt="Streamstitch icon" width="160">
</p>

<h1 align="center">Streamstitch</h1>

<p align="center">
  Inspect, repair, and pack MPEG-TS / MP4 streams at the byte level.<br>
  Python · TypeScript · Rust
</p>

<p align="center">
  <a href="https://github.com/vitroyfix/streamstitch/actions/workflows/ci.yml"><img src="https://github.com/vitroyfix/streamstitch/actions/workflows/ci.yml/badge.svg" alt="CI status"></a>
</p>

---

Streamstitch is a small toolkit for working on MPEG-TS and MP4 streams one packet (or one frame) at a time. The Python scripts are the reference implementation (standard library only). The TypeScript package `@streamstitch/stream-utils` and the Rust crate `stream-core` (with `inspect-rust`, `repair-rust`, and `encode-rust` CLIs) are ports that must match Python byte for byte.

## Why this exists

MP4 stores a duration for every frame. When the DTS in an MPEG-TS stream jumps forward, a normal remux turns the gap into one very long frame, so the picture freezes while the audio keeps playing. Streamstitch finds those jumps, removes them, and remuxes with stream copy (no re-encoding).

## Features

### Inspect

- `inspect/python/diag_pts.py` — walk an MPEG-TS file and report per-PID PES PTS/DTS steps and PCR samples; flag steps above 45000 ticks (0.5 s at 90 kHz). Optional `--json`.
- `inspect/python/diag_out.py` — parse an MP4 `moov`/`stts` tree and report per-sample durations, modal duration, and outliers. Optional `--json` and `--ffprobe`.

### Repair

- `repair/python/tsfix.py` — remove large PTS/DTS/PCR jumps from an MPEG-TS file in place (same packet count).
- `repair/python/fix_video.py` — run `tsfix`, then remux to MP4 with ffmpeg stream copy (`-c copy -bsf:a aac_adtstoasc -avoid_negative_ts make_zero -movflags +faststart`).

### Pack / unpack (PNG carrier)

A **PNG carrier** is an MP4 whose video frames are PNGs that hold MPEG-TS segments.

- `encode/python/pack_png_ts.py pack` — gzip each MPEG-TS segment, embed it in 8-bit RGB PNG frame pixels (`TIKTIKPX` layout), and assemble a lossless PNG-codec MP4.
- `encode/python/pack_png_ts.py unpack` — extract PNG frames with `ffmpeg -c copy`, decode pixels with our own unfilter code, and write the original segment bytes.

### TypeScript

Package `@streamstitch/stream-utils` (Node 22.6+, no runtime dependencies) exports:

- `fixTimestamps` — MPEG-TS jump repair (Python-compatible)
- `decodePng` — 8-bit RGB PNG decode (IDAT concat, inflate, filters 0–4)
- `pngToSegment` / `extractSegmentFromPixels` — PNG carrier → MPEG-TS segment

### Rust

- `crates/stream-core` — pure Rust TS/PES/PCR parsing, `tsfix`, and PNG carrier codec
- CLIs (built with `cargo build --workspace`): `inspect-rust`, `repair-rust`, `encode-rust`
- `crates/stream-wasm` — thin `wasm-bindgen` wrapper; compiles natively, wasm32 build not yet verified

`repair-rust` matches Python `tsfix` byte for byte on the clean, 0.6 s, and 64 s fixtures. Rust decodes Python PNG carrier frames byte for byte, and Python unpacks Rust-packed PNG carriers.

## Install

```sh
git clone https://github.com/vitroyfix/streamstitch.git
cd streamstitch
```

Requirements:

- Python 3.10+
- `ffmpeg` and `ffprobe` on `PATH`
- Node.js 22.6+ (for `packages/stream-utils`)
- A stable Rust toolchain (required for `make test`)

Nothing in this repository is published to PyPI, npm, or crates.io yet, so everything here runs from the clone.

## Quick start

```sh
# Synthetic MPEG-TS with known timestamp damage → fixtures/out/
make fixtures

# Builds and tests Python, TypeScript, and Rust
make test
```

Example `make fixtures` result:

```text
Generating synthetic MPEG-TS fixtures into .../fixtures/out
  clean.ts      — continuous timeline (~3 s)
  jump_64s.ts   — one forward DTS/PTS jump of ~64 s after ~1.5 s
  jump_0p6s.ts  — one forward jump of ~0.6 s (just above the 0.5 s threshold)
```

## Usage

### Inspect a damaged MPEG-TS timeline

```sh
python3 inspect/python/diag_pts.py fixtures/out/jump_0p6s.ts
```

```text
MPEG-TS timeline (clock=90000 Hz, jump > 45000 ticks)

PES PID 256 (76 samples)
     idx          PTS          DTS         step   jump
     ...
     266       135290            -         3600
     274       187200            -        51910    YES
     ...
Total jumps flagged: 3
```

JSON form:

```sh
python3 inspect/python/diag_pts.py --json fixtures/out/jump_0p6s.ts
```

### Repair timestamps, then check the MP4

```sh
python3 repair/python/tsfix.py fixtures/out/jump_0p6s.ts fixtures/out/jump_0p6s.fixed.ts
python3 inspect/python/diag_pts.py fixtures/out/jump_0p6s.fixed.ts
# → Total jumps flagged: 0

python3 repair/python/fix_video.py fixtures/out/jump_0p6s.ts fixtures/out/jump_0p6s.fixed.mp4
python3 inspect/python/diag_out.py fixtures/out/jump_0p6s.fixed.mp4
```

```text
Track 1: timescale=90000, samples=76, modal_duration=3600, outliers=0
Track 2: timescale=44100, samples=132, modal_duration=1024, outliers=1
```

The Track 2 outlier is a single ~7 ms audio frame (1354 vs 1024 samples) at the splice. That is expected: the shared offset keeps audio and video in sync, and the two synthetic halves were encoded separately.

A plain remux of the same damaged input keeps the long frame:

```sh
ffmpeg -y -f mpegts -i fixtures/out/jump_0p6s.ts -c copy -bsf:a aac_adtstoasc \
  -avoid_negative_ts make_zero -movflags +faststart fixtures/out/jump_0p6s.plain.mp4
python3 inspect/python/diag_out.py fixtures/out/jump_0p6s.plain.mp4
```

```text
Track 1: timescale=90000, samples=76, modal_duration=3600, outliers=1
      37        51910       0.576778      YES
```

### Pack / unpack PNG carrier MP4s

```sh
python3 encode/python/pack_png_ts.py pack -o fixtures/out/carrier.mp4 \
  fixtures/out/jump_64s.ts fixtures/out/clean.ts

python3 encode/python/pack_png_ts.py unpack -o fixtures/out/unpacked \
  fixtures/out/carrier.mp4
# → fixtures/out/unpacked/segment_000000.ts
# → fixtures/out/unpacked/segment_000001.ts  (byte-identical to the inputs)
```

`pack` options: `-o/--output`, `--width`, `--height`, `--filter {0,1,2,3,4}`, `--fps` (default 1).  
`unpack` options: `-o/--output` (a `.ts` file for one segment, or a directory for many).

### Rust CLIs

After `cargo build --workspace`:

```sh
./target/debug/inspect-rust fixtures/out/jump_0p6s.ts
# Print PTS/DTS/PCR timeline events from an MPEG-TS file.

./target/debug/repair-rust fixtures/out/jump_0p6s.ts fixtures/out/jump_0p6s.rust.ts
# Remove large PTS/DTS/PCR jumps using the Streamstitch tsfix algorithm.

./target/debug/encode-rust pack [--width N] fixtures/out/clean.ts fixtures/out/clean.png
./target/debug/encode-rust unpack fixtures/out/clean.png fixtures/out/clean.from_png.ts
```

### Cross-language fixtures

```sh
python3 tests/make_cross_fixtures.py -o fixtures/out/cross
```

Writes deterministic synthetic `.ts` / `.png` inputs and Python reference outputs for TypeScript and Rust byte-identical checks.

## How `tsfix` works

MPEG-TS timestamps are 33-bit values at 90 kHz. MP4 stores a duration for every sample; a sudden DTS jump of 0.6 s (or 64 s) becomes one frozen frame of that length after a remux.

`tsfix` walks the file in 188-byte packets and, at each PES start, reads **DTS** (or **PTS** when there is no DTS). It keeps one **shared offset** across all PIDs, plus a per-PID previous corrected timestamp and a per-PID window of the last **8** positive normal steps. That PID’s **typical step** is the **median** of its window (or the median of other PIDs’ medians if it has no samples yet; or 0 on a full cold start).

A signed step on PID X is a jump only if it is **greater than `typical[X] + 45000`** (0.5 s above that PID’s own cadence) or **less than `-45000`** (large backward). On a cold start—no samples on any PID—only a large backward step counts as a jump; the first forward step establishes typical. When a jump is detected, `(unsigned_step − typical)` is added to the shared offset. The offset is then subtracted from every **PTS**, **DTS**, and **PCR base**, wrapping modulo **2³³**. PES timestamps in a packet are rewritten before PCR so both see the updated offset; packet count is unchanged and PTS/DTS prefix nibbles are preserved.

Only PES with a video (`0xE0`–`0xEF`) or audio (`0xC0`–`0xDF`) stream id take part in jump detection and update typical steps. Other timestamped PES, such as subtitles or metadata on `0xBD` or `0xFD`, never move the offset, but they still have it subtracted, so they stay aligned with the audio and video across a splice.

A fixed absolute 45000-tick threshold is wrong for real HLS audio: streams such as Apple’s public bipbop test carry about 0.5 s of AAC per PES, so normal audio steps sit near 45000 ticks and would be misread as jumps. That would shift audio against video even on undamaged segments; comparing against each PID’s own typical (plus 45000) keeps those cadences intact while still catching true splices.

### Worked example

At 25 fps the normal video step is 3600 ticks (median of the last 8 normal steps). Suppose the last good PTS on the video PID is `135290`, and the next PES jumps to `187200`:

| Quantity | Value |
|----------|------:|
| Raw step | `187200 − 135290 = 51910` |
| Typical step | `3600` |
| Jump test | `51910 > 3600 + 45000` (= 48600) → jump |
| Offset increase | `51910 − 3600 = 48310` |
| Corrected PTS | `(187200 − 48310) mod 2³³ = 138890` |
| Restored step | `138890 − 135290 = 3600` |

Audio on another PID sees the same shared offset at the splice, so A/V stay aligned without borrowing the wrong cadence for the restored delta.

### Tested on real streams

Checked against raw segments from Apple’s public bipbop HLS stream: undamaged segments are left byte-identical; a joined clip with a ~379 s gap is repaired to a continuous 40 s timeline with the end audio–video offset unchanged (−0.135 s). Python, TypeScript, and Rust outputs are byte-identical.

## Important: ffmpeg 8 and large jumps

ffmpeg 8’s MPEG-TS demuxer applies a discontinuity threshold on the order of ~10 s. A **plain remux** of `jump_64s.ts` therefore silently heals the ~64 s gap, so the freeze never appears in the MP4. Measured on this tree:

| Input | Remux flags | Notable `diag_out` sample |
|-------|-------------|---------------------------|
| `jump_0p6s.ts` | plain (`-c copy` …) | duration `51910` ticks (~0.577 s) |
| `jump_64s.ts` | plain | large gap healed (no ~64 s frame) |
| `jump_64s.ts` | add `-copyts` | duration `5757910` ticks (~63.98 s) |

Tests and demos that need to *show* a long frame on a 64 s fixture must remux with `-copyts`. The ~0.6 s fixture (`jump_0p6s.ts`) stays below ffmpeg’s heal threshold, so a plain remux still shows the damage — that is what `fix_video` / `diag_out` checks use for the “before” case. After `tsfix`, `fix_video`’s normal remux (no `-copyts`) is correct because the jump is already gone.

## PNG carrier format

Each PNG carrier frame’s pixel data (8-bit RGB, non-interlaced) contains:

| Bytes | Content |
|------:|---------|
| 8 | Magic `TIKTIKPX` |
| 4 | Payload length, big-endian |
| n | Gzip blob holding one MPEG-TS segment (`mtime=0` for determinism) |
| … | Zero padding to the end of the frame |

All frames in one PNG carrier share the same width/height (sized for the largest segment). Frames are decoded exactly: IDAT chunks are concatenated, inflated with zlib, and unfiltered (types 0–4) by our own code — never via browser canvas, which can alter pixel values under colour management.

## Testing

```sh
make fixtures          # regenerate fixtures/out/
make test              # builds and tests Python, TypeScript, and Rust
python3 -m unittest discover -s tests -v
npm test --prefix packages/stream-utils
cargo test --workspace
```

`make test` builds the Rust workspace first, then runs the Python unittest suite, TypeScript tests, and `cargo test --workspace`. Cross-language checks (`tests/test_cross.py` + `tests/make_cross_fixtures.py`) compare TypeScript and Rust against the Python reference outputs byte for byte. The tests check each fix by measuring the output files (timeline tables, `stts` durations, round-trip bytes), not by reasoning about the input alone.

## Repository layout

```text
inspect/            timeline and output diagnostics   (python/, rust/)
repair/             timestamp repair and remux        (python/, rust/)
encode/             PNG carrier packing               (python/, rust/)
packages/
  stream-utils/     @streamstitch/stream-utils (Node 22.6+, no runtime deps)
crates/
  stream-core/      pure Rust core (TS/PES/PCR, tsfix, PNG carrier)
  stream-wasm/      WebAssembly wrapper (native build OK; wasm32 not yet verified)
tests/              round-trip and cross-language tests
fixtures/           synthetic stream generator (fixtures/out/ is never committed)
notes/              debugging log and format notes
.github/workflows/  CI
```

## Known limitations

- `tsfix` keeps one shared offset across all PIDs. A jump detected on one PID shifts every PID by the same amount.
- On a cold start (no samples yet on any PID), only a large backward step counts as a jump. The first forward step sets the typical step.
- The PNG carrier has no encryption or authentication. PNG chunk CRCs and the gzip CRC-32 catch accidental corruption, but nothing protects against deliberate tampering.
- `crates/stream-wasm` compiles natively, but the wasm32 build has not been verified.
- `fix_video.py` and `pack_png_ts.py pack` / `unpack` call `ffmpeg`, so it must be on `PATH`.
- Audio carried on stream id 0xBD (AC-3/E-AC-3) does not detect jumps, so an audio-only stream of that kind is not repaired.
- PNG carrier unpack does not limit decompressed size or declared payload length, so a crafted carrier can force very large allocations.

## Roadmap

Each item is ticked only once it runs and its tests pass.

**Test data**
- [x] `fixtures/make_test_stream.sh`: synthetic MPEG-TS with known timestamp damage

**Python (reference implementation)**
- [x] `inspect/python/diag_pts.py`: PTS/DTS/PCR timeline report for MPEG-TS
- [x] `inspect/python/diag_out.py`: per-frame duration report for output MP4
- [x] `repair/python/tsfix.py`: timestamp jump repair
- [x] `repair/python/fix_video.py`: repair plus remux to MP4
- [x] `encode/python/pack_png_ts.py`: pack and unpack the PNG carrier
- [x] `tests/test_roundtrip.py`: encode → decode gives byte-identical output

**TypeScript**
- [x] `packages/stream-utils`: PNG carrier decoder and `tsfix` port
- [x] `tests/make_cross_fixtures.py`: shared fixtures so TypeScript output matches Python byte for byte

**Rust**
- [x] `crates/stream-core`: core parsing and repair
- [ ] `crates/stream-wasm`: WebAssembly bindings (compiles natively; wasm32 build not yet verified)
- [x] `inspect/rust`, `repair/rust`, `encode/rust`: CLI ports

**Tooling**
- [x] `Makefile`: `make test` runs every suite
- [x] `.github/workflows/ci.yml`: CI for all three languages

**Hardening**
- [x] tsfix: only video/audio stream ids detect jumps; every PID carrying PTS/DTS still receives the shared offset
- [ ] PNG carrier unpack: cap inflated size and declared payload length in Python, TypeScript and Rust
- [ ] Rust PNG decoder: checked arithmetic on header-derived sizes; validate compression and filter bytes
- [ ] Test: natural 33-bit rollover on a healthy stream, in all three languages

## Contributing

The full rules are in [CONTRIBUTING.md](CONTRIBUTING.md). The short version:

- Python: standard library only. Every script is an `argparse` CLI with no hardcoded paths.
- TypeScript: `strict` mode, no runtime dependencies.
- Rust: `stream-core` stays pure; `stream-wasm` only wraps it.
- Do not commit media files (`.mp4`, `.png`, recordings) or anything in `fixtures/out/`. Use synthetic fixtures only.
- Record every non-trivial bug in `notes/debugging-log.md`.

## License

[MIT](LICENSE)
