//! PNG encode/decode (8-bit RGB, non-interlaced) and the TIKTIKPX carrier.

use crate::deflate::{gzip_compress, gzip_decompress, zlib_compress, zlib_decompress, CodecError};

pub const CARRIER_MAGIC: &[u8; 8] = b"TIKTIKPX";
const PNG_SIGNATURE: &[u8; 8] = &[0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a];

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PngError {
    BadSignature,
    Truncated,
    BadChunk,
    Unsupported {
        bit_depth: u8,
        color_type: u8,
        interlace: u8,
    },
    Inflate(CodecError),
    BadFilter(u8),
    CarrierMagic,
    CarrierTruncated,
}

impl core::fmt::Display for PngError {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        match self {
            PngError::BadSignature => write!(f, "bad PNG signature"),
            PngError::Truncated => write!(f, "truncated PNG"),
            PngError::BadChunk => write!(f, "bad PNG chunk"),
            PngError::Unsupported {
                bit_depth,
                color_type,
                interlace,
            } => write!(
                f,
                "unsupported PNG (bit_depth={bit_depth}, color_type={color_type}, interlace={interlace})"
            ),
            PngError::Inflate(e) => write!(f, "PNG inflate: {e}"),
            PngError::BadFilter(t) => write!(f, "bad PNG filter type {t}"),
            PngError::CarrierMagic => write!(f, "missing TIKTIKPX carrier magic"),
            PngError::CarrierTruncated => write!(f, "carrier payload truncated"),
        }
    }
}

