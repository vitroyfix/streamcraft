# Contributing to Streamstitch

These are the rules for every change to this repository: code, tests, docs, and CI. A pull request that breaks one of them will be asked to change before it is merged.

## 1. Definition of done

- A tool is done only when it runs and its tests pass.
- Tick its box in the README roadmap in the same commit that makes it pass, never before.
- Never describe an unbuilt or untested tool as working, in the README, in commit messages, or in pull requests.

## 2. Tests are the contract

- Every tool needs a test on synthetic data with known damage.
- **Round trip:** pack then unpack must return byte-identical output.
- **Cross-language:** TypeScript and Rust output must equal the Python reference output byte for byte (`tests/make_cross_fixtures.py`, `tests/test_cross.py`).
- **Measure the output.** Check a fix by measuring the output file with the `inspect/` tools (timeline tables, `stts` durations, round-trip bytes), not by reasoning about the input. If a change fixes nothing in the output, the theory behind it was wrong.
- Run the full suite before opening a pull request:

  ```sh
  make fixtures
  make test
  ```

## 3. Python (reference implementation)

- Python 3.10+, **standard library only**. No third-party packages.
- Every script is a command-line tool built with `argparse`.
- No hardcoded paths. Small functions, named constants.
- Do not add `__init__.py` to `inspect/`: a package named `inspect` would shadow the standard-library module.

## 4. TypeScript (`packages/stream-utils`)

- `strict` mode, **no runtime dependencies**.
- Pure functions. No extension or DOM-only APIs beyond `Blob` and `DecompressionStream`.
- 33-bit timestamps (PTS, DTS, PCR base) use arithmetic, never 32-bit bit-shifts.
- Must run on Node.js 22.6+ and in browsers.

## 5. Rust (`crates/`)

- `stream-core` stays pure: parsing, repair, and the PNG carrier codec, with no I/O side effects.
- `stream-wasm` is a thin wrapper around `stream-core` and holds no logic of its own.
- Before adding a dependency, check its license is compatible with MIT.

## 6. Media and timestamp rules

These encode lessons already learned. Do not change them without measured evidence.

- Decode PNG carrier frames exactly: concatenate IDAT chunks, inflate with zlib, unfilter types 0–4 with our own code. **Never decode through a browser canvas**: colour management can change pixel values.
- `tsfix` subtracts its offset from every PTS, DTS, and PCR base, wrapping modulo 2³³.
- Remux with stream copy only:

  ```sh
  ffmpeg -f mpegts -i in.ts -c copy -bsf:a aac_adtstoasc \
         -avoid_negative_ts make_zero -movflags +faststart out.mp4
  ```

- Do not use these ffmpeg options:

  | Option | Why |
  |--------|-----|
  | `-dts_delta_threshold` | Unreliable for this kind of damage |
  | `-fflags +genpts+igndts` | Breaks B-frame order |
  | `aresample=async=1` with a large start offset | Pads silence from zero and hangs |

## 7. Fixing bugs

- Preserve the existing logic. Change only what the bug requires.
- Add a test that fails before the fix and passes after it.
- Record every non-trivial bug in `notes/debugging-log.md`: the symptom, the cause, the fix, and how the output was measured.

## 8. Repository rules

- **Never commit media**: no `.mp4`, `.mov`, `.mkv`, `.png`, or recordings, and nothing under `fixtures/out/`.
- **Synthetic fixtures only.** No third-party recordings in the repository.
- `.gitignore` must **not** ignore `*.ts`: TypeScript sources share that extension with MPEG-TS files.
- No secrets, tokens, API keys, or personal paths in committed files.
- Commits list human authors only: no auto-generated `Co-Authored-By` trailers or "Generated with" lines in commits or pull requests.

## 9. Commits and pull requests

- One logical change per commit, with a message that says what changed (for example `docs: …`, `tsfix: …`, `stream-core: …`).
- Keep pull requests focused. Say which tests you ran and what output you measured.
- CI (`.github/workflows/ci.yml`) must pass before merge.

## 10. License

By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE).
