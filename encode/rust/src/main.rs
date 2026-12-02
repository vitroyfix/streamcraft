//! Pack / unpack MPEG-TS inside a PNG carrier frame.
//!
//! Usage:
//!   encode-rust pack   [--width N] <input.ts> <output.png>
//!   encode-rust unpack <input.png> <output.ts>

use std::env;
use std::fs;
use std::process::ExitCode;

use stream_core::{pack_carrier, unpack_carrier};

fn usage(prog: &str) {
    eprintln!("Usage:");
    eprintln!("  {prog} pack [--width N] <input.ts> <output.png>");
    eprintln!("  {prog} unpack <input.png> <output.ts>");
}

fn main() -> ExitCode {
    let args: Vec<String> = env::args().collect();
    let prog = args.first().cloned().unwrap_or_else(|| "encode-rust".into());
    if args.len() < 2 || args[1] == "-h" || args[1] == "--help" {
        usage(&prog);
        return ExitCode::from(2);
    }

    let cmd = args[1].as_str();
    match cmd {
        "pack" => {
            let mut width: u32 = 320;
            let mut rest: Vec<String> = Vec::new();
            let mut i = 2;
            while i < args.len() {
                if args[i] == "--width" {
                    i += 1;
                    if i >= args.len() {
                        usage(&prog);
                        return ExitCode::from(2);
                    }
                    match args[i].parse::<u32>() {
                        Ok(w) if w > 0 => width = w,
                        _ => {
                            eprintln!("invalid --width");
                            return ExitCode::from(2);
                        }
                    }
                } else {
                    rest.push(args[i].clone());
                }
                i += 1;
            }
            if rest.len() != 2 {
                usage(&prog);
                return ExitCode::from(2);
            }
            let input = &rest[0];
            let output = &rest[1];
            let ts = match fs::read(input) {
                Ok(d) => d,
                Err(e) => {
                    eprintln!("error reading {input}: {e}");
                    return ExitCode::FAILURE;
                }
            };
            let png = match pack_carrier(&ts, width) {
                Ok(p) => p,
                Err(e) => {
                    eprintln!("error: {e}");
                    return ExitCode::FAILURE;
                }
            };
            if let Err(e) = fs::write(output, &png) {
                eprintln!("error writing {output}: {e}");
                return ExitCode::FAILURE;
            }
            eprintln!(
                "packed in_bytes={} out_bytes={} width={}",
                ts.len(),
                png.len(),
                width
            );
            ExitCode::SUCCESS
        }
        "unpack" => {
            if args.len() != 4 {
                usage(&prog);
                return ExitCode::from(2);
            }
            let input = &args[2];
            let output = &args[3];
            let png = match fs::read(input) {
                Ok(d) => d,
                Err(e) => {
                    eprintln!("error reading {input}: {e}");
                    return ExitCode::FAILURE;
                }
            };
            let ts = match unpack_carrier(&png) {
                Ok(t) => t,
                Err(e) => {
                    eprintln!("error: {e}");
                    return ExitCode::FAILURE;
                }
            };
            if let Err(e) = fs::write(output, &ts) {
                eprintln!("error writing {output}: {e}");
                return ExitCode::FAILURE;
            }
            eprintln!("unpacked in_bytes={} out_bytes={}", png.len(), ts.len());
            ExitCode::SUCCESS
        }
        _ => {
            usage(&prog);
            ExitCode::from(2)
        }
    }
}
