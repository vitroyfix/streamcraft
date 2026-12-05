# Debugging log

## fixtures / make_test_stream.sh

### setpts offset must include first-segment duration

Naive approach: encode part A (~1.5 s), encode part B with `setpts=PTS+JUMP/TB`, then `cat` the two `.ts` files.

That does **not** produce a forward jump of `JUMP` seconds:

- Both segments start near the same mux timeline origin (with `-muxdelay 0`, ~0.02 s).
- Part A ends near `DUR_A`.
- Part B with `+JUMP` starts near `JUMP`.
- If `JUMP` is 0.6 s, part B starts *before* part A ended → backward / no detectable forward gap.
- If `JUMP` is 64 s, the observed gap is about `64 - DUR_A` (~62.5 s), not ~64 s.

**Fix:** offset part B by `DUR_A + JUMP` so the DTS/PTS step from the end of A to the start of B is approximately `JUMP`. Verified with ffprobe packet `dts_time` diffs (~63.98 s and ~0.58 s for JUMP=64 and JUMP=0.6).

## repair (tsfix / fix_video)

### Shared typical_step broke A/V cadence after a splice

**Symptom:** With interleaved video (3600-tick) and audio (1920-tick) PES timestamps and a single shared `typical_step`, a 64 s jump on video was corrected using the last *audio* step as the typical step. Post-fix video steps became 1920 instead of 3600.

**Cause:** Jump handling does `offset += step - typical_step`. A global typical step is whatever stream last had a normal delta, so the restored delta after a jump equals that foreign cadence.

**Fix:** Keep **one shared offset** (as the README requires) but store **per-PID** previous corrected timestamps and per-PID typical steps (`typical_step[pid]`). On a jump on PID X, add `(step - typical_step[X])`; if X has no sample yet, fall back to another PID's typical (median) or 0. Detecting the jump in the already-corrected domain also prevents a second PID at the same splice from adding the excess twice. Preserve the original 4-bit PTS/DTS prefix nibble on rewrite.

### Sparse subtitle PID (0xBD) was treated as a stream of splices

**Symptom:** A healthy stream (25 fps video on 0xE0 plus subtitle cues on 0xBD at 0, 2, 4, …, 16 and 26 s) came out of `tsfix` changed. The cues were pulled to one frame after each other (0.0, 0.04, 0.08, … s) and `repair-rust` reported `jumps=18` on a stream with no damage. Python, TypeScript and Rust outputs were byte-identical, so the cross-language tests could not catch it.

**Cause:** Every PES carrying a PTS/DTS took part in jump detection. The subtitle PID never collected its own normal steps (each 2 s gap counted as a jump, and jumps are not recorded as normal steps), so it was always judged against the video's 3600-tick typical step. Each gap moved the shared offset; the next video frame then looked like a backward jump and moved it back.

**Measured:** new fixtures `ts_sparse_healthy` and `ts_sparse_jump` (0.6 s splice at 1.5 s on all PIDs) in `tests/make_cross_fixtures.py`. Before the fix, `TestSparseTrack` failed in all three languages (healthy output != input; cue 1 shifted 230400 ticks instead of 54000).

**Fix:** Only video (0xE0-0xEF) and audio (0xC0-0xDF) PES detect jumps and update typical steps. Every timestamped PES and every PCR still has the shared offset subtracted. SHA-256 of `tsfix` output for `clean.ts`, `jump_0p6s.ts`, `jump_64s.ts` and both cross jump inputs is unchanged in all three languages, and the sparse fixtures now pass (healthy unchanged; cues keep their spacing and shift with the video).

### ffmpeg 8 silently heals jumps ≳10 s on plain remux

**Symptom:** A 64 s TS jump remuxed with the README command (no `-copyts`) produced no long MP4 frame, so `fix_video` looked like a no-op success.

**Cause:** ffmpeg 8's mpegts demuxer applies `dts_delta_threshold` (~10 s) and corrects large discontinuities during demux unless timestamps are preserved with `-copyts`.

**Verification that actually proves the fix** (fixtures copied to `/tmp` from `fixtures/fixtures/out/`):
1. **~0.6 s jump** (`jump_0p6s.ts`): plain remux keeps a long packet (~51910 ticks); after `fix_video` every video packet duration is exactly **3600** ticks (25 fps).
2. **64 s jump** (`jump_64s.ts`): remux **with `-copyts`** shows the freeze (~5757910 ticks); `fix_video` (README remux, unchanged) yields all **3600**-tick packets.

