//! MatricisSetup.exe: one file that installs or updates Matricis.
//!
//! It writes the programs to a temporary folder and runs `matricis install` there without a window.
//! At the end the app opens. A failure gives one message with the reason. The complete output is in
//! `setup.log` in the data folder.
//!
//! `--quiet` gives no message, for a test or a script. `--force` also stops the bot when it works on
//! a task. The app uses it after the owner agreed.
#![cfg_attr(windows, windows_subsystem = "windows")]

use matricis_cli::{daemon::Target, install, setup};
use std::fs;
use std::path::Path;
use std::process::{Command, Stdio};

static PROGRAMS: &[(&str, &[u8])] = include!(concat!(env!("OUT_DIR"), "/programs.rs"));

fn main() {
    let has = |flag: &str| std::env::args().skip(1).any(|arg| arg == flag);
    let (quiet, force) = (has("--quiet"), has("--force"));
    let folder = std::env::temp_dir().join(format!("matricis-setup-{}", std::process::id()));
    let result = unpack(&folder).and_then(|()| run(&folder, force));
    let _ = fs::remove_dir_all(&folder);
    if let Err(error) = result {
        if !quiet {
            tell(&format!(
                "This version of Matricis is not installed.\n\n{error}"
            ));
        }
        // After an update the app is closed. Open the version that is installed.
        if let Ok(paths) = install::Paths::from_env() {
            setup::open_app(&paths);
        }
        std::process::exit(1);
    }
}

fn unpack(folder: &Path) -> Result<(), String> {
    if PROGRAMS.is_empty() {
        return Err("This setup program was built without the programs of Matricis.".into());
    }
    let error = |e: std::io::Error| format!("{}: cannot write: {e}", folder.display());
    fs::create_dir_all(folder).map_err(error)?;
    for (name, content) in PROGRAMS {
        fs::write(folder.join(name), content).map_err(error)?;
    }
    Ok(())
}

fn run(folder: &Path, force: bool) -> Result<(), String> {
    let log = Target::from_env()?.dir.join("setup.log");
    let failed = |e: std::io::Error| format!("Cannot run the install: {e}");
    if let Some(parent) = log.parent() {
        fs::create_dir_all(parent).map_err(failed)?;
    }
    let output = fs::File::create(&log).map_err(failed)?;
    let mut command = Command::new(folder.join("matricis.exe"));
    command
        .arg("install")
        .args(force.then_some("--force"))
        .stdin(Stdio::null())
        .stdout(output.try_clone().map_err(failed)?)
        .stderr(output);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        command.creation_flags(CREATE_NO_WINDOW);
    }
    if command.status().map_err(failed)?.success() {
        return Ok(());
    }
    let text = fs::read_to_string(&log).unwrap_or_default();
    Err(format!("{}\n\nLog file: {}", reason(&text), log.display()))
}

/// The error of `matricis install` starts with its name and goes to the end of the output.
fn reason(log: &str) -> &str {
    log.rfind("matricis: ")
        .map_or(log, |start| &log[start + "matricis: ".len()..])
        .trim()
}

#[cfg(windows)]
fn tell(text: &str) {
    #[link(name = "user32")]
    extern "system" {
        fn MessageBoxW(
            window: *mut std::ffi::c_void,
            text: *const u16,
            title: *const u16,
            kind: u32,
        ) -> i32;
    }
    const MB_ICONERROR: u32 = 0x10;
    const MB_SETFOREGROUND: u32 = 0x1_0000;
    let wide = |text: &str| -> Vec<u16> { text.encode_utf16().chain([0]).collect() };
    let (text, title) = (wide(text), wide("Matricis Setup"));
    // SAFETY: both texts end with zero and live during the call.
    unsafe {
        MessageBoxW(
            std::ptr::null_mut(),
            text.as_ptr(),
            title.as_ptr(),
            MB_ICONERROR | MB_SETFOREGROUND,
        )
    };
}

#[cfg(not(windows))]
fn tell(text: &str) {
    eprintln!("{text}");
}

#[cfg(test)]
mod tests {
    use super::reason;

    #[test]
    fn the_message_has_only_the_reason() {
        let log = "stop the old version\nmatricis: It does not start.\nThe old version is back.\n";
        assert_eq!(reason(log), "It does not start.\nThe old version is back.");
        assert_eq!(reason("unknown\n"), "unknown");
    }
}
