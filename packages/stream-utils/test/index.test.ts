/**
 * Synthetic-byte tests for @streamstitch/stream-utils.
 * Builds PNG and MPEG-TS fixtures in-process (no media files on disk).
 */
import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  BPP,
  HEADER_SIZE,
  JUMP_THRESHOLD,
  MAGIC,
  PNG_SIGNATURE,
  PTS_MOD,
  TS_PACKET_SIZE,
  crc32,
  decodePng,
  extractSegmentFromPixels,
  fixTimestamps,
  pngToSegment,
  writeU32BE,
} from "../src/index.ts";

const JUMP_TICKS = 64 * 90_000;

// ---------------------------------------------------------------------------
// Minimal PNG encoder for fixtures (filter + CompressionStream + CRC)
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

function filterRow(
  filterType: number,
  raw: Uint8Array,
  prev: Uint8Array,
  bpp = BPP,
): Uint8Array {
  const n = raw.length;
  const out = new Uint8Array(n);
  if (filterType === 0) {
    out.set(raw);
  } else if (filterType === 1) {
    for (let i = 0; i < n; i++) {
      const left = i >= bpp ? raw[i - bpp]! : 0;
      out[i] = (raw[i]! - left) & 0xff;
    }
  } else if (filterType === 2) {
    for (let i = 0; i < n; i++) {
      const up = prev.length > 0 ? prev[i]! : 0;
      out[i] = (raw[i]! - up) & 0xff;
    }
  } else if (filterType === 3) {
    for (let i = 0; i < n; i++) {
      const left = i >= bpp ? raw[i - bpp]! : 0;
      const up = prev.length > 0 ? prev[i]! : 0;
      out[i] = (raw[i]! - Math.floor((left + up) / 2)) & 0xff;
    }
  } else if (filterType === 4) {
    for (let i = 0; i < n; i++) {
      const left = i >= bpp ? raw[i - bpp]! : 0;
      const up = prev.length > 0 ? prev[i]! : 0;
      const upLeft = prev.length > 0 && i >= bpp ? prev[i - bpp]! : 0;
      out[i] = (raw[i]! - paethPredictor(left, up, upLeft)) & 0xff;
    }
  } else {
    throw new Error(`bad filter ${filterType}`);
  }
  return out;
}

async function compress(
  data: Uint8Array,
  format: CompressionFormat,
): Promise<Uint8Array> {
  const cs = new CompressionStream(format);
  const stream = new Blob([data]).stream().pipeThrough(cs);
  return new Uint8Array(await new Response(stream).arrayBuffer());
}

function pngChunk(type: string, data: Uint8Array): Uint8Array {
  const typeBytes = new TextEncoder().encode(type);
  const chunk = new Uint8Array(4 + 4 + data.length + 4);
  writeU32BE(chunk, 0, data.length);
  chunk.set(typeBytes, 4);
  chunk.set(data, 8);
  const crcInput = new Uint8Array(4 + data.length);
  crcInput.set(typeBytes, 0);
  crcInput.set(data, 4);
  writeU32BE(chunk, 8 + data.length, crc32(crcInput));
  return chunk;
}

async function encodePng(
  rgb: Uint8Array,
  width: number,
  height: number,
  filterType: number,
): Promise<Uint8Array> {
  const stride = width * BPP;
  const filtered = new Uint8Array(height * (1 + stride));
  let prev = new Uint8Array(0);
  let o = 0;
  for (let y = 0; y < height; y++) {
    const row = rgb.subarray(y * stride, (y + 1) * stride);
    filtered[o++] = filterType;
    const f = filterRow(filterType, row, prev);
    filtered.set(f, o);
    o += stride;
    prev = row;
  }
  const compressed = await compress(filtered, "deflate");
  const ihdr = new Uint8Array(13);
  writeU32BE(ihdr, 0, width);
  writeU32BE(ihdr, 4, height);
  ihdr[8] = 8;
  ihdr[9] = 2;
  ihdr[10] = 0;
  ihdr[11] = 0;
  ihdr[12] = 0;
  const sig = PNG_SIGNATURE;
  const c1 = pngChunk("IHDR", ihdr);
  const c2 = pngChunk("IDAT", compressed);
  const c3 = pngChunk("IEND", new Uint8Array(0));
  const out = new Uint8Array(sig.length + c1.length + c2.length + c3.length);
  let p = 0;
  out.set(sig, p);
  p += sig.length;
  out.set(c1, p);
  p += c1.length;
  out.set(c2, p);
  p += c2.length;
  out.set(c3, p);
  return out;
}

