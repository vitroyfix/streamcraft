# MPEG-TS / PES / 90 kHz notes (Streamstitch)

Concise reference for the formats this project walks and repairs.

## Transport stream packet (188 bytes)

Every packet is exactly **188 bytes**. Layout:

| Offset | Size | Field |
|--------|------|--------|
| 0 | 1 | Sync byte **`0x47`** |
| 1–2 | 2 | Flags + **PID** (13 bits) |
| 3 | 1 | Continuity counter (4 bits) + adaptation / payload flags |
| 4… | … | Adaptation field and/or payload |

**PID** (packet identifier): bits from bytes 1–2 — `((b1 & 0x1F) << 8) | b2`.  
Common PIDs: `0x0000` PAT, `0x0011` SDT (DVB), media PIDs from the PMT.

**Adaptation field** present when `(byte3 & 0x20) != 0`. First byte after the 4-byte header is adaptation length. If length ≥ 7 and the flags say so, **PCR** follows.

**PCR** (program clock reference): 42-bit value = 33-bit base @ 90 kHz + 9-bit extension @ 27 MHz.

```
PCR_base (90 kHz) = (bytes[0..3] << 1) | (bytes[4] >> 7)   # 33 bits
PCR_ext  (27 MHz) = ((bytes[4] & 1) << 8) | bytes[5]
PCR_27MHz         = PCR_base * 300 + PCR_ext
```

`tsfix` adjusts **PCR_base** the same way as PTS/DTS (shared offset, wrap mod 2³³), leaving the extension alone unless a full rewrite is required.

Payload present when `(byte3 & 0x10) != 0`. A **PES** unit starts when `payload_unit_start_indicator` (bit 6 of byte 1) is set.

## PES header and PTS/DTS

PES start code: `00 00 01 <stream_id>`. After the packet length come flags; PTS/DTS live in the optional PES header fields.

Timestamps are **33-bit** values in units of **1/90000 s**, packed into 5 bytes with marker bits:

```
PTS / DTS bit layout (5 bytes):

  byte0:  4 bits prefix | PTS[32:30] | marker(1)
  byte1:  PTS[29:22]
  byte2:  PTS[21:15] | marker(1)
  byte3:  PTS[14:7]
  byte4:  PTS[6:0] | marker(1)

prefix for PTS-only:     0b0010
prefix for PTS (w/ DTS): 0b0011
prefix for DTS:          0b0001
```

Decode:

```
ts = ((b0 >> 1) & 0x7) << 30
   | (b1 << 22)
   | ((b2 >> 1) << 15)
   | (b3 << 7)
   | (b4 >> 1)
```

Encode is the reverse; marker bits must stay `1` or many demuxers reject the stream.

If both PTS and DTS are present, DTS is the decode order clock; PTS is presentation. When only PTS exists, `tsfix` treats that as the timeline value.

## 90 kHz math (as used here)

| Quantity | Value |
|----------|--------|
| Tick rate | 90 000 ticks / second |
| Wrap | 2³³ = 8 589 934 592 ticks (~26.5 h) |
| Frame @ 25 fps | 3600 ticks |
| Frame @ 30 fps | 3000 ticks |
| **Jump threshold** | **45 000 ticks = 0.5 s** |

Conversions:

```
seconds = ticks / 90000
ticks   = round(seconds * 90000)
```

Repair rule (shared offset, one pass):

1. Read DTS at each PES start (or PTS if no DTS).
2. If `delta = cur - prev` and `delta > 45000`, add `(delta - typical_step)` to the running offset.
3. Subtract offset from every PTS, DTS, and PCR base: `(value - offset) mod 2³³`.

A forward jump of ~64 s is `64 * 90000 = 5 760 000` ticks. A jump just above threshold (e.g. 0.6 s) is `54 000` ticks — enough to trip repair, small enough to distinguish from the 64 s fixture.
