/**
 * Streamstitch stream-utils: PNG carrier decoder and MPEG-TS timestamp repair.
 * Zero runtime deps. Works on Node 22.6+ and in browsers (DecompressionStream).
 */

const TS_PACKET_SIZE = 188;
/** 2^33 — must NOT use `1 << 33` in JS (shifts are mod 32). */
const PTS_MOD = 0x2_0000_0000;
const JUMP_THRESHOLD = 45_000; // 0.5 s at 90 kHz
/** Recent positive steps kept per PID; typical = median of this window. */
const RECENT_STEPS = 8;

const PNG_SIGNATURE = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
const MAGIC = new TextEncoder().encode("TIKTIKPX");
const HEADER_SIZE = 12; // magic (8) + length (4)
const BPP = 3; // 8-bit RGB

/** Stream IDs whose PES header has no PTS/DTS fields (ISO 13818-1). */
const NO_PTS_DTS_STREAM_IDS = new Set([
  0xbc, 0xbe, 0xbf, 0xf0, 0xf1, 0xf2, 0xf8, 0xff,
]);
/**
 * Only these PES stream IDs drive jump detection (ISO 13818-1 Table 2-22).
 * Other timestamped PES (e.g. 0xBD subtitles, 0xFD) still receive the offset.
 */
const VIDEO_STREAM_ID_MIN = 0xe0;
const VIDEO_STREAM_ID_MAX = 0xef;
const AUDIO_STREAM_ID_MIN = 0xc0;
const AUDIO_STREAM_ID_MAX = 0xdf;

/** True for MPEG video (0xE0-0xEF) and audio (0xC0-0xDF) stream IDs. */
function detectsJumps(streamId: number): boolean {
  return (
    (streamId >= VIDEO_STREAM_ID_MIN && streamId <= VIDEO_STREAM_ID_MAX) ||
    (streamId >= AUDIO_STREAM_ID_MIN && streamId <= AUDIO_STREAM_ID_MAX)
  );
}

// ---------------------------------------------------------------------------
// CRC-32 (PNG / ISO 3309), pure JS — no Node zlib dependency
// ---------------------------------------------------------------------------

const CRC_TABLE: Uint32Array = (() => {
  const table = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) {
      c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    }
    table[n] = c >>> 0;
  }
  return table;
})();

function crc32(data: Uint8Array, start = 0, end: number = data.length): number {
  let c = 0xffffffff;
  for (let i = start; i < end; i++) {
    c = CRC_TABLE[(c ^ data[i]!) & 0xff]! ^ (c >>> 8);
  }
  return (c ^ 0xffffffff) >>> 0;
}

// ---------------------------------------------------------------------------
// Byte helpers — arithmetic for values that can exceed 31 bits
// ---------------------------------------------------------------------------

function readU32BE(buf: Uint8Array, off: number): number {
  return (
    buf[off]! * 0x1000000 +
    buf[off + 1]! * 0x10000 +
    buf[off + 2]! * 0x100 +
    buf[off + 3]!
  );
}

function writeU32BE(buf: Uint8Array, off: number, value: number): void {
  buf[off] = (value / 0x1000000) & 0xff;
  buf[off + 1] = (value / 0x10000) & 0xff;
  buf[off + 2] = (value / 0x100) & 0xff;
  buf[off + 3] = value & 0xff;
}

/** Positive modulo into [0, PTS_MOD). JS `%` is signed. */
function mod33(n: number): number {
  const r = n % PTS_MOD;
  return r < 0 ? r + PTS_MOD : r;
}

function bytesEqual(a: Uint8Array, b: Uint8Array, aOff = 0): boolean {
  if (a.length - aOff < b.length) return false;
  for (let i = 0; i < b.length; i++) {
    if (a[aOff + i] !== b[i]) return false;
  }
  return true;
}

async function decompress(
  data: Uint8Array,
  format: CompressionFormat,
): Promise<Uint8Array> {
  const ds = new DecompressionStream(format);
  const stream = new Blob([data]).stream().pipeThrough(ds);
  const ab = await new Response(stream).arrayBuffer();
  return new Uint8Array(ab);
}

// ---------------------------------------------------------------------------
// PNG unfilter (types 0–4)
// ---------------------------------------------------------------------------