async function buildCarrierPng(
  segment: Uint8Array,
  filterType: number,
  width?: number,
  height?: number,
): Promise<{ png: Uint8Array; segment: Uint8Array }> {
  const blob = await compress(segment, "gzip");
  const header = new Uint8Array(HEADER_SIZE);
  header.set(MAGIC, 0);
  writeU32BE(header, 8, blob.length);
  const payload = new Uint8Array(HEADER_SIZE + blob.length);
  payload.set(header, 0);
  payload.set(blob, HEADER_SIZE);

  let w = width ?? Math.max(1, Math.ceil(Math.sqrt(payload.length / BPP)));
  let h = height ?? Math.max(1, Math.ceil(payload.length / (w * BPP)));
  while (w * h * BPP < payload.length) {
    h += 1;
  }
  const rgb = new Uint8Array(w * h * BPP);
  rgb.set(payload, 0);
  const png = await encodePng(rgb, w, h, filterType);
  return { png, segment };
}

// ---------------------------------------------------------------------------
// Synthetic MPEG-TS packet builders
// ---------------------------------------------------------------------------

function writePtsBytes(ts: number, prefix: number): Uint8Array {
  ts = ((ts % PTS_MOD) + PTS_MOD) % PTS_MOD;
  const hi = Math.floor(ts / 0x40000000) & 0x7;
  const b1 = Math.floor(ts / 0x400000) % 0x100;
  const lo15 = Math.floor(ts / 0x8000) % 0x80;
  const b3 = Math.floor(ts / 0x80) % 0x100;
  const lo7 = ts % 0x80;
  return Uint8Array.of(
    ((prefix & 0xf) << 4) | (hi << 1) | 0x01,
    b1,
    (lo15 << 1) | 0x01,
    b3,
    (lo7 << 1) | 0x01,
  );
}

function writePcrBytes(pcrBase: number, pcrExt = 0): Uint8Array {
  pcrBase = ((pcrBase % PTS_MOD) + PTS_MOD) % PTS_MOD;
  pcrExt &= 0x1ff;
  return Uint8Array.of(
    Math.floor(pcrBase / 0x2000000) & 0xff,
    Math.floor(pcrBase / 0x20000) & 0xff,
    Math.floor(pcrBase / 0x200) & 0xff,
    Math.floor(pcrBase / 2) & 0xff,
    ((pcrBase & 0x01) << 7) | 0x7e | ((pcrExt >> 8) & 0x01),
    pcrExt & 0xff,
  );
}

