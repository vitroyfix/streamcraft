//! Thin wasm-bindgen wrapper around `stream-core`.

use stream_core::{
    fix_timestamps, inspect_timeline, pack_carrier, unpack_carrier, wrap33, JUMP_THRESHOLD,
};
use wasm_bindgen::prelude::*;

#[wasm_bindgen]
pub fn jump_threshold() -> u32 {
    JUMP_THRESHOLD as u32
}

#[wasm_bindgen]
pub fn wrap_timestamp(value: f64) -> f64 {
    wrap33(value as u64) as f64
}

/// Repair timestamp jumps in a MPEG-TS byte buffer. Returns the fixed bytes.
#[wasm_bindgen]
pub fn ts_fix(data: &[u8]) -> Result<Vec<u8>, JsValue> {
    let mut buf = data.to_vec();
    fix_timestamps(&mut buf).map_err(|e| JsValue::from_str(&e.to_string()))?;
    Ok(buf)
}

/// Number of timeline events (PTS/DTS/PCR) in a MPEG-TS buffer.
#[wasm_bindgen]
pub fn timeline_event_count(data: &[u8]) -> Result<u32, JsValue> {
    let events = inspect_timeline(data).map_err(|e| JsValue::from_str(&e.to_string()))?;
    Ok(events.len() as u32)
}

/// Pack MPEG-TS bytes into a PNG carrier. `width` is the frame width in pixels.
#[wasm_bindgen]
pub fn png_pack(ts: &[u8], width: u32) -> Result<Vec<u8>, JsValue> {
    pack_carrier(ts, width).map_err(|e| JsValue::from_str(&e.to_string()))
}

/// Unpack MPEG-TS bytes from a PNG carrier.
#[wasm_bindgen]
pub fn png_unpack(png: &[u8]) -> Result<Vec<u8>, JsValue> {
    unpack_carrier(png).map_err(|e| JsValue::from_str(&e.to_string()))
}