function paethPredictor(a: number, b: number, c: number): number {
  const p = a + b - c;
  const pa = Math.abs(p - a);
  const pb = Math.abs(p - b);
  const pc = Math.abs(p - c);
  if (pa <= pb && pa <= pc) return a;
  if (pb <= pc) return b;
  return c;
}

function unfilterRow(
  filterType: number,
  filt: Uint8Array,
  prev: Uint8Array,
  bpp: number = BPP,
): Uint8Array {
  const n = filt.length;
  const out = new Uint8Array(n);
  if (filterType === 0) {
    out.set(filt);
  } else if (filterType === 1) {
    // Sub
    for (let i = 0; i < n; i++) {
      const left = i >= bpp ? out[i - bpp]! : 0;
      out[i] = (filt[i]! + left) & 0xff;
    }
  } else if (filterType === 2) {
    // Up
    for (let i = 0; i < n; i++) {
      const up = prev.length > 0 ? prev[i]! : 0;
      out[i] = (filt[i]! + up) & 0xff;
    }
  } else if (filterType === 3) {
    // Average
    for (let i = 0; i < n; i++) {
      const left = i >= bpp ? out[i - bpp]! : 0;
      const up = prev.length > 0 ? prev[i]! : 0;
      out[i] = (filt[i]! + Math.floor((left + up) / 2)) & 0xff;
    }
  } else if (filterType === 4) {
    // Paeth
    for (let i = 0; i < n; i++) {
      const left = i >= bpp ? out[i - bpp]! : 0;
      const up = prev.length > 0 ? prev[i]! : 0;
      const upLeft = prev.length > 0 && i >= bpp ? prev[i - bpp]! : 0;
      out[i] = (filt[i]! + paethPredictor(left, up, upLeft)) & 0xff;
    }
  } else {
    throw new Error(`unsupported PNG filter type: ${filterType}`);
  }
  return out;
}

/**
 * Decode an 8-bit RGB non-interlaced PNG into raw pixels.
 * Concatenates all IDAT chunks, inflates via DecompressionStream("deflate"),
 * and unfilters types 0–4.
 */
export async function decodePng(
  data: Uint8Array,
): Promise<{ rgb: Uint8Array; width: number; height: number }> {
  if (!bytesEqual(data, PNG_SIGNATURE)) {
    throw new Error("missing PNG signature");
  }
  let pos = PNG_SIGNATURE.length;
  let width = -1;
  let height = -1;
  const idatParts: Uint8Array[] = [];
  let idatTotal = 0;

  while (pos + 12 <= data.length) {
    const length = readU32BE(data, pos);
    pos += 4;
    const typeStart = pos;
    const chunkType = data.subarray(pos, pos + 4);
    pos += 4;
    if (pos + length + 4 > data.length) {
      throw new Error("truncated PNG chunk");
    }
    const chunkData = data.subarray(pos, pos + length);
    pos += length;
    const crcExpected = readU32BE(data, pos);
    pos += 4;
    const crcActual = crc32(data, typeStart, typeStart + 4 + length);
    if (crcActual !== crcExpected) {
      throw new Error(`bad CRC for ${String.fromCharCode(...chunkType)}`);
    }

    const type = String.fromCharCode(
      chunkType[0]!,
      chunkType[1]!,
      chunkType[2]!,
      chunkType[3]!,
    );
    if (type === "IHDR") {
      if (length !== 13) throw new Error("invalid IHDR length");
      width = readU32BE(chunkData, 0);
      height = readU32BE(chunkData, 4);
      const bitDepth = chunkData[8]!;
      const colorType = chunkData[9]!;
      const compression = chunkData[10]!;
      const filtr = chunkData[11]!;
      const interlace = chunkData[12]!;
      if (
        bitDepth !== 8 ||
        colorType !== 2 ||
        compression !== 0 ||
        filtr !== 0 ||
        interlace !== 0
      ) {
        throw new Error(
          "only 8-bit RGB non-interlaced PNGs with standard filter/compression are supported",
        );
      }
    } else if (type === "IDAT") {
      idatParts.push(chunkData);
      idatTotal += chunkData.length;
    } else if (type === "IEND") {
      break;
    }
  }

  if (width < 0 || height < 0) throw new Error("PNG missing IHDR");
  if (idatTotal === 0) throw new Error("PNG missing IDAT");

  const idat = new Uint8Array(idatTotal);
  let o = 0;
  for (const part of idatParts) {
    idat.set(part, o);
    o += part.length;
  }

  const raw = await decompress(idat, "deflate");
  const stride = width * BPP;
  const expected = height * (1 + stride);
  if (raw.length !== expected) {
    throw new Error(`inflated size ${raw.length} != expected ${expected}`);
  }

  const rgb = new Uint8Array(height * stride);
  let prev = new Uint8Array(0);
  let offset = 0;
  for (let y = 0; y < height; y++) {
    const filterType = raw[offset]!;
    offset += 1;
    const filt = raw.subarray(offset, offset + stride);
    offset += stride;
    const row = unfilterRow(filterType, filt, prev);
    rgb.set(row, y * stride);
    prev = row;
  }
  return { rgb, width, height };
}

