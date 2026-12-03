//! Read coordination events (one JSON object per line) from stdin.
//! Write one result line for each event. Used by spec/difftest/difftest.py.
use matricis_core::coord::Coordinator;
use std::io::{self, BufRead, Write};

fn main() {
    let mut model = Coordinator::new();
    let stdout = io::stdout();
    let mut out = stdout.lock();
    for line in io::stdin().lock().lines() {
        let Ok(line) = line else { break };
        if line.trim().is_empty() {
            let _ = writeln!(out, "RESET");
            model = Coordinator::new();
            continue;
        }
        let result = match serde_json::from_str(&line) {
            Ok(event) => model.apply(&event),
            Err(error) => serde_json::json!({ "error": error.to_string() }),
        };
        let _ = writeln!(out, "{result}");
    }
}
