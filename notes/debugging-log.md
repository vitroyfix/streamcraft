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
