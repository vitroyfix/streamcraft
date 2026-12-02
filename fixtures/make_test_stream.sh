#!/usr/bin/env bash
# Generate short synthetic MPEG-TS fixtures with known timestamp damage.
# Output goes to fixtures/out/ (never commit that directory).
set -euo pipefail

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
OUT_DIR="${SCRIPT_DIR}/out"
TMP_DIR=$(mktemp -d)
trap 'rm -rf -- "$TMP_DIR"' EXIT

WIDTH=320
HEIGHT=240
FPS=25
DUR_A=1.5
DUR_B=1.5
DUR_CLEAN=3
JUMP_LARGE=64
JUMP_SMALL=0.6

need_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "error: required command not found: $1" >&2
    exit 1
  fi
}

need_cmd ffmpeg
need_cmd ffprobe

mkdir -p -- "$OUT_DIR"

add() {
  # floating-point a + b via awk (no bc)
  awk -v a="$1" -v b="$2" 'BEGIN { printf "%.6f", a + b }'
}

encode_segment() {
  # $1=outfile  $2=duration_seconds  $3=pts_offset_seconds (0 = none)
  local outfile="$1"
  local duration="$2"
  local offset="$3"
  local -a vargs=()
  local -a aargs=()

  if awk -v o="$offset" 'BEGIN { exit !(o > 0) }'; then
    vargs=(-vf "setpts=PTS+${offset}/TB")
    aargs=(-af "asetpts=PTS+${offset}/TB")
  fi

  ffmpeg -y -hide_banner -loglevel error \
    -f lavfi -i "testsrc=duration=${duration}:size=${WIDTH}x${HEIGHT}:rate=${FPS}" \
    -f lavfi -i "sine=frequency=440:duration=${duration}" \
    "${vargs[@]}" "${aargs[@]}" \
    -c:v libx264 -pix_fmt yuv420p -g "$FPS" -bf 0 \
    -c:a aac -ac 1 -ar 44100 \
    -muxdelay 0 -muxpreload 0 \
    -f mpegts "$outfile"
}

max_forward_gap() {
  # Print largest positive DTS step (seconds) on the first video stream.
  local file="$1"
  ffprobe -hide_banner -v error \
    -select_streams v:0 \
    -show_entries packet=dts_time \
    -of csv=p=0 \
    "$file" \
    | awk -F, '
        NR == 1 { prev = $1 + 0; next }
        {
          d = ($1 + 0) - prev
          if (d > max) max = d
          prev = $1 + 0
        }
        END { printf "%.6f\n", max + 0 }
      '
}

require_gap() {
  # $1=file $2=min_gap $3=max_gap $4=label
  local file="$1"
  local min_gap="$2"
  local max_gap="$3"
  local label="$4"
  local gap
  gap=$(max_forward_gap "$file")
  if ! awk -v g="$gap" -v lo="$min_gap" -v hi="$max_gap" \
      'BEGIN { exit !(g >= lo && g <= hi) }'; then
    echo "error: ${label}: expected DTS jump in [${min_gap}, ${max_gap}] s, got ${gap} s" >&2
    exit 1
  fi
  echo "  verified max DTS forward gap: ${gap} s"
}

echo "Generating synthetic MPEG-TS fixtures into ${OUT_DIR}"

# --- clean: continuous timeline, no intentional jump ---
encode_segment "${TMP_DIR}/clean.ts" "$DUR_CLEAN" 0
cp -f -- "${TMP_DIR}/clean.ts" "${OUT_DIR}/clean.ts"

# Shared first segment for damaged streams
encode_segment "${TMP_DIR}/part_a.ts" "$DUR_A" 0

# Large jump (~64 s): second segment PTS/DTS offset by DUR_A + JUMP_LARGE
# so the step from end of A to start of B is ~JUMP_LARGE (not JUMP_LARGE - DUR_A).
OFFSET_LARGE=$(add "$DUR_A" "$JUMP_LARGE")
encode_segment "${TMP_DIR}/part_b_large.ts" "$DUR_B" "$OFFSET_LARGE"
cat "${TMP_DIR}/part_a.ts" "${TMP_DIR}/part_b_large.ts" > "${OUT_DIR}/jump_64s.ts"

# Small jump just above 0.5 s (tsfix threshold = 45000 ticks = 0.5 s @ 90 kHz)
OFFSET_SMALL=$(add "$DUR_A" "$JUMP_SMALL")
encode_segment "${TMP_DIR}/part_b_small.ts" "$DUR_B" "$OFFSET_SMALL"
cat "${TMP_DIR}/part_a.ts" "${TMP_DIR}/part_b_small.ts" > "${OUT_DIR}/jump_0p6s.ts"

echo
echo "Damage map:"
echo "  ${OUT_DIR}/clean.ts"
echo "    damage: none (continuous DTS/PTS, ~${DUR_CLEAN}s lavfi testsrc+sine)"
require_gap "${OUT_DIR}/clean.ts" 0 0.2 "clean.ts"

echo "  ${OUT_DIR}/jump_64s.ts"
echo "    damage: one forward DTS/PTS jump of ~${JUMP_LARGE}s after ~${DUR_A}s"
require_gap "${OUT_DIR}/jump_64s.ts" 60 70 "jump_64s.ts"

echo "  ${OUT_DIR}/jump_0p6s.ts"
echo "    damage: one forward DTS/PTS jump of ~${JUMP_SMALL}s (just above 0.5s / 45000 ticks) after ~${DUR_A}s"
require_gap "${OUT_DIR}/jump_0p6s.ts" 0.51 1.0 "jump_0p6s.ts"

echo
echo "Done."
