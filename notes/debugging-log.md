# Debugging log

## encode (pack_png_ts)

### gzip header mtime made pack output non-deterministic

`gzip.compress(segment, compresslevel=9)` embeds the current Unix time in the gzip header (bytes 4–7). Packing the same MPEG-TS segment twice therefore produced different PNG/IDAT bytes, which would break byte-identical cross-language checks against TypeScript/Rust ports.

Fix: pass `mtime=0` so the gzip header is stable. Added `test_pack_is_byte_deterministic` to assert identical PNG bytes (and decoded frame pixels) across two packs of the same segment for every filter type.

### Unequal per-segment frame sizes broke multi-segment MP4 unpack

Packing two real segments (`jump_64s.ts` then `clean.ts`) and unpacking failed with `ValueError: bad carrier magic: b'SHJSIMTQ'`. Each segment chose its own auto width/height from its gzip payload size. ffmpeg then scaled later frames to the first frame's geometry when muxing the PNG sequence into MP4, corrupting the carrier pixels.

Fix: compute one shared width/height from the largest segment payload (`shared_frame_dimensions`) and encode every frame at that size with zero padding. Mux with `-fps_mode passthrough` / `-vsync passthrough` so frames are not dropped, duplicated, or scaled. Added `test_mp4_different_size_segments_roundtrip` covering 2+ unequal synthetic segments through a full MP4 round trip.