/**
 * Pull the gzipped MPEG-TS segment out of RGB frame pixels (TIKTIKPX carrier).
 */
export async function extractSegmentFromPixels(rgb: Uint8Array): Promise<Uint8Array> {
  if (rgb.length < HEADER_SIZE) {
    throw new Error("frame too small for carrier header");
  }
  if (!bytesEqual(rgb, MAGIC)) {
    throw new Error(
      `bad carrier magic: ${String.fromCharCode(...rgb.subarray(0, 8))}`,
    );
  }
  const length = readU32BE(rgb, 8);
  const end = HEADER_SIZE + length;
  if (end > rgb.length) {
    throw new Error(`payload length ${length} exceeds frame size ${rgb.length}`);
  }
  return decompress(rgb.subarray(HEADER_SIZE, end), "gzip");
}

/** Decode a carrier PNG frame and return the embedded MPEG-TS segment bytes. */
export async function pngToSegment(pngData: Uint8Array): Promise<Uint8Array> {
  const { rgb } = await decodePng(pngData);
  return extractSegmentFromPixels(rgb);
}

// ---------------------------------------------------------------------------
// MPEG-TS timestamp repair (tsfix)
// ---------------------------------------------------------------------------

function readPts(buf: Uint8Array, off: number): number {
  const b0 = buf[off]!;
  const b1 = buf[off + 1]!;
  const b2 = buf[off + 2]!;
  const b3 = buf[off + 3]!;
  const b4 = buf[off + 4]!;
  // Arithmetic — `<< 29` would truncate through ToInt32.
  return (
    (b0 & 0x0e) * 0x20000000 +
    b1 * 0x400000 +
    (b2 & 0xfe) * 0x4000 +
    b3 * 0x80 +
    ((b4 & 0xfe) >> 1)
  );
}

function writePts(buf: Uint8Array, off: number, ts: number, prefix: number): void {
  ts = mod33(ts);
  // High 3 bits of 33-bit ts live in byte0; use division, not >> 30 on a float path.
  const hi = Math.floor(ts / 0x40000000); // bits 32..30
  const mid = Math.floor(ts / 0x400000) % 0x100; // bits 29..22
  const lo15 = Math.floor(ts / 0x8000) % 0x80; // bits 21..15
  const mid7 = Math.floor(ts / 0x80) % 0x100; // bits 14..7
  const lo7 = ts % 0x80; // bits 6..0
  buf[off] = ((prefix & 0xf) << 4) | ((hi & 0x7) << 1) | 0x01;
  buf[off + 1] = mid & 0xff;
  buf[off + 2] = ((lo15 & 0x7f) << 1) | 0x01;
  buf[off + 3] = mid7 & 0xff;
  buf[off + 4] = ((lo7 & 0x7f) << 1) | 0x01;
}

function readPcrBase(buf: Uint8Array, off: number): number {
  return (
    buf[off]! * 0x2000000 +
    buf[off + 1]! * 0x20000 +
    buf[off + 2]! * 0x200 +
    buf[off + 3]! * 2 +
    (buf[off + 4]! >> 7)
  );
}

function writePcrBase(buf: Uint8Array, off: number, pcrBase: number): void {
  pcrBase = mod33(pcrBase);
  const reserved = (buf[off + 4]! >> 1) & 0x3f;
  const extHi = buf[off + 4]! & 0x01;
  buf[off] = Math.floor(pcrBase / 0x2000000) & 0xff;
  buf[off + 1] = Math.floor(pcrBase / 0x20000) & 0xff;
  buf[off + 2] = Math.floor(pcrBase / 0x200) & 0xff;
  buf[off + 3] = Math.floor(pcrBase / 2) & 0xff;
  buf[off + 4] = ((pcrBase & 0x01) << 7) | (reserved << 1) | extHi;
}

