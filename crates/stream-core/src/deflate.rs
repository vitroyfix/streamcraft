//! zlib / gzip helpers.
//!
//! Encode uses stored (uncompressed) deflate blocks so we stay simple on the
//! write path. Decode uses `miniz_oxide` so we can inflate real zlib/gzip from
//! the Python reference (Huffman-coded streams).

use crate::crc32::crc32;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CodecError {
    Truncated,
    BadHeader,
    BadChecksum,
    Unsupported,
    Inflate,
}

impl core::fmt::Display for CodecError {
    fn fmt(&self, f: &mut core::fmt::Formatter<'_>) -> core::fmt::Result {
        match self {
            CodecError::Truncated => write!(f, "truncated compressed data"),
            CodecError::BadHeader => write!(f, "bad compressed header"),
            CodecError::BadChecksum => write!(f, "checksum mismatch"),
            CodecError::Unsupported => write!(f, "unsupported compression feature"),
            CodecError::Inflate => write!(f, "inflate failed"),
        }
    }
}

fn adler32(data: &[u8]) -> u32 {
    let mut a: u32 = 1;
    let mut b: u32 = 0;
    for &byte in data {
        a = (a + u32::from(byte)) % 65521;
        b = (b + a) % 65521;
    }
    (b << 16) | a
}

/// Raw deflate stream made of stored blocks only (encode path).
pub fn deflate_stored(data: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(data.len() + 16 + (data.len() / 65535) * 5);
    let mut offset = 0;
    while offset < data.len() || data.is_empty() {
        let remaining = data.len() - offset;
        let chunk = remaining.min(65535);
        let final_block = offset + chunk >= data.len();
        out.push(if final_block { 0x01 } else { 0x00 });
        let len = chunk as u16;
        let nlen = !len;
        out.extend_from_slice(&len.to_le_bytes());
        out.extend_from_slice(&nlen.to_le_bytes());
        out.extend_from_slice(&data[offset..offset + chunk]);
        offset += chunk;
        if data.is_empty() {
            break;
        }
    }
    out
}

/// zlib wrapper (CMF/FLG + stored deflate + Adler-32).
pub fn zlib_compress(data: &[u8]) -> Vec<u8> {
    let cmf = 0x78u8;
    let mut flg = 0x01u8;
    while ((u16::from(cmf) * 256) + u16::from(flg)) % 31 != 0 {
        flg += 1;
    }
    let mut out = Vec::with_capacity(data.len() + 32);
    out.push(cmf);
    out.push(flg);
    out.extend_from_slice(&deflate_stored(data));
    out.extend_from_slice(&adler32(data).to_be_bytes());
    out
}

pub fn zlib_decompress(src: &[u8]) -> Result<Vec<u8>, CodecError> {
    miniz_oxide::inflate::decompress_to_vec_zlib(src).map_err(|_| CodecError::Inflate)
}

/// gzip wrapper around stored deflate (mtime=0, OS=255).
pub fn gzip_compress(data: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(data.len() + 32);
    out.extend_from_slice(&[0x1f, 0x8b, 0x08, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0xff]);
    out.extend_from_slice(&deflate_stored(data));
    out.extend_from_slice(&crc32(data).to_le_bytes());
    out.extend_from_slice(&(data.len() as u32).to_le_bytes());
    out
}

pub fn gzip_decompress(src: &[u8]) -> Result<Vec<u8>, CodecError> {
    if src.len() < 18 {
        return Err(CodecError::Truncated);
    }
    if src[0] != 0x1f || src[1] != 0x8b || src[2] != 0x08 {
        return Err(CodecError::BadHeader);
    }
    let flg = src[3];
    let mut i = 10usize;
    if flg & 0x04 != 0 {
        if i + 2 > src.len() {
            return Err(CodecError::Truncated);
        }
        let xlen = u16::from_le_bytes([src[i], src[i + 1]]) as usize;
        i += 2 + xlen;
    }
    if flg & 0x08 != 0 {
        while i < src.len() && src[i] != 0 {
            i += 1;
        }
        i += 1;
    }
    if flg & 0x10 != 0 {
        while i < src.len() && src[i] != 0 {
            i += 1;
        }
        i += 1;
    }
    if flg & 0x02 != 0 {
        i += 2;
    }
    if i + 8 > src.len() {
        return Err(CodecError::Truncated);
    }
    let deflate_end = src.len() - 8;
    let out = miniz_oxide::inflate::decompress_to_vec(&src[i..deflate_end])
        .map_err(|_| CodecError::Inflate)?;
    let expect_crc = u32::from_le_bytes([
        src[deflate_end],
        src[deflate_end + 1],
        src[deflate_end + 2],
        src[deflate_end + 3],
    ]);
    let expect_len = u32::from_le_bytes([
        src[deflate_end + 4],
        src[deflate_end + 5],
        src[deflate_end + 6],
        src[deflate_end + 7],
    ]);
    if crc32(&out) != expect_crc {
        return Err(CodecError::BadChecksum);
    }
    if (out.len() as u32) != expect_len {
        return Err(CodecError::BadChecksum);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn zlib_roundtrip() {
        let data = b"hello zlib stored blocks and some padding 0123456789";
        let enc = zlib_compress(data);
        let dec = zlib_decompress(&enc).unwrap();
        assert_eq!(dec, data);
    }

    #[test]
    fn gzip_roundtrip() {
        let data: Vec<u8> = (0..10_000).map(|i| (i % 251) as u8).collect();
        let enc = gzip_compress(&data);
        let dec = gzip_decompress(&enc).unwrap();
        assert_eq!(dec, data);
    }

    #[test]
    fn empty_roundtrip() {
        assert_eq!(zlib_decompress(&zlib_compress(b"")).unwrap(), b"");
        assert_eq!(gzip_decompress(&gzip_compress(b"")).unwrap(), b"");
    }

    #[test]
    fn inflate_python_style_zlib() {
        // Simulate a non-stored zlib stream via miniz_oxide compress.
        let data = b"python-style huffman zlib payload 0123456789abcdef";
        let enc = miniz_oxide::deflate::compress_to_vec_zlib(data, 9);
        let dec = zlib_decompress(&enc).unwrap();
        assert_eq!(dec, data);
    }
}
