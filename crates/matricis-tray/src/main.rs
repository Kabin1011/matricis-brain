//! The Matricis app. One start opens the window, and the icon beside the clock keeps the daemon and
//! the Telegram bot running. A second start shows the window of the first one.
//!
//! `matricis-tray --background` starts without a window. The autostart entry uses it.
#![cfg_attr(windows, windows_subsystem = "windows")]

#[cfg_attr(not(windows), allow(dead_code))]
mod supervisor;

#[cfg(windows)]
mod app;

#[cfg_attr(not(windows), allow(dead_code))]
mod updates;

#[cfg(windows)]
mod theme;

#[cfg(windows)]
mod win32;

#[cfg(windows)]
fn main() {
    supervisor::log_panics();
    let background = std::env::args().skip(1).any(|arg| arg == "--background");
    app::run(background);
}

#[cfg(not(windows))]
fn main() {
    println!("matricis-tray runs only on Windows.");
}