function payloadOffset(buf: Uint8Array, base: number): number | null {
  const afc = (buf[base + 3]! >> 4) & 0x03;
  if (afc === 0 || afc === 2) return null;
  if (afc === 1) return base + 4;
  const adaptLen = buf[base + 4]!;
  return base + 5 + adaptLen;
}

function pcrOffset(buf: Uint8Array, base: number): number | null {
  const afc = (buf[base + 3]! >> 4) & 0x03;
  if (afc !== 2 && afc !== 3) return null;
  const adaptLen = buf[base + 4]!;
  // Need flags byte + 6 PCR bytes (adaptation_field_length >= 7).
  if (adaptLen < 7) return null;
  const flags = buf[base + 5]!;
  if ((flags & 0x10) === 0) return null;
  return base + 6;
}

interface PesTimestamps {
  pts: number | null;
  dts: number | null;
  ptsOff: number | null;
  dtsOff: number | null;
  timeline: number;
}

function parsePesTimestamps(
  buf: Uint8Array,
  pesOff: number,
  limit: number,
): PesTimestamps | null {
  if (pesOff + 9 > limit) return null;
  if (buf[pesOff] !== 0x00 || buf[pesOff + 1] !== 0x00 || buf[pesOff + 2] !== 0x01) {
    return null;
  }
  const streamId = buf[pesOff + 3]!;
  if (NO_PTS_DTS_STREAM_IDS.has(streamId)) return null;
  const flags = buf[pesOff + 7]!;
  const ptsDtsFlags = (flags >> 6) & 0x03;
  const hdrLen = buf[pesOff + 8]!;
  const dataStart = pesOff + 9;
  if (dataStart + hdrLen > limit) return null;

  let pts: number | null = null;
  let dts: number | null = null;
  let ptsOff: number | null = null;
  let dtsOff: number | null = null;

  if (ptsDtsFlags === 0x02) {
    if (hdrLen < 5) return null;
    ptsOff = dataStart;
    pts = readPts(buf, ptsOff);
  } else if (ptsDtsFlags === 0x03) {
    if (hdrLen < 10) return null;
    ptsOff = dataStart;
    dtsOff = dataStart + 5;
    pts = readPts(buf, ptsOff);
    dts = readPts(buf, dtsOff);
  } else {
    return null;
  }

  const timeline = dts !== null ? dts : pts;
  if (timeline === null) return null;
  return { pts, dts, ptsOff, dtsOff, timeline };
}

/** Median = sorted(values)[floor(len/2)] (matches Python reference). */
function median(values: number[]): number {
  const ordered = [...values].sort((a, b) => a - b);
  return ordered[Math.floor(ordered.length / 2)]!;
}

/**
 * Median of pid's recent normal steps; else median of other PIDs' medians;
 * else 0.
 */
function typicalFor(
  pid: number,
  recentSteps: Map<number, number[]>,
): number {
  const samples = recentSteps.get(pid);
  if (samples !== undefined && samples.length > 0) {
    return median(samples);
  }
  const others: number[] = [];
  for (const v of recentSteps.values()) {
    if (v.length > 0) others.push(median(v));
  }
  if (others.length === 0) return 0;
  return median(others);
}

/** Signed step on the 33-bit timeline in (-2^32, 2^32]. */
function signedDelta(prev: number, curr: number): number {
  const raw = mod33(curr - prev);
  if (raw > PTS_MOD / 2) return raw - PTS_MOD;
  return raw;
}

/**
 * Jump iff signed_step > typical + JUMP_THRESHOLD (forward splice) or
 * signed_step < -JUMP_THRESHOLD (large backward). Before this PID has
 * samples, compare against other PIDs' medians; on a cold start only a
 * large backward step is a jump.
 */