impl From<CodecError> for PngError {
    fn from(value: CodecError) -> Self {
        PngError::Inflate(value)
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RgbImage {
    pub width: u32,
    pub height: u32,
    /// Tight RGB8 pixels, row-major, `width * height * 3` bytes.
    pub pixels: Vec<u8>,
}

fn read_u32_be(data: &[u8]) -> Option<u32> {
    Some(u32::from_be_bytes(data.get(0..4)?.try_into().ok()?))
}

fn chunk_crc(ty: &[u8; 4], data: &[u8]) -> u32 {
    let mut c = 0xffff_ffffu32;
    c = crate::crc32::crc32_update(c, ty);
    c = crate::crc32::crc32_update(c, data);
    c ^ 0xffff_ffff
}

fn paeth(a: u8, b: u8, c: u8) -> u8 {
    let a = i16::from(a);
    let b = i16::from(b);
    let c = i16::from(c);
    let p = a + b - c;
    let pa = (p - a).abs();
    let pb = (p - b).abs();
    let pc = (p - c).abs();
    if pa <= pb && pa <= pc {
        a as u8
    } else if pb <= pc {
        b as u8
    } else {
        c as u8
    }
}

/// Unfilter reconstructed RGB8 scanlines (filter types 0–4).
pub fn unfilter_scanlines(
    width: usize,
    height: usize,
    bpp: usize,
    filtered: &[u8],
) -> Result<Vec<u8>, PngError> {
    let row_stride = width * bpp;
    let expected = height * (1 + row_stride);
    if filtered.len() < expected {
        return Err(PngError::Truncated);
    }
    let mut out = vec![0u8; height * row_stride];
    for y in 0..height {
        let src_row = &filtered[y * (1 + row_stride)..(y + 1) * (1 + row_stride)];
        let filter = src_row[0];
        let src = &src_row[1..];
        let dest_start = y * row_stride;
        for x in 0..row_stride {
            let raw = src[x];
            let a = if x >= bpp {
                out[dest_start + x - bpp]
            } else {
                0
            };
            let b = if y > 0 {
                out[dest_start + x - row_stride]
            } else {
                0
            };
            let c = if y > 0 && x >= bpp {
                out[dest_start + x - row_stride - bpp]
            } else {
                0
            };
            let val = match filter {
                0 => raw,
                1 => raw.wrapping_add(a),
                2 => raw.wrapping_add(b),
                3 => raw.wrapping_add(((u16::from(a) + u16::from(b)) / 2) as u8),
                4 => raw.wrapping_add(paeth(a, b, c)),
                other => return Err(PngError::BadFilter(other)),
            };
            out[dest_start + x] = val;
        }
    }
    Ok(out)
}

fn filter_none(width: usize, height: usize, pixels: &[u8]) -> Vec<u8> {
    let row = width * 3;
    let mut out = Vec::with_capacity(height * (1 + row));
    for y in 0..height {
        out.push(0); // None
        out.extend_from_slice(&pixels[y * row..(y + 1) * row]);
    }
    out
}

fn write_chunk(out: &mut Vec<u8>, ty: &[u8; 4], data: &[u8]) {
    out.extend_from_slice(&(data.len() as u32).to_be_bytes());
    out.extend_from_slice(ty);
    out.extend_from_slice(data);
    out.extend_from_slice(&chunk_crc(ty, data).to_be_bytes());
}

/// Encode an 8-bit RGB non-interlaced PNG (filter type 0, stored zlib).
pub fn encode_png_rgb(img: &RgbImage) -> Result<Vec<u8>, PngError> {
    let w = img.width as usize;
    let h = img.height as usize;
    if img.pixels.len() != w * h * 3 {
        return Err(PngError::BadChunk);
    }
    let filtered = filter_none(w, h, &img.pixels);
    let compressed = zlib_compress(&filtered);

    let mut out = Vec::with_capacity(compressed.len() + 128);
    out.extend_from_slice(PNG_SIGNATURE);
    let mut ihdr = [0u8; 13];
    ihdr[0..4].copy_from_slice(&img.width.to_be_bytes());
    ihdr[4..8].copy_from_slice(&img.height.to_be_bytes());
    ihdr[8] = 8; // bit depth
    ihdr[9] = 2; // color type RGB
    ihdr[10] = 0; // compression
    ihdr[11] = 0; // filter
    ihdr[12] = 0; // interlace
    write_chunk(&mut out, b"IHDR", &ihdr);
    write_chunk(&mut out, b"IDAT", &compressed);
    write_chunk(&mut out, b"IEND", &[]);
    Ok(out)
}

/// Decode an 8-bit RGB non-interlaced PNG. IDATs are concatenated, inflated, unfiltered.
pub fn decode_png_rgb(data: &[u8]) -> Result<RgbImage, PngError> {
    if data.len() < 8 || &data[0..8] != PNG_SIGNATURE {
        return Err(PngError::BadSignature);
    }
    let mut i = 8usize;
    let mut width = 0u32;
    let mut height = 0u32;
    let mut bit_depth = 0u8;
    let mut color_type = 0u8;
    let mut interlace = 0u8;
    let mut saw_ihdr = false;
    let mut idat = Vec::new();

    while i + 12 <= data.len() {
        let len = read_u32_be(&data[i..]).ok_or(PngError::Truncated)? as usize;
        let ty = data.get(i + 4..i + 8).ok_or(PngError::Truncated)?;
        let chunk_data = data.get(i + 8..i + 8 + len).ok_or(PngError::Truncated)?;
        let crc_bytes = data
            .get(i + 8 + len..i + 12 + len)
            .ok_or(PngError::Truncated)?;
        let expect = u32::from_be_bytes(crc_bytes.try_into().unwrap());
        let mut ty_arr = [0u8; 4];
        ty_arr.copy_from_slice(ty);
        if chunk_crc(&ty_arr, chunk_data) != expect {
            return Err(PngError::BadChunk);
        }
        match ty {
            b"IHDR" => {
                if len != 13 {
                    return Err(PngError::BadChunk);
                }
                width = read_u32_be(&chunk_data[0..4]).unwrap();
                height = read_u32_be(&chunk_data[4..8]).unwrap();
                bit_depth = chunk_data[8];
                color_type = chunk_data[9];
                interlace = chunk_data[12];
                saw_ihdr = true;
            }
            b"IDAT" => idat.extend_from_slice(chunk_data),
            b"IEND" => break,
            _ => {}
        }
        i += 12 + len;
    }

    if !saw_ihdr {
        return Err(PngError::Truncated);
    }
    if bit_depth != 8 || color_type != 2 || interlace != 0 {
        return Err(PngError::Unsupported {
            bit_depth,
            color_type,
            interlace,
        });
    }
    let inflated = zlib_decompress(&idat)?;
    let pixels = unfilter_scanlines(width as usize, height as usize, 3, &inflated)?;
    Ok(RgbImage {
        width,
        height,
        pixels,
    })
}

fn carrier_dims(payload_bytes: usize, width: u32) -> (u32, u32) {
    let width = width.max(1);
    let row = (width as usize) * 3;
    let rows = payload_bytes.div_ceil(row).max(1);
    (width, rows as u32)
}

/// Pack an MPEG-TS (or any) byte blob into a PNG carrier frame.
pub fn pack_carrier(ts: &[u8], width: u32) -> Result<Vec<u8>, PngError> {
    let gz = gzip_compress(ts);
    let total = 8 + 4 + gz.len();
    let (w, h) = carrier_dims(total, width);
    let mut pixels = vec![0u8; (w as usize) * (h as usize) * 3];
    pixels[0..8].copy_from_slice(CARRIER_MAGIC);
    pixels[8..12].copy_from_slice(&(gz.len() as u32).to_be_bytes());
    pixels[12..12 + gz.len()].copy_from_slice(&gz);
    encode_png_rgb(&RgbImage {
        width: w,
        height: h,
        pixels,
    })
}

/// Unpack MPEG-TS bytes from a PNG carrier frame (exact pixel decode).
pub fn unpack_carrier(png: &[u8]) -> Result<Vec<u8>, PngError> {
    let img = decode_png_rgb(png)?;
    if img.pixels.len() < 12 || &img.pixels[0..8] != CARRIER_MAGIC {
        return Err(PngError::CarrierMagic);
    }
    let len = read_u32_be(&img.pixels[8..12]).unwrap() as usize;
    if img.pixels.len() < 12 + len {
        return Err(PngError::CarrierTruncated);
    }
    Ok(gzip_decompress(&img.pixels[12..12 + len])?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn png_roundtrip_pixels() {
        let img = RgbImage {
            width: 4,
            height: 2,
            pixels: vec![
                1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23,
                24,
            ],
        };
        let png = encode_png_rgb(&img).unwrap();
        assert!(png.starts_with(PNG_SIGNATURE));
        let dec = decode_png_rgb(&png).unwrap();
        assert_eq!(dec, img);
    }

    #[test]
    fn unfilter_types() {
        // Build a 2x1 RGB image with filter type 1 (Sub) manually and decode path via unfilter.
        let width = 2usize;
        let height = 1usize;
        // filter=1, then bytes relative to left
        let filtered = vec![
            1, // Sub
            10, 20, 30, // first pixel absolute (left=0)
            1, 2, 3, // second = prev + these
        ];
        let pixels = unfilter_scanlines(width, height, 3, &filtered).unwrap();
        assert_eq!(pixels, vec![10, 20, 30, 11, 22, 33]);
    }

    #[test]
    fn carrier_roundtrip() {
        let ts: Vec<u8> = (0..188 * 3).map(|i| (i % 256) as u8).collect();
        let png = pack_carrier(&ts, 64).unwrap();
        let out = unpack_carrier(&png).unwrap();
        assert_eq!(out, ts);
        // measure output
        assert!(png.len() > 100);
        assert_eq!(out.len(), ts.len());
    }

    #[test]
    fn png_crc_uses_type_and_data() {
        let img = RgbImage {
            width: 1,
            height: 1,
            pixels: vec![255, 0, 0],
        };
        let png = encode_png_rgb(&img).unwrap();
        // IHDR: sig8 + len4 + type4 + data13 + crc4 → crc at offset 8+4+4+13 = 29
        let mut bad = png.clone();
        bad[29] ^= 0xff;
        assert!(decode_png_rgb(&bad).is_err());
    }
}
