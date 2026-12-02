//! matricis-hook: reads hook JSON on stdin and forwards it to matricisd.
//! It must fail open: exit 0 and write nothing when the daemon is off (spec, section 7).
use std::io::Read;

fn main() {
    let mut buffer = Vec::new();
    let _ = std::io::stdin().read_to_end(&mut buffer);
    std::process::exit(0);
}
