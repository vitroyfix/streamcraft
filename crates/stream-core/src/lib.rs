//! Pure MPEG-TS / PNG-carrier primitives for Streamstitch.
//!
//! No I/O and no external dependencies.

pub mod crc32;
pub mod deflate;
pub mod pcr;
pub mod pes;
pub mod png;
pub mod ts;
pub mod tsfix;

pub use deflate::{gzip_compress, gzip_decompress, zlib_compress, zlib_decompress};
pub use pcr::{read_pcr, write_pcr, write_pcr_base, Pcr};
pub use pes::{apply_offset as apply_pes_offset, read_pts_dts, PtsDts};
pub use png::{
    decode_png_rgb, encode_png_rgb, pack_carrier, unpack_carrier, RgbImage, CARRIER_MAGIC,
};
pub use ts::{
    continuity_counter, packets, packets_mut, payload, payload_offset, payload_unit_start, pid,
    wrap33, PTS_DTS_MASK, PTS_DTS_MOD, TS_PACKET_SIZE, TS_SYNC,
};
pub use tsfix::{
    fix_timestamps, inspect_timeline, TimelineEvent, TsFixStats, JUMP_THRESHOLD,
};