function isJump(
  stepSigned: number,
  pid: number,
  recentSteps: Map<number, number[]>,
): boolean {
  const samples = recentSteps.get(pid);
  if (samples !== undefined && samples.length > 0) {
    const typ = median(samples);
    return stepSigned > typ + JUMP_THRESHOLD || stepSigned < -JUMP_THRESHOLD;
  }
  const others: number[] = [];
  for (const v of recentSteps.values()) {
    if (v.length > 0) others.push(median(v));
  }
  if (others.length > 0) {
    const typ = median(others);
    return stepSigned > typ + JUMP_THRESHOLD || stepSigned < -JUMP_THRESHOLD;
  }
  return stepSigned < -JUMP_THRESHOLD;
}

function pushRecent(recentSteps: Map<number, number[]>, pid: number, step: number): void {
  let bucket = recentSteps.get(pid);
  if (bucket === undefined) {
    bucket = [];
    recentSteps.set(pid, bucket);
  }
  bucket.push(step);
  if (bucket.length > RECENT_STEPS) bucket.shift();
}

/**
 * Remove large timestamp jumps from an MPEG-TS byte string.
 *
 * Walks 188-byte packets. At each PES start, reads DTS (or PTS if no DTS).
 * Maintains one shared offset across PIDs. Per PID, typical is the median of
 * the last few positive normal steps. A step on PID X is a jump only if
 * step > typical[X] + 45000 or step < -45000 (with fallback before samples
 * exist); then (unsigned_step - typical) is added to the shared offset.
 * Only video (0xE0-0xEF) and audio (0xC0-0xDF) PES drive jump detection.
 * Subtracts the offset from every PTS, DTS, and PCR base, modulo 2^33.
 * PES is processed before PCR in the same packet. PTS/DTS prefix nibbles
 * are preserved.
 */
export function fixTimestamps(data: Uint8Array): Uint8Array {
  if (data.length < TS_PACKET_SIZE) {
    return new Uint8Array(data);
  }

  const buf = new Uint8Array(data);
  const n = data.length - (data.length % TS_PACKET_SIZE);

  let offset = 0;
  // Per-PID recent positive normal steps; offset stays shared across PIDs.
  const recentSteps = new Map<number, number[]>();
  // Last *corrected* timeline timestamp per PID.
  const prevOut = new Map<number, number>();

  for (let base = 0; base < n; base += TS_PACKET_SIZE) {
    if (buf[base] !== 0x47) continue;

    const pid = ((buf[base + 1]! & 0x1f) << 8) | buf[base + 2]!;
    const pusi = (buf[base + 1]! >> 6) & 0x01;
    const packetEnd = base + TS_PACKET_SIZE;

    // PES before PCR so a jump packet's PCR already sees the new offset.
    if (pusi) {
      const payload = payloadOffset(buf, base);
      if (payload !== null && payload < packetEnd) {
        const parsed = parsePesTimestamps(buf, payload, packetEnd);
        if (parsed !== null) {
          const { pts, dts, ptsOff, dtsOff, timeline } = parsed;
          let corrected = mod33(timeline - offset);
          if (detectsJumps(buf[payload + 3]!)) {
            const prev = prevOut.get(pid);
            if (prev !== undefined) {
              const step = mod33(corrected - prev);
              const stepSigned = signedDelta(prev, corrected);
              if (isJump(stepSigned, pid, recentSteps)) {
                const typ = typicalFor(pid, recentSteps);
                offset = mod33(offset + step - typ);
                corrected = mod33(timeline - offset);
                // Do not update recent_steps on a jump.
              } else if (stepSigned > 0) {
                pushRecent(recentSteps, pid, stepSigned);
              }
            }
            prevOut.set(pid, corrected);
          }

          if (pts !== null && ptsOff !== null) {
            writePts(buf, ptsOff, mod33(pts - offset), (buf[ptsOff]! >> 4) & 0xf);
          }
          if (dts !== null && dtsOff !== null) {
            writePts(buf, dtsOff, mod33(dts - offset), (buf[dtsOff]! >> 4) & 0xf);
          }
        }
      }
    }

    const pOff = pcrOffset(buf, base);
    if (pOff !== null && pOff + 6 <= packetEnd) {
      const pcrBase = readPcrBase(buf, pOff);
      writePcrBase(buf, pOff, mod33(pcrBase - offset));
    }
  }

  return buf;
}

export {
  TS_PACKET_SIZE,
  PTS_MOD,
  JUMP_THRESHOLD,
  MAGIC,
  HEADER_SIZE,
  BPP,
  PNG_SIGNATURE,
  writeU32BE,
  readU32BE,
  mod33,
  crc32,
};
