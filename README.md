<p align="center">
  <img src="assets/icon.svg" alt="Streamcraft icon" width="160">
</p>

<h1 align="center">Streamcraft</h1>

<p align="center">
  Inspect, repair, and build MPEG-TS / HLS / MP4 streams at the byte level.<br>
  Python · TypeScript · Rust
</p>

---

> **Status: early development.** The folder layout is in place, but most files are still empty placeholders. Nothing in the roadmap below works yet unless its box is ticked.

## What it is for

Streamcraft is a set of small tools for working on video streams one packet at a time:

- **Inspect**: read PTS/DTS/PCR timelines from MPEG-TS input, and measure per-frame durations in the MP4 output.
- **Repair**: find timestamp jumps in MPEG-TS and remove them, then remux to MP4 without re-encoding.
- **Encode**: pack MPEG-TS segments into a PNG-frame "carrier" MP4 and unpack them again, byte for byte.

The reference implementation is Python using only the standard library. The TypeScript package and the Rust crates are ports that must produce byte-identical output.

## Why timestamp jumps matter

MP4 stores a duration for every frame. If the DTS in an MPEG-TS stream suddenly jumps forward by 64 seconds, a plain remux turns that gap into a single frame that lasts 64 seconds, and playback looks frozen.

`tsfix` handles this by walking the 188-byte TS packets and reading the DTS (or PTS when there is no DTS) at each PES start. It keeps one shared offset. When the step between timestamps goes above 45000 ticks (0.5 s at 90 kHz), it adds the excess over the typical step to the offset. It then subtracts that offset from every PTS, DTS, and PCR base, wrapping modulo 2³³.

## Repository layout

```
inspect/            timeline and output diagnostics   (python/, rust/)
repair/             timestamp repair and remux        (python/, rust/)
encode/             PNG carrier packing               (python/, rust/)
packages/
  stream-utils/     TypeScript package (Node 22.6+ and browser, no runtime deps)
crates/
  stream-core/      pure Rust core
  stream-wasm/      thin WebAssembly wrapper around stream-core
tests/              round-trip and cross-language tests
fixtures/           synthetic test stream generator (generated output is never committed)
notes/              debugging log and format notes
```

## Requirements

- Python 3.10+
- `ffmpeg` and `ffprobe` on your `PATH`
- Node.js 22.6+ (for `packages/stream-utils`)
- A stable Rust toolchain (for `crates/`)

## Usage

These commands are the intended interface. They will work as each roadmap item lands.

```sh
# Generate a synthetic test stream with known damage
./fixtures/make_test_stream.sh

# Run every test
make test

# Python tests only
python3 -m unittest discover -s tests -v
```

Remuxing a repaired stream uses stream copy, with no re-encoding:

```sh
ffmpeg -f mpegts -i in.ts -c copy -bsf:a aac_adtstoasc \
       -avoid_negative_ts make_zero -movflags +faststart out.mp4
```

## PNG carrier format

The carrier is an MP4 whose video track is made of PNG frames. Each frame's pixel data (8-bit RGB, non-interlaced) contains:

| Bytes | Content                                   |
|-------|-------------------------------------------|
| 8     | Magic `TIKTIKPX`                          |
| 4     | Payload length, big-endian                |
| n     | Gzip blob holding one MPEG-TS segment     |
| …     | Zero padding to the end of the frame      |

Frames are decoded exactly: IDAT chunks are concatenated, inflated with zlib, and unfiltered (filter types 0–4) by our own code. Browser canvas is never used, because colour management can change pixel values.

## Roadmap

Each item is ticked only once it runs and its tests pass.

**Test data**
- [ ] `fixtures/make_test_stream.sh`: synthetic MPEG-TS with known timestamp damage

**Python (reference implementation)**
- [ ] `inspect/python/diag_pts.py`: PTS/DTS/PCR timeline report for MPEG-TS
- [ ] `inspect/python/diag_out.py`: per-frame duration report for output MP4
- [ ] `repair/python/tsfix.py`: timestamp jump repair
- [ ] `repair/python/fix_video.py`: repair plus remux to MP4
- [ ] `encode/python/pack_png_ts.py`: pack and unpack the PNG carrier
- [ ] `tests/test_roundtrip.py`: encode → decode gives byte-identical output

**TypeScript**
- [ ] `packages/stream-utils`: PNG carrier decoder and `tsfix` port
- [ ] `tests/make_cross_fixtures.py`: shared fixtures so TypeScript output matches Python byte for byte

**Rust**
- [ ] `crates/stream-core`: core parsing and repair
- [ ] `crates/stream-wasm`: WebAssembly bindings
- [ ] `inspect/rust`, `repair/rust`, `encode/rust`: CLI ports

**Tooling**
- [ ] `Makefile`: `make test` runs every suite
- [ ] `.github/workflows/ci.yml`: CI for all three languages

## Testing approach

- Every tool is tested on synthetic data with known damage.
- Round trip: encoding then decoding must return the original bytes exactly.
- Cross-language: TypeScript and Rust output must match the Python output byte for byte.
- Fixes are checked by measuring the output file, not by reasoning about the input.

## Contributing

- Python: standard library only. Every script is an `argparse` CLI with no hardcoded paths.
- TypeScript: `strict` mode, no runtime dependencies.
- Rust: `stream-core` stays pure; `stream-wasm` only wraps it.
- Do not commit media files (`.mp4`, `.png`, recordings) or anything in `fixtures/out/`. Use synthetic fixtures only.
- Record every non-trivial bug in `notes/debugging-log.md`.

## License

[MIT](LICENSE)
