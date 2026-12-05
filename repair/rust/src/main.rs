//! Repair MPEG-TS timestamp jumps (tsfix).
//!
//! Usage: repair-rust <input.ts> <output.ts>

use std::env;
use std::fs;
use std::process::ExitCode;

use stream_core::fix_timestamps;

fn usage(prog: &str) {
    eprintln!("Usage: {prog} <input.ts> <output.ts>");
    eprintln!("Remove large PTS/DTS/PCR jumps using the Streamstitch tsfix algorithm.");
}

fn main() -> ExitCode {
    let mut args = env::args();
    let prog = args.next().unwrap_or_else(|| "repair-rust".into());
    let input = match args.next() {
        Some(p) if p != "-h" && p != "--help" => p,
        _ => {
            usage(&prog);
            return ExitCode::from(2);
        }
    };
    let output = match args.next() {
        Some(p) => p,
        None => {
            usage(&prog);
            return ExitCode::from(2);
        }
    };
    if args.next().is_some() {
        usage(&prog);
        return ExitCode::from(2);
    }

    let mut data = match fs::read(&input) {
        Ok(d) => d,
        Err(e) => {
            eprintln!("error reading {input}: {e}");
            return ExitCode::FAILURE;
        }
    };

    let stats = match fix_timestamps(&mut data) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("error: {e}");
            return ExitCode::FAILURE;
        }
    };

    if let Err(e) = fs::write(&output, &data) {
        eprintln!("error writing {output}: {e}");
        return ExitCode::FAILURE;
    }

    eprintln!(
        "packets={} pes_timestamps={} jumps={} final_offset={} pcrs_adjusted={} out_bytes={}",
        stats.packets,
        stats.pes_timestamps,
        stats.jumps,
        stats.final_offset,
        stats.pcrs_adjusted,
        data.len()
    );
    ExitCode::SUCCESS
}