function makePesPacket(opts: {
  pid: number;
  continuity: number;
  pts?: number;
  dts?: number;
  pcrBase?: number;
  streamId?: number;
}): Uint8Array {
  const { pid, continuity } = opts;
  const streamId = opts.streamId ?? 0xe0;
  const packet = new Uint8Array(TS_PACKET_SIZE);
  packet[0] = 0x47;
  packet[1] = (1 << 6) | ((pid >> 8) & 0x1f);
  packet[2] = pid & 0xff;

  const pesParts: Uint8Array[] = [];
  pesParts.push(Uint8Array.of(0x00, 0x00, 0x01, streamId, 0x00, 0x00, 0x80));
  if (opts.pts !== undefined && opts.dts !== undefined) {
    pesParts.push(Uint8Array.of(0xc0, 10));
    pesParts.push(writePtsBytes(opts.pts, 0x3));
    pesParts.push(writePtsBytes(opts.dts, 0x1));
  } else if (opts.pts !== undefined) {
    pesParts.push(Uint8Array.of(0x80, 5));
    pesParts.push(writePtsBytes(opts.pts, 0x2));
  } else {
    pesParts.push(Uint8Array.of(0x00, 0));
  }
  pesParts.push(new Uint8Array(8)); // pad payload

  let pesLen = 0;
  for (const p of pesParts) pesLen += p.length;
  const pes = new Uint8Array(pesLen);
  let po = 0;
  for (const p of pesParts) {
    pes.set(p, po);
    po += p.length;
  }
  const pesPacketLen = pes.length - 6;
  pes[4] = (pesPacketLen >> 8) & 0xff;
  pes[5] = pesPacketLen & 0xff;

  if (opts.pcrBase !== undefined) {
    const adaptBody = new Uint8Array(1 + 6);
    adaptBody[0] = 0x10;
    adaptBody.set(writePcrBytes(opts.pcrBase), 1);
    const header = 4;
    const room = TS_PACKET_SIZE - header - 1 - adaptBody.length - pes.length;
    if (room < 0) throw new Error("PES too large");
    const stuffing = new Uint8Array(room).fill(0xff);
    const adaptField = new Uint8Array(1 + adaptBody.length + room);
    adaptField[0] = adaptBody.length + room;
    adaptField.set(adaptBody, 1);
    adaptField.set(stuffing, 1 + adaptBody.length);
    packet[3] = 0x30 | (continuity & 0x0f);
    packet.set(adaptField, 4);
    packet.set(pes, 4 + adaptField.length);
  } else {
    const leftover = TS_PACKET_SIZE - 4 - pes.length;
    if (leftover === 0) {
      packet[3] = 0x10 | (continuity & 0x0f);
      packet.set(pes, 4);
    } else if (leftover === 1) {
      packet[3] = 0x30 | (continuity & 0x0f);
      packet[4] = 0;
      packet.set(pes, 5);
    } else {
      packet[3] = 0x30 | (continuity & 0x0f);
      const stuff = leftover - 1;
      packet[4] = stuff;
      if (stuff > 0) {
        packet[5] = 0x00;
        for (let j = 6; j < 5 + stuff; j++) packet[j] = 0xff;
      }
      packet.set(pes, 5 + stuff);
    }
  }
  return packet;
}

function readTimeline(data: Uint8Array): Array<{ pid: number; ts: number }> {
  const out: Array<{ pid: number; ts: number }> = [];
  const n = data.length - (data.length % TS_PACKET_SIZE);
  for (let base = 0; base < n; base += TS_PACKET_SIZE) {
    if (data[base] !== 0x47) continue;
    const pid = ((data[base + 1]! & 0x1f) << 8) | data[base + 2]!;
    const pusi = (data[base + 1]! >> 6) & 0x01;
    if (!pusi) continue;
    const afc = (data[base + 3]! >> 4) & 0x03;
    if ((afc & 1) === 0) continue;
    const payload =
      afc === 1 ? base + 4 : base + 5 + data[base + 4]!;
    if (payload + 9 > base + TS_PACKET_SIZE) continue;
    if (
      data[payload] !== 0x00 ||
      data[payload + 1] !== 0x00 ||
      data[payload + 2] !== 0x01
    ) {
      continue;
    }
    const flags = data[payload + 7]!;
    const ptsDtsFlags = (flags >> 6) & 0x03;
    const dataStart = payload + 9;
    let timeline: number | null = null;
    if (ptsDtsFlags === 0x02) {
      timeline = readPtsLocal(data, dataStart);
    } else if (ptsDtsFlags === 0x03) {
      timeline = readPtsLocal(data, dataStart + 5); // DTS
    }
    if (timeline !== null) out.push({ pid, ts: timeline });
  }
  return out;
}

function readPtsLocal(buf: Uint8Array, off: number): number {
  const b0 = buf[off]!;
  const b1 = buf[off + 1]!;
  const b2 = buf[off + 2]!;
  const b3 = buf[off + 3]!;
  const b4 = buf[off + 4]!;
  return (
    (b0 & 0x0e) * 0x20000000 +
    b1 * 0x400000 +
    (b2 & 0xfe) * 0x4000 +
    b3 * 0x80 +
    ((b4 & 0xfe) >> 1)
  );
}