### Absolute 45000-tick jump threshold wrecked real AAC PES

**Symptom:** On Apple bipbop HLS `seg0.ts` (undamaged), audio PES steps are ~17k–67k ticks (~0.2–0.75 s of AAC per PES). The old rule `step > 45000` treated normal audio as jumps and pulled the last audio PTS from **19.84 s → 13.90 s** (~6 s early vs video).

**Fix:** Per-PID relative rule — `typical[pid]` is the **median of the last 8 positive normal steps**. Jump iff **`signed_step > typical + 45000`** (forward splice) or **`signed_step < -45000`** (large backward). One-sided forward tolerance keeps AAC PES cadence (~17k–67k, including drops from ~67k→17k) from looking like jumps; requiring a large backward avoids treating small cross-PID splice residuals as a second offset update. Before this PID has samples, use other PIDs' median typicals; on a cold start only a large backward step is a jump. Shared offset / mod 2³³ / prefix / PES-before-PCR unchanged.

## encode (pack_png_ts)

### gzip header mtime made pack output non-deterministic

`gzip.compress(segment, compresslevel=9)` embeds the current Unix time in the gzip header (bytes 4–7). Packing the same MPEG-TS segment twice therefore produced different PNG/IDAT bytes, which would break byte-identical cross-language checks against TypeScript/Rust ports.

Fix: pass `mtime=0` so the gzip header is stable. Added `test_pack_is_byte_deterministic` to assert identical PNG bytes (and decoded frame pixels) across two packs of the same segment for every filter type.

### Unequal per-segment frame sizes broke multi-segment MP4 unpack

Packing two real segments (`jump_64s.ts` then `clean.ts`) and unpacking failed with `ValueError: bad carrier magic: b'SHJSIMTQ'`. Each segment chose its own auto width/height from its gzip payload size. ffmpeg then scaled later frames to the first frame's geometry when muxing the PNG sequence into MP4, corrupting the carrier pixels.

Fix: compute one shared width/height from the largest segment payload (`shared_frame_dimensions`) and encode every frame at that size with zero padding. Mux with `-fps_mode passthrough` / `-vsync passthrough` so frames are not dropped, duplicated, or scaled. Added `test_mp4_different_size_segments_roundtrip` covering 2+ unequal synthetic segments through a full MP4 round trip.

## typescript (packages/stream-utils)

### JS bitwise shifts truncate 33-bit PTS/PCR

**Symptom / risk:** MPEG-TS PTS and PCR base are 33-bit. In JavaScript, `<<` / `>>` go through ToInt32, so `1 << 33 === 2` and assembling a PTS with `<< 29` can lose the high bit or sign-corrupt the value.

**Fix:** Use `PTS_MOD = 0x2_0000_0000` (not `1 << 33`) and build/split 33-bit fields with multiplication and `Math.floor` division. Also normalize with a positive `mod33` helper because JS `%` keeps the sign of the dividend.

### Shared typical_step broke A/V cadence (matched Python fix)

**Symptom:** Interleaved video (3600-tick) and audio (1920-tick) with one global `typicalStep` made a video jump restore a 1920-tick step instead of 3600.

**Fix:** Keep one shared offset; store typical step and previous corrected timestamp per PID (same as `repair/python/tsfix.py`).

## rust

- **tsfix not byte-identical to Python:** Early Rust port used a single global typical step, applied PCR before PES in the same packet, hard-coded PTS/DTS prefix nibbles (0b0010/0b0011/0b0001), and skipped updating typical when `step == 0`. The Python reference keeps per-PID typical (last normal step ≤ 45000), falls back to `sorted(other_typicals)[len/2]` or 0, uses `offset = (offset + step - typ) % 2^33`, never updates typical on a jump, preserves original PTS/DTS prefix nibbles, and rewrites PES before PCR. Aligning with that made `cmp` against `repair/python/tsfix.py` pass on `clean.ts`, `jump_0p6s.ts`, and `jump_64s.ts`.
- **png test compile break:** `png.rs` unit test referenced a removed `crc32` binding (`let _ = crc32`), which caused `error[E0425]` under `cargo test --workspace`. Removed the dead line.
- **PNG carrier decode of Python frames:** Stored-block-only inflate could not read Python's Huffman zlib/gzip. Decode path now uses `miniz_oxide` inflate; encode still writes stored blocks (Python unpack accepts them).
