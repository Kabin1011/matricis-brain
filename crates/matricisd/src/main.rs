//! matricisd: per-user daemon, HTTP on 127.0.0.1 (decision D-005). Scaffold only.
fn main() {
    eprintln!("matricisd {} (protocol v{}): not implemented. See docs/week0-runbook.md.",
        env!("CARGO_PKG_VERSION"), matricis_core::PROTOCOL_VERSION);
    std::process::exit(1);
}