function mod33(n: number): number {
  const r = n % PTS_MOD;
  return r < 0 ? r + PTS_MOD : r;
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe("PNG carrier decoder", () => {
  it("round-trips a segment through filter type 0", async () => {
    const segment = new TextEncoder().encode("mpeg-ts-segment-bytes-0123456789");
    const { png } = await buildCarrierPng(segment, 0);
    const out = await pngToSegment(png);
    assert.deepEqual(out, segment);
  });

  for (const filterType of [0, 1, 2, 3, 4] as const) {
    it(`unfilters type ${filterType} and recovers payload`, async () => {
      const segment = Uint8Array.from(
        { length: 64 },
        (_, i) => (i * 17 + filterType * 3) & 0xff,
      );
      const { png } = await buildCarrierPng(segment, filterType, 8, 8);
      const { rgb, width, height } = await decodePng(png);
      assert.equal(width, 8);
      assert.equal(height, 8);
      assert.equal(rgb.length, 8 * 8 * BPP);
      const recovered = await extractSegmentFromPixels(rgb);
      assert.deepEqual(recovered, segment);
    });
  }

  it("concatenates multiple IDAT chunks", async () => {
    // Build a normal PNG then split IDAT into two chunks manually.
    const segment = new TextEncoder().encode("split-idat-payload");
    const { png } = await buildCarrierPng(segment, 0, 16, 4);
    // Re-parse and re-emit with two IDAT chunks.
    assert.ok(bytesStartsWith(png, PNG_SIGNATURE));
    let pos = PNG_SIGNATURE.length;
    const parts: Uint8Array[] = [PNG_SIGNATURE];
    let idat: Uint8Array | null = null;
    while (pos + 12 <= png.length) {
      const length = readU32(png, pos);
      const type = String.fromCharCode(
        png[pos + 4]!,
        png[pos + 5]!,
        png[pos + 6]!,
        png[pos + 7]!,
      );
      const data = png.subarray(pos + 8, pos + 8 + length);
      const whole = png.subarray(pos, pos + 12 + length);
      pos += 12 + length;
      if (type === "IDAT") {
        idat = new Uint8Array(data);
      } else if (type === "IEND") {
        assert.ok(idat);
        const mid = Math.floor(idat!.length / 2);
        parts.push(pngChunk("IDAT", idat!.subarray(0, mid)));
        parts.push(pngChunk("IDAT", idat!.subarray(mid)));
        parts.push(whole);
        break;
      } else {
        parts.push(whole);
      }
    }
    let total = 0;
    for (const p of parts) total += p.length;
    const split = new Uint8Array(total);
    let o = 0;
    for (const p of parts) {
      split.set(p, o);
      o += p.length;
    }
    const out = await pngToSegment(split);
    assert.deepEqual(out, segment);
  });

  it("rejects bad magic", async () => {
    const rgb = new Uint8Array(HEADER_SIZE + 4);
    rgb.set(new TextEncoder().encode("BADMAGIC"), 0);
    await assert.rejects(() => extractSegmentFromPixels(rgb), /bad carrier magic/);
  });
});

describe("fixTimestamps (tsfix)", () => {
  it("removes a single 64 s PTS-only jump", () => {
    const pid = 0x100;
    const step = 3600;
    const stamps = Array.from({ length: 5 }, (_, i) => 10_000 + i * step).map(
      (s, i) => (i < 3 ? s : s + JUMP_TICKS),
    );
    const packets = stamps.map((pts, i) =>
      makePesPacket({ pid, continuity: i, pts, pcrBase: pts }),
    );
    const raw = concat(packets);
    assert.equal(raw.length, 5 * TS_PACKET_SIZE);

    const fixed = fixTimestamps(raw);
    assert.equal(fixed.length, raw.length);

    const timelines = readTimeline(fixed);
    assert.equal(timelines.length, 5);
    for (let i = 1; i < 5; i++) {
      const delta = mod33(timelines[i]!.ts - timelines[i - 1]!.ts);
      assert.ok(delta <= JUMP_THRESHOLD, `step[${i}]=${delta}`);
      assert.ok(Math.abs(delta - step) <= 1);
    }
  });

  it("removes a jump when DTS is present", () => {
    const pid = 0x101;
    const step = 3000;
    const baseTs = 50_000;
    const packets = [];
    for (let i = 0; i < 6; i++) {
      let dts = baseTs + i * step;
      if (i >= 3) dts += JUMP_TICKS;
      packets.push(
        makePesPacket({
          pid,
          continuity: i,
          pts: dts + 6000,
          dts,
          pcrBase: dts,
        }),
      );
    }
    const fixed = fixTimestamps(concat(packets));
    const timelines = readTimeline(fixed);
    for (let i = 1; i < timelines.length; i++) {
      const delta = mod33(timelines[i]!.ts - timelines[i - 1]!.ts);
      assert.ok(delta <= JUMP_THRESHOLD);
      assert.equal(delta, step);
    }
  });

  it("shares one offset across PIDs", () => {
    const vpid = 0x100;
    const apid = 0x101;
    const vstep = 3600;
    const astep = 1920;
    const packets: Uint8Array[] = [];
    const cc: Record<number, number> = { [vpid]: 0, [apid]: 0 };

    const add = (pid: number, pts: number, streamId: number) => {
      packets.push(
        makePesPacket({
          pid,
          continuity: cc[pid]!,
          pts,
          pcrBase: pid === vpid ? pts : undefined,
          streamId,
        }),
      );
      cc[pid] = (cc[pid]! + 1) & 0x0f;
    };

    add(vpid, 10000, 0xe0);
    add(apid, 10000, 0xc0);
    add(vpid, 10000 + vstep, 0xe0);
    add(apid, 10000 + astep, 0xc0);
    add(vpid, 10000 + 2 * vstep + JUMP_TICKS, 0xe0);
    add(apid, 10000 + 2 * astep + JUMP_TICKS, 0xc0);
    add(vpid, 10000 + 3 * vstep + JUMP_TICKS, 0xe0);
    add(apid, 10000 + 3 * astep + JUMP_TICKS, 0xc0);

    const fixed = fixTimestamps(concat(packets));
    const timelines = readTimeline(fixed);
    const byPid = new Map<number, number[]>();
    for (const { pid, ts } of timelines) {
      const arr = byPid.get(pid) ?? [];
      arr.push(ts);
      byPid.set(pid, arr);
    }
    for (const [pid, step] of [
      [vpid, vstep],
      [apid, astep],
    ] as const) {
      const series = byPid.get(pid)!;
      for (let i = 1; i < series.length; i++) {
        const delta = mod33(series[i]! - series[i - 1]!);
        assert.ok(delta <= JUMP_THRESHOLD, `pid=${pid.toString(16)} i=${i} delta=${delta}`);
        assert.equal(delta, step);
      }
    }
  });

  it("falls back to median of other PIDs' typical steps", () => {
    // PID A/B establish normal steps; PID C jumps before it has its own typical.
    // typ = sorted([3600, 1920])[floor(2/2)] = 3600
    const a = 0x100;
    const b = 0x101;
    const c = 0x102;
    const packets: Uint8Array[] = [];
    const cc: Record<number, number> = { [a]: 0, [b]: 0, [c]: 0 };
    const add = (pid: number, pts: number, streamId: number) => {
      packets.push(
        makePesPacket({
          pid,
          continuity: cc[pid]!,
          pts,
          streamId,
        }),
      );
      cc[pid] = (cc[pid]! + 1) & 0x0f;
    };

    add(a, 10_000, 0xe0);
    add(a, 10_000 + 3600, 0xe0); // typical[a]=3600
    add(b, 20_000, 0xc0);
    add(b, 20_000 + 1920, 0xc0); // typical[b]=1920
    add(c, 30_000, 0xe1); // first sample only — no typical yet
    add(c, 30_000 + 3000 + JUMP_TICKS, 0xe1); // jump → borrow median=3600

    const fixed = fixTimestamps(concat(packets));
    const series = readTimeline(fixed)
      .filter((t) => t.pid === c)
      .map((t) => t.ts);
    assert.equal(series.length, 2);
    const delta = mod33(series[1]! - series[0]!);
    assert.equal(delta, 3600);
  });

  it("median fallback with three donor PIDs uses floor(len/2)", () => {
    // sorted([1000,2000,4000])[floor(3/2)] = 2000
    const donors = [
      { pid: 0x110, step: 1000 },
      { pid: 0x111, step: 2000 },
      { pid: 0x112, step: 4000 },
    ];
    const c = 0x120;
    const packets: Uint8Array[] = [];
    let cc = 0;
    for (const { pid, step } of donors) {
      packets.push(makePesPacket({ pid, continuity: 0, pts: 1000, streamId: 0xc0 }));
      packets.push(
        makePesPacket({ pid, continuity: 1, pts: 1000 + step, streamId: 0xc0 }),
      );
    }
    packets.push(makePesPacket({ pid: c, continuity: cc++, pts: 50_000, streamId: 0xe0 }));
    packets.push(
      makePesPacket({
        pid: c,
        continuity: cc++,
        pts: 50_000 + 2500 + JUMP_TICKS,
        streamId: 0xe0,
      }),
    );

    const fixed = fixTimestamps(concat(packets));
    const series = readTimeline(fixed)
      .filter((t) => t.pid === c)
      .map((t) => t.ts);
    assert.equal(mod33(series[1]! - series[0]!), 2000);
  });

  it("preserves original PTS/DTS prefix nibbles", () => {
    const pkt = makePesPacket({
      pid: 0x100,
      continuity: 0,
      pts: 10_000,
      dts: 9_000,
    });
    // Locate PES PTS/DTS bytes and record prefixes before fix.
    const afc = (pkt[3]! >> 4) & 0x03;
    const payload = afc === 1 ? 4 : 5 + pkt[4]!;
    const ptsOff = payload + 9;
    const dtsOff = ptsOff + 5;
    const ptsPrefix = (pkt[ptsOff]! >> 4) & 0xf;
    const dtsPrefix = (pkt[dtsOff]! >> 4) & 0xf;
    assert.equal(ptsPrefix, 0x3);
    assert.equal(dtsPrefix, 0x1);

    const jumped = concat([
      pkt,
      makePesPacket({
        pid: 0x100,
        continuity: 1,
        pts: 10_000 + 3600 + JUMP_TICKS,
        dts: 9_000 + 3600 + JUMP_TICKS,
      }),
    ]);
    const fixed = fixTimestamps(jumped);
    // Second packet PTS/DTS prefixes must still be 0x3 / 0x1
    const p2 = TS_PACKET_SIZE;
    const afc2 = (fixed[p2 + 3]! >> 4) & 0x03;
    const payload2 = afc2 === 1 ? p2 + 4 : p2 + 5 + fixed[p2 + 4]!;
    const ptsOff2 = payload2 + 9;
    const dtsOff2 = ptsOff2 + 5;
    assert.equal((fixed[ptsOff2]! >> 4) & 0xf, 0x3);
    assert.equal((fixed[dtsOff2]! >> 4) & 0xf, 0x1);
  });

  it("does not treat 0.5 s audio PES cadence as a jump", () => {
    // AAC-like 0.5 s PES spacing (45000 ticks) must stay intact once that
    // cadence is the PID's typical — jump iff step > typical + 45000.
    const pid = 0x101;
    const audioStep = JUMP_THRESHOLD; // 45000
    const stamps = Array.from({ length: 8 }, (_, i) => 100_000 + i * audioStep);
    // Real splice after cadence is established.
    stamps[5] = stamps[5]! + JUMP_TICKS;
    stamps[6] = stamps[6]! + JUMP_TICKS;
    stamps[7] = stamps[7]! + JUMP_TICKS;

    const packets = stamps.map((pts, i) =>
      makePesPacket({ pid, continuity: i, pts, streamId: 0xc0 }),
    );
    const fixed = fixTimestamps(concat(packets));
    const timelines = readTimeline(fixed).map((t) => t.ts);
    assert.equal(timelines.length, 8);
    for (let i = 1; i < 8; i++) {
      const delta = mod33(timelines[i]! - timelines[i - 1]!);
      assert.equal(delta, audioStep, `step[${i}]=${delta}`);
    }
  });

  it("leaves a pure 0.5 s audio stream byte-identical", () => {
    const pid = 0x101;
    const audioStep = JUMP_THRESHOLD;
    const packets = Array.from({ length: 6 }, (_, i) =>
      makePesPacket({
        pid,
        continuity: i,
        pts: 50_000 + i * audioStep,
        streamId: 0xc0,
      }),
    );
    const raw = concat(packets);
    const fixed = fixTimestamps(raw);
    assert.deepEqual(fixed, raw);
  });

  it("ignores PCR when adaptation length < 7 even if PCR flag is set", () => {
    // adaptation_field_length = 1: only a flags byte (PCR_flag set), no PCR body.
    // Must not rewrite anything in this packet.
    const packet = new Uint8Array(TS_PACKET_SIZE);
    packet[0] = 0x47;
    packet[1] = 0x01; // no PUSI, PID 0x100 high
    packet[2] = 0x00;
    packet[3] = 0x20; // adaptation only, cc=0
    packet[4] = 1; // length 1 → flags only (< 7)
    packet[5] = 0x10; // PCR_flag set, but no room for PCR
    // Fill rest with a recognizable pattern.
    for (let i = 6; i < TS_PACKET_SIZE; i++) packet[i] = 0xa5;

    const fixed = fixTimestamps(packet);
    assert.deepEqual(fixed, packet);
  });

  it("preserves packet count", () => {
    const packets = Array.from({ length: 4 }, (_, i) =>
      makePesPacket({
        pid: 0x100,
        continuity: i,
        pts: 1000 + i * 3600 + (i >= 2 ? JUMP_TICKS : 0),
      }),
    );
    const raw = concat(packets);
    const fixed = fixTimestamps(raw);
    assert.equal(fixed.length / TS_PACKET_SIZE, raw.length / TS_PACKET_SIZE);
  });

  it("handles 33-bit values without JS shift truncation", () => {
    // Timestamp with high bits set (near 2^33) — must survive read/write.
    const high = PTS_MOD - 5000;
    const step = 3000;
    const stamps = [high, high + step, high + 2 * step + JUMP_TICKS, high + 3 * step + JUMP_TICKS];
    const packets = stamps.map((pts, i) =>
      makePesPacket({ pid: 0x100, continuity: i, pts, pcrBase: pts }),
    );
    const fixed = fixTimestamps(concat(packets));
    const timelines = readTimeline(fixed);
    assert.equal(timelines.length, 4);
    for (let i = 1; i < 4; i++) {
      const delta = mod33(timelines[i]!.ts - timelines[i - 1]!.ts);
      assert.ok(delta <= JUMP_THRESHOLD, `delta=${delta}`);
      assert.equal(delta, step);
    }
  });
});

// ---------------------------------------------------------------------------
// Local helpers
// ---------------------------------------------------------------------------

function concat(parts: Uint8Array[]): Uint8Array {
  let n = 0;
  for (const p of parts) n += p.length;
  const out = new Uint8Array(n);
  let o = 0;
  for (const p of parts) {
    out.set(p, o);
    o += p.length;
  }
  return out;
}

function bytesStartsWith(data: Uint8Array, prefix: Uint8Array): boolean {
  if (data.length < prefix.length) return false;
  for (let i = 0; i < prefix.length; i++) {
    if (data[i] !== prefix[i]) return false;
  }
  return true;
}

function readU32(buf: Uint8Array, off: number): number {
  return (
    buf[off]! * 0x1000000 +
    buf[off + 1]! * 0x10000 +
    buf[off + 2]! * 0x100 +
    buf[off + 3]!
  );
}
