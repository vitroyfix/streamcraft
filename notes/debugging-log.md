# Debugging log

## typescript (packages/stream-utils)

### JS bitwise shifts truncate 33-bit PTS/PCR

**Symptom / risk:** MPEG-TS PTS and PCR base are 33-bit. In JavaScript, `<<` / `>>` go through ToInt32, so `1 << 33 === 2` and assembling a PTS with `<< 29` can lose the high bit or sign-corrupt the value.

**Fix:** Use `PTS_MOD = 0x2_0000_0000` (not `1 << 33`) and build/split 33-bit fields with multiplication and `Math.floor` division. Also normalize with a positive `mod33` helper because JS `%` keeps the sign of the dividend.

### Shared typical_step broke A/V cadence (matched Python fix)

**Symptom:** Interleaved video (3600-tick) and audio (1920-tick) with one global `typicalStep` made a video jump restore a 1920-tick step instead of 3600.

**Fix:** Keep one shared offset; store typical step and previous corrected timestamp per PID (same as `repair/python/tsfix.py`).
