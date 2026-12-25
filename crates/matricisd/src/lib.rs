//! matricisd: per-user daemon, HTTP on 127.0.0.1 (decision D-005). Interface: docs/api-v0.md.
//!
//! Modules:
//! - `activity`: check that the hook events arrive.
//! - `config`: folder, port and token.
//! - `paths`: git roots, linked worktrees and paths from tool input.
//! - `hooks`: mapping of hook events to coordination events, and the event log.
//! - `shellwrite`: detection of shell writes with a git snapshot.
//! - `asks`: what a session waits for, so that the owner can answer in the app or in Telegram.
//! - `sessions`: what each session does now.
//! - `tasks`: read-only view of the tasks of the intake bot.
//! - `api`: HTTP router, guard middleware and the endpoints for the hooks and the command line.
//! - `pages`: the pages of the window and their data.

pub mod activity;
pub mod api;
pub mod asks;
pub mod changes;
pub mod config;
pub mod hooks;
mod pages;
pub mod paths;
pub mod sessions;
pub mod shellwrite;
pub mod tasks;

use std::io;
use std::net::{Ipv4Addr, SocketAddr};
use std::path::{Path, PathBuf};

/// Time that a hook write waits for the database lock, in milliseconds.
/// The hook client waits 300 ms at most. A lost log row is better than a late reply.
const HOOK_WRITE_BUSY_MS: u64 = 250;

/// Open the database in the folder and read the token. Create both if they are missing.
/// The daemon has two connections: one for hook writes and one for reads (route, status).
/// A long job (index build) opens its own connection for each run.
pub fn init_state(home: &Path) -> Result<api::AppState, String> {
    std::fs::create_dir_all(home)
        .map_err(|e| format!("cannot create folder {}: {e}", home.display()))?;
    let token = config::load_or_create_token(home)
        .map_err(|e| format!("cannot prepare the token file: {e}"))?;
    let db_path = home.join("matricis.db");
    let conn = matricis_core::store::open(&db_path)
        .map_err(|e| format!("cannot open the database: {e}"))?;
    if let Some(note) = matricis_core::store::last_open_note() {
        eprintln!("matricisd: {note}");
    }
    // WAL with NORMAL sync is safe against corruption. It makes each hook write fast.
    conn.pragma_update(None, "synchronous", "NORMAL")
        .map_err(|e| format!("cannot set the sync mode: {e}"))?;
    conn.busy_timeout(std::time::Duration::from_millis(HOOK_WRITE_BUSY_MS))
        .map_err(|e| format!("cannot set the busy timeout: {e}"))?;
    let read_conn = matricis_core::store::open_read_only(&db_path)
        .map_err(|e| format!("cannot open the read connection: {e}"))?;
    let state = api::AppState::new(token, home.to_path_buf(), db_path, conn, read_conn);
    state.set_git_timeout(config::read_git_timeout(home));
    state.set_route_inject(config::read_route_inject(home));
    if let Some(folder) = config::read_intake_dir(home) {
        state.set_intake_dir(folder);
    }
    Ok(state)
}

/// Run the daemon until Ctrl+C. Return the exit code.
/// Open daemon.lock with no sharing (Windows). Other platforms: open the file normally.
fn hold_daemon_lock(home: &std::path::Path) -> io::Result<std::fs::File> {
    std::fs::create_dir_all(home)?;
    let mut options = std::fs::OpenOptions::new();
    options.read(true).write(true).create(true).truncate(false);
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        options.share_mode(0);
    }
    options.open(home.join("daemon.lock"))
}

pub async fn run() -> i32 {
    let Some(home) = config::config_dir_from_env() else {
        eprintln!(
            "matricisd: cannot find the configuration folder. Set MATRICIS_HOME or USERPROFILE."
        );
        return 1;
    };
    let port = config::read_port(&home);
    // Bind first. A second instance must stop before it touches the database.
    let listener = match tokio::net::TcpListener::bind(SocketAddr::from((
        Ipv4Addr::LOCALHOST,
        port,
    )))
    .await
    {
        Ok(listener) => listener,
        Err(error) if error.kind() == io::ErrorKind::AddrInUse => {
            eprintln!("matricisd: port {port} is already in use. Another matricisd may be running. Stop it or change the port in config.toml.");
            return 1;
        }
        Err(error) => {
            eprintln!("matricisd: cannot listen on 127.0.0.1:{port}: {error}");
            return 1;
        }
    };
    // Hold daemon.lock open with no sharing for the life of the process. The hook client
    // checks this file to skip the TCP connect when the daemon is off (see daemon_alive in matricis-hook).
    // The operating system releases the lock if the process stops or crashes.
    let _lock = match hold_daemon_lock(&PathBuf::from(&home)) {
        Ok(lock) => lock,
        Err(error) => {
            eprintln!("matricisd: cannot hold daemon.lock: {error}");
            return 1;
        }
    };
    let state = match init_state(&home) {
        Ok(state) => state,
        Err(message) => {
            eprintln!("matricisd: {message}");
            return 1;
        }
    };
    state.set_port(port);
    // Only the app gives this argument. The key never goes to a file or to an argument, because agents can read these.
    if std::env::args().any(|arg| arg == "--order-key") {
        let mut key = String::new();
        if io::stdin().read_line(&mut key).is_ok() {
            state.set_order_key(&key);
        }
    }
    eprintln!(
        "matricisd {} (protocol v{}) listens on 127.0.0.1:{port}. Folder: {}",
        matricis_core::VERSION,
        matricis_core::PROTOCOL_VERSION,
        PathBuf::from(&home).display()
    );
    eprintln!("matricisd: token fingerprint {}", state.token_fingerprint());
    let shutdown_state = state.clone();
    let served = axum::serve(listener, api::app(state))
        .with_graceful_shutdown(async move {
            tokio::select! {
                _ = tokio::signal::ctrl_c() => {},
                _ = shutdown_state.wait_for_shutdown() => {},
            }
        })
        .await;
    match served {
        Ok(()) => 0,
        Err(error) => {
            eprintln!("matricisd: server error: {error}");
            1
        }
    }
}
