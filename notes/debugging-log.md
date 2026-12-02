# Debugging log

## rust

- **tsfix not byte-identical to Python:** Early Rust port used a single global typical step, applied PCR before PES in the same packet, hard-coded PTS/DTS prefix nibbles (0b0010/0b0011/0b0001), and skipped updating typical when `step == 0`. The Python reference keeps per-PID typical (last normal step ≤ 45000), falls back to `sorted(other_typicals)[len/2]` or 0, uses `offset = (offset + step - typ) % 2^33`, never updates typical on a jump, preserves original PTS/DTS prefix nibbles, and rewrites PES before PCR. Aligning with that made `cmp` against `repair/python/tsfix.py` pass on `clean.ts`, `jump_0p6s.ts`, and `jump_64s.ts`.
- **png test compile break:** `png.rs` unit test referenced a removed `crc32` binding (`let _ = crc32`), which caused `error[E0425]` under `cargo test --workspace`. Removed the dead line.
- **PNG carrier decode of Python frames:** Stored-block-only inflate could not read Python's Huffman zlib/gzip. Decode path now uses `miniz_oxide` inflate; encode still writes stored blocks (Python unpack accepts them).
