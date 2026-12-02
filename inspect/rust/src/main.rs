//! Inspect MPEG-TS PTS/DTS/PCR timelines.
//!
//! Usage: inspect-rust <input.ts>

use std::env;
use std::fs;
use std::io::{self, Write};
use std::process::ExitCode;

use stream_core::inspect_timeline;

fn usage(prog: &str) {
    eprintln!("Usage: {prog} <input.ts>");
    eprintln!("Print PTS/DTS/PCR timeline events from an MPEG-TS file.");
}

fn main() -> ExitCode {
    let mut args = env::args();
    let prog = args.next().unwrap_or_else(|| "inspect-rust".into());
    let input = match args.next() {
        Some(p) if p != "-h" && p != "--help" => p,
        _ => {
            usage(&prog);
            return ExitCode::from(2);
        }
    };
    if args.next().is_some() {
        usage(&prog);
        return ExitCode::from(2);
    }

    let data = match fs::read(&input) {
        Ok(d) => d,
        Err(e) => {
            eprintln!("error reading {input}: {e}");
            return ExitCode::FAILURE;
        }
    };

    let events = match inspect_timeline(&data) {
        Ok(e) => e,
        Err(e) => {
            eprintln!("error: {e}");
            return ExitCode::FAILURE;
        }
    };

    let stdout = io::stdout();
    let mut out = stdout.lock();
    let _ = writeln!(
        out,
        "# packet_index\tbyte_offset\tpid\tpts\tdts\tpcr_base\tpcr_ext"
    );
    for ev in &events {
        let (pts, dts) = match &ev.pts_dts {
            Some(p) => (
                p.pts.map(|v| v.to_string()).unwrap_or_default(),
                p.dts.map(|v| v.to_string()).unwrap_or_default(),
            ),
            None => (String::new(), String::new()),
        };
        let (pcr_base, pcr_ext) = match &ev.pcr {
            Some(p) => (p.base.to_string(), p.extension.to_string()),
            None => (String::new(), String::new()),
        };
        let _ = writeln!(
            out,
            "{}\t{}\t0x{:04x}\t{}\t{}\t{}\t{}",
            ev.packet_index, ev.byte_offset, ev.pid, pts, dts, pcr_base, pcr_ext
        );
    }
    let _ = writeln!(out, "# events\t{}", events.len());
    let _ = writeln!(out, "# bytes\t{}", data.len());
    ExitCode::SUCCESS
}
