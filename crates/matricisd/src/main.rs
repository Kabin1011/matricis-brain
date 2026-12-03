//! matricisd: per-user daemon, HTTP on 127.0.0.1 (decision D-005).
#[tokio::main]
async fn main() {
    let code = matricisd::run().await;
    std::process::exit(code);
}
