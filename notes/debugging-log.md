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

### ffmpeg 8 silently heals jumps ≳10 s on plain remux

**Symptom:** A 64 s TS jump remuxed with the README command (no `-copyts`) produced no long MP4 frame, so `fix_video` looked like a no-op success.

**Cause:** ffmpeg 8's mpegts demuxer applies `dts_delta_threshold` (~10 s) and corrects large discontinuities during demux unless timestamps are preserved with `-copyts`.

**Verification that actually proves the fix** (fixtures copied to `/tmp` from `fixtures/fixtures/out/`):
1. **~0.6 s jump** (`jump_0p6s.ts`): plain remux keeps a long packet (~51910 ticks); after `fix_video` every video packet duration is exactly **3600** ticks (25 fps).
2. **64 s jump** (`jump_64s.ts`): remux **with `-copyts`** shows the freeze (~5757910 ticks); `fix_video` (README remux, unchanged) yields all **3600**-tick packets.
