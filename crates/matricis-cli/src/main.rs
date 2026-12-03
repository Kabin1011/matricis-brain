//! matricis: command line interface for the Matricis daemon and hooks.
fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    std::process::exit(matricis_cli::run(&args));
}
