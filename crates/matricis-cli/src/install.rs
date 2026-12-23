//! Install and uninstall: programs, hooks and the autostart entry.
//!
//! The functions plan all changes first. A malformed hook file stops the run before any write.

use crate::app_files;
use crate::settings::{self, Tool};
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};

/// Programs that the installer copies.
pub const PROGRAMS: [&str; 4] = [
    "matricisd.exe",
    "matricis-hook.exe",
    "matricis.exe",
    "matricis-tray.exe",
];
/// Name of the autostart file in the Startup folder.
pub const STARTUP_FILE: &str = "matricisd.vbs";
const OLD_STARTUP_FILE: &str = "matricis.vbs";
/// First line of the autostart file. Uninstall looks for the program name inside it.
const VBS_TITLE: &str =
    "' Matricis autostart. Written by \"matricis install\". Remove it with \"matricis uninstall\".";

/// All paths that the installer reads or writes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Paths {
    pub claude_settings: PathBuf,
    pub codex_hooks: PathBuf,
    pub startup_dir: PathBuf,
    pub bin_dir: PathBuf,
}

impl Paths {
    /// Find the paths from a lookup of environment variables.
    pub fn from_lookup(get: &dyn Fn(&str) -> Option<String>) -> Result<Self, String> {
        let var = |name: &str| get(name).filter(|value| !value.is_empty());
        let pick =
            |override_name: &str, base_names: &[&str], tail: &[&str]| -> Result<PathBuf, String> {
                if let Some(value) = var(override_name) {
                    return Ok(PathBuf::from(value));
                }
                for base in base_names {
                    if let Some(value) = var(base) {
                        let mut path = PathBuf::from(value);
                        path.extend(tail);
                        return Ok(path);
                    }
                }
                Err(format!(
                    "Cannot find a folder. Set {override_name} or {}.",
                    base_names.join(" or ")
                ))
            };
        Ok(Self {
            claude_settings: pick(
                "MATRICIS_CLAUDE_SETTINGS",
                &["USERPROFILE", "HOME"],
                &[".claude", "settings.json"],
            )?,
            codex_hooks: pick(
                "MATRICIS_CODEX_HOOKS",
                &["USERPROFILE", "HOME"],
                &[".codex", "hooks.json"],
            )?,
            startup_dir: pick(
                "MATRICIS_STARTUP_DIR",
                &["APPDATA"],
                &["Microsoft", "Windows", "Start Menu", "Programs", "Startup"],
            )?,
            bin_dir: pick("MATRICIS_BIN_DIR", &["LOCALAPPDATA"], &["matricis", "bin"])?,
        })
    }

    /// Find the paths from the process environment.
    pub fn from_env() -> Result<Self, String> {
        Self::from_lookup(&|name| std::env::var(name).ok())
    }

    pub fn startup_file(&self) -> PathBuf {
        self.startup_dir.join(STARTUP_FILE)
    }

    pub fn installed_daemon(&self) -> PathBuf {
        self.bin_dir.join("matricisd.exe")
    }

    pub fn installed_tray(&self) -> PathBuf {
        self.bin_dir.join("matricis-tray.exe")
    }

    /// Start Menu entry of the app, one folder above the Startup folder.
    pub fn shortcut(&self) -> PathBuf {
        self.startup_dir
            .parent()
            .unwrap_or(&self.startup_dir)
            .join(app_files::SHORTCUT)
    }

    pub fn bot_dir(&self) -> PathBuf {
        self.bin_dir.join("intake")
    }
}

fn clean_path_entry(value: &str) -> String {
    let mut value = value.trim().replace('/', "\\");
    while value.len() > 3 && value.ends_with('\\') {
        value.pop();
    }
    value
}

/// Add the bin folder to PATH when it is not already present.
pub fn add_path_entry(path: &str, bin_dir: &Path) -> String {
    let wanted = clean_path_entry(&bin_dir.to_string_lossy());
    let entries: Vec<&str> = path.split(';').filter(|entry| !entry.is_empty()).collect();
    if entries
        .iter()
        .any(|entry| clean_path_entry(entry).eq_ignore_ascii_case(&wanted))
    {
        return path.to_owned();
    }
    if path.is_empty() {
        wanted
    } else {
        format!("{path};{wanted}")
    }
}

/// Remove only the Matricis bin folder from PATH.
pub fn remove_path_entry(path: &str, bin_dir: &Path) -> String {
    let wanted = clean_path_entry(&bin_dir.to_string_lossy());
    path.split(';')
        .filter(|entry| !clean_path_entry(entry).eq_ignore_ascii_case(&wanted))
        .collect::<Vec<_>>()
        .join(";")
}

#[cfg(windows)]
fn update_user_path(bin_dir: &Path, remove: bool) -> Result<bool, String> {
    if std::env::var_os("MATRICIS_SKIP_PATH").is_some() {
        return Ok(false);
    }
    use std::ptr::null_mut;
    type Hkey = *mut std::ffi::c_void;
    #[link(name = "advapi32")]
    extern "system" {
        fn RegOpenKeyExW(
            key: Hkey,
            subkey: *const u16,
            options: u32,
            access: u32,
            result: *mut Hkey,
        ) -> i32;
        fn RegQueryValueExW(
            key: Hkey,
            name: *const u16,
            reserved: *mut u32,
            kind: *mut u32,
            data: *mut u8,
            size: *mut u32,
        ) -> i32;
        fn RegSetValueExW(
            key: Hkey,
            name: *const u16,
            reserved: u32,
            kind: u32,
            data: *const u8,
            size: u32,
        ) -> i32;
        fn RegCloseKey(key: Hkey) -> i32;
    }
    const HKCU: Hkey = 0x80000001usize as Hkey;
    const KEY_QUERY_VALUE: u32 = 1;
    const KEY_SET_VALUE: u32 = 2;
    const REG_EXPAND_SZ: u32 = 2;
    let subkey = wide("Environment");
    let name = wide("Path");
    let mut key = null_mut();
    let error = unsafe {
        RegOpenKeyExW(
            HKCU,
            subkey.as_ptr(),
            0,
            KEY_QUERY_VALUE | KEY_SET_VALUE,
            &mut key,
        )
    };
    if error != 0 {
        return Err(format!(
            "Cannot open the user environment registry key: error {error}"
        ));
    }
    let mut kind = 0;
    let mut size = 0;
    let query = unsafe {
        RegQueryValueExW(
            key,
            name.as_ptr(),
            null_mut(),
            &mut kind,
            null_mut(),
            &mut size,
        )
    };
    let current = if query == 0 && size >= 2 {
        let mut data = vec![0u8; size as usize];
        let mut length = size;
        let result = unsafe {
            RegQueryValueExW(
                key,
                name.as_ptr(),
                null_mut(),
                &mut kind,
                data.as_mut_ptr(),
                &mut length,
            )
        };
        if result == 0 {
            let units: Vec<u16> = data[..length as usize]
                .as_chunks::<2>()
                .0
                .iter()
                .map(|part| u16::from_le_bytes(*part))
                .take_while(|unit| *unit != 0)
                .collect();
            String::from_utf16_lossy(&units)
        } else {
            String::new()
        }
    } else {
        String::new()
    };
    let next = if remove {
        remove_path_entry(&current, bin_dir)
    } else {
        add_path_entry(&current, bin_dir)
    };
    if next == current {
        return Ok(false);
    }
    let mut value: Vec<u16> = next.encode_utf16().chain([0]).collect();
    let result = unsafe {
        RegSetValueExW(
            key,
            name.as_ptr(),
            0,
            REG_EXPAND_SZ,
            value.as_mut_ptr() as *const u8,
            (value.len() * 2) as u32,
        )
    };
    unsafe {
        RegCloseKey(key);
    }
    if result != 0 {
        return Err(format!("Cannot update the user PATH: error {result}"));
    }
    broadcast_environment_change();
    Ok(true)
}

#[cfg(windows)]
fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain([0]).collect()
}

#[cfg(windows)]
fn broadcast_environment_change() {
    use std::ptr::null_mut;
    #[link(name = "user32")]
    extern "system" {
        fn SendMessageTimeoutW(
            hwnd: *mut std::ffi::c_void,
            message: u32,
            wparam: usize,
            lparam: isize,
            flags: u32,
            timeout: u32,
            result: *mut usize,
        ) -> usize;
    }
    let mut result = 0;
    let text: Vec<u16> = "Environment\0".encode_utf16().collect();
    unsafe {
        SendMessageTimeoutW(
            null_mut(),
            0x001A,
            0,
            text.as_ptr() as isize,
            0x0002,
            5000,
            &mut result,
        );
    }
}

#[cfg(not(windows))]
fn update_user_path(_bin_dir: &Path, _remove: bool) -> Result<bool, String> {
    Ok(false)
}

/// One planned edit of a hook file.
#[derive(Debug, Clone, PartialEq)]
pub struct FileEdit {
    pub path: PathBuf,
    /// Text of the file before the edit. `None` means that the file does not exist.
    pub before: Option<String>,
    pub after: String,
    pub changes: Vec<String>,
}

/// Plan the edit of one hook file. `command` is `Some` to add hooks and `None` to remove them.
/// Return `None` if the file needs no change. Return an error for a malformed file.
pub fn plan_hook_file(
    path: &Path,
    tool: Tool,
    command: Option<&str>,
) -> Result<Option<FileEdit>, String> {
    let before = match fs::read_to_string(path) {
        Ok(text) => Some(text),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => None,
        Err(error) => return Err(format!("{}: cannot read: {error}", path.display())),
    };
    let mut config = settings::parse_config(before.as_deref().unwrap_or(""))
        .map_err(|e| format!("{}: {e}. The file is not changed.", path.display()))?;
    let result = match command {
        Some(command) => settings::add_hooks(&mut config, tool, command),
        None => settings::remove_hooks(&mut config),
    };
    let changes =
        result.map_err(|e| format!("{}: {e}. The file is not changed.", path.display()))?;
    if changes.is_empty() {
        return Ok(None);
    }
    Ok(Some(FileEdit {
        path: path.to_path_buf(),
        before,
        after: settings::render(&config),
        changes,
    }))
}

/// Find a backup name that does not exist yet: `<file>.matricis-bak-<time>`.
fn backup_path(path: &Path) -> PathBuf {
    let stamp = chrono::Local::now().format("%Y%m%d-%H%M%S").to_string();
    let name = path
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_default();
    let mut candidate = path.with_file_name(format!("{name}.matricis-bak-{stamp}"));
    let mut number = 1;
    while candidate.exists() {
        candidate = path.with_file_name(format!("{name}.matricis-bak-{stamp}-{number}"));
        number += 1;
    }
    candidate
}

/// Write a file through a temporary file and a rename.
fn write_atomic(path: &Path, bytes: &[u8]) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)
            .map_err(|e| format!("{}: cannot create the folder: {e}", parent.display()))?;
    }
    let name = path
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_default();
    let temp = path.with_file_name(format!("{name}.matricis-tmp"));
    let result = fs::File::create(&temp)
        .and_then(|mut file| file.write_all(bytes).and_then(|()| file.sync_all()))
        .and_then(|()| fs::rename(&temp, path));
    if let Err(error) = result {
        let _ = fs::remove_file(&temp);
        return Err(format!("{}: cannot write: {error}", path.display()));
    }
    Ok(())
}

/// Apply a planned edit. Make a backup first if the file exists. Return the backup path.
pub fn apply_edit(edit: &FileEdit) -> Result<Option<PathBuf>, String> {
    let mut backup = None;
    if edit.before.is_some() {
        let target = backup_path(&edit.path);
        fs::copy(&edit.path, &target)
            .map_err(|e| format!("{}: cannot make a backup: {e}", edit.path.display()))?;
        backup = Some(target);
    }
    write_atomic(&edit.path, edit.after.as_bytes())?;
    Ok(backup)
}

/// Build the bytes of the autostart file. It starts the app without a window. The app starts the
/// daemon and the bot.
/// A path with non-ASCII characters needs UTF-16 with a byte order mark.
pub fn startup_script(app: &Path) -> Vec<u8> {
    let text = format!(
        "{VBS_TITLE}\r\nSet shell = CreateObject(\"WScript.Shell\")\r\nshell.Run \"\"\"{}\"\" --background\", 1, False\r\n",
        app.display()
    );
    if text.is_ascii() {
        text.into_bytes()
    } else {
        let mut bytes = vec![0xff, 0xfe];
        for unit in text.encode_utf16() {
            bytes.extend_from_slice(&unit.to_le_bytes());
        }
        bytes
    }
}

/// Return true if the bytes look like a Matricis autostart file.
fn is_our_startup_file(bytes: &[u8]) -> bool {
    let plain: Vec<u8> = bytes.iter().copied().filter(|b| *b != 0).collect();
    let text = String::from_utf8_lossy(&plain);
    text.contains("matricisd.exe") || text.contains("matricis-tray.exe")
}

/// Return true if two program paths name the same file. The compare ignores case and the slash form.
pub fn same_program_path(a: &str, b: &Path) -> bool {
    let norm = |text: &str| text.replace('/', "\\").to_ascii_lowercase();
    norm(a.trim()) == norm(&b.to_string_lossy())
}

/// Return the ids of the running processes whose program file is `exe`.
/// Other copies of the program (for example in a test folder) are not included.
pub fn processes_at(exe: &Path) -> Vec<u32> {
    let Some(name) = exe.file_stem().and_then(|stem| stem.to_str()) else {
        return Vec::new();
    };
    let script = format!(
        "Get-Process -Name '{name}' -ErrorAction SilentlyContinue | ForEach-Object {{ \"$($_.Id)|$($_.Path)\" }}"
    );
    let Ok(output) = std::process::Command::new("powershell")
        .args(["-NoProfile", "-NonInteractive", "-Command", &script])
        .output()
    else {
        return Vec::new();
    };
    String::from_utf8_lossy(&output.stdout)
        .lines()
        .filter_map(|line| {
            let (id, path) = line.split_once('|')?;
            same_program_path(path, exe)
                .then(|| id.trim().parse().ok())
                .flatten()
        })
        .collect()
}

/// Stop the tray programs that run from the installed path. Return true if one was running.
pub fn stop_tray(paths: &Paths) -> bool {
    let ids = processes_at(&paths.installed_tray());
    for id in &ids {
        println!("stop the running tray (process {id}) before the copy");
        let _ = std::process::Command::new("taskkill")
            .args(["/PID", &id.to_string(), "/F"])
            .output();
    }
    !ids.is_empty()
}

/// Wait until no process runs from `exe`. After `wait`, stop the remaining processes by id.
/// Return true when no process runs from `exe` at the end.
pub fn stop_processes_at(exe: &Path, wait: std::time::Duration) -> bool {
    let wait_for_exit = |limit: std::time::Duration| {
        let deadline = std::time::Instant::now() + limit;
        loop {
            let ids = processes_at(exe);
            if ids.is_empty() || std::time::Instant::now() >= deadline {
                return ids;
            }
            std::thread::sleep(std::time::Duration::from_millis(200));
        }
    };
    let left = wait_for_exit(wait);
    for id in &left {
        println!("process {id} did not exit, stop it");
        let _ = std::process::Command::new("taskkill")
            .args(["/PID", &id.to_string(), "/F"])
            .output();
    }
    left.is_empty() || wait_for_exit(std::time::Duration::from_secs(5)).is_empty()
}

/// Copy one program. Return a clear error if the target is in use.
/// A process that stopped a moment ago can still lock the file, so try again for up to 3 seconds.
fn copy_program(from: &Path, to: &Path) -> Result<(), String> {
    fs::create_dir_all(to.parent().unwrap_or(Path::new(".")))
        .map_err(|e| format!("{}: cannot create the folder: {e}", to.display()))?;
    let mut result = fs::copy(from, to);
    for _ in 0..15 {
        match &result {
            // 1224 = the file is still mapped by a process that stopped a moment ago.
            Err(error) if matches!(error.raw_os_error(), Some(32) | Some(5) | Some(1224)) => {
                std::thread::sleep(std::time::Duration::from_millis(200));
                result = fs::copy(from, to);
            }
            _ => break,
        }
    }
    result.map(|_| ()).map_err(|error| {
        // Windows error 32 = sharing violation. Error 5 = access denied (a running program).
        if matches!(error.raw_os_error(), Some(32) | Some(5) | Some(1224)) {
            format!(
                "{}: the file is in use. Run \"matricis daemon stop\", close the sessions that use it, and try again.",
                to.display()
            )
        } else {
            format!("{}: cannot copy: {error}", to.display())
        }
    })
}

fn same_file(a: &Path, b: &Path) -> bool {
    match (fs::canonicalize(a), fs::canonicalize(b)) {
        (Ok(x), Ok(y)) => x == y,
        _ => false,
    }
}

/// Check that all programs exist in the source folder. Return the list of missing names.
pub fn missing_programs(source_dir: &Path) -> Vec<&'static str> {
    PROGRAMS
        .iter()
        .copied()
        .filter(|name| !source_dir.join(name).is_file())
        .collect()
}

/// Run the install. Print each change. With `dry_run`, write nothing.
pub fn install(paths: &Paths, source_dir: &Path, dry_run: bool) -> Result<(), String> {
    let verb = |done: &'static str, planned: &'static str| if dry_run { planned } else { done };
    let missing = missing_programs(source_dir);
    if !missing.is_empty() {
        return Err(format!(
            "These programs are missing in {}: {}. Build them with \"cargo build --release\".",
            source_dir.display(),
            missing.join(", ")
        ));
    }
    // Plan all hook edits first. A malformed file stops the install here.
    let claude_command = settings::hook_command(&paths.bin_dir, Tool::ClaudeCode);
    let codex_command = settings::hook_command(&paths.bin_dir, Tool::Codex);
    let edits = [
        (
            plan_hook_file(
                &paths.claude_settings,
                Tool::ClaudeCode,
                Some(&claude_command),
            )?,
            &claude_command,
        ),
        (
            plan_hook_file(&paths.codex_hooks, Tool::Codex, Some(&codex_command))?,
            &codex_command,
        ),
    ];
    let script = startup_script(&paths.installed_tray());
    let startup = paths.startup_file();
    let startup_current = fs::read(&startup).ok();

    // (a) Programs.
    for name in PROGRAMS {
        let from = source_dir.join(name);
        let to = paths.bin_dir.join(name);
        if same_file(&from, &to) {
            println!("keep {} (already the installed program)", to.display());
            continue;
        }
        println!(
            "{} {} -> {}",
            verb("copy", "would copy"),
            from.display(),
            to.display()
        );
    }
    if !dry_run {
        let mut failures = Vec::new();
        for name in PROGRAMS {
            let from = source_dir.join(name);
            let to = paths.bin_dir.join(name);
            if same_file(&from, &to) {
                continue;
            }
            if let Err(message) = copy_program(&from, &to) {
                failures.push(message);
            }
        }
        if !failures.is_empty() {
            return Err(format!("{}\nNo hook file is changed.", failures.join("\n")));
        }
    }
    println!(
        "{} the bot in {}",
        verb("write", "would write"),
        paths.bot_dir().display()
    );
    println!(
        "{} the Start Menu entry {}",
        verb("write", "would write"),
        paths.shortcut().display()
    );
    if !dry_run {
        app_files::write_bot(&paths.bot_dir())?;
        app_files::write_shortcut(&paths.shortcut(), &paths.installed_tray())?;
    }

    // (b) Hooks.
    for (edit, command) in &edits {
        let Some(edit) = edit else { continue };
        let backup_note = if edit.before.is_some() {
            "backup first"
        } else {
            "new file"
        };
        println!(
            "{} {} ({backup_note})",
            verb("edit", "would edit"),
            edit.path.display()
        );
        for change in &edit.changes {
            println!("  {change}");
        }
        println!("  command: {command}");
        if !dry_run {
            if let Some(backup) = apply_edit(edit)? {
                println!("  backup: {}", backup.display());
            }
        }
    }
    for (path, edit) in [
        (&paths.claude_settings, &edits[0].0),
        (&paths.codex_hooks, &edits[1].0),
    ] {
        if edit.is_none() {
            println!("keep {} (hooks are already correct)", path.display());
        }
    }

    // (c) Autostart.
    if startup_current.as_deref() == Some(script.as_slice()) {
        println!("keep {} (already correct)", startup.display());
    } else {
        println!(
            "{} {} (starts {} at logon)",
            verb("write", "would write"),
            startup.display(),
            paths.installed_tray().display()
        );
        if !dry_run {
            write_atomic(&startup, &script)?;
        }
    }
    if dry_run {
        println!("Dry run: no file is changed.");
    }
    let path_would_change = std::env::var_os("MATRICIS_SKIP_PATH").is_none();
    println!(
        "{} user PATH with {}{}",
        verb("update", "would update"),
        paths.bin_dir.display(),
        if path_would_change { "" } else { " (skipped)" }
    );
    if !dry_run {
        update_user_path(&paths.bin_dir, false)?;
    }
    println!(
        "Next: run /hooks in Codex CLI to trust the new hooks. Restart open Claude Code and Codex sessions."
    );
    Ok(())
}

/// Run the uninstall. Print each change. With `dry_run`, write nothing.
pub fn uninstall(paths: &Paths, dry_run: bool) -> Result<(), String> {
    let verb = |done: &'static str, planned: &'static str| if dry_run { planned } else { done };
    let edits = [
        plan_hook_file(&paths.claude_settings, Tool::ClaudeCode, None)?,
        plan_hook_file(&paths.codex_hooks, Tool::Codex, None)?,
    ];
    for edit in edits.iter().flatten() {
        println!(
            "{} {} (backup first)",
            verb("edit", "would edit"),
            edit.path.display()
        );
        for change in &edit.changes {
            println!("  {change}");
        }
        if !dry_run {
            if let Some(backup) = apply_edit(edit)? {
                println!("  backup: {}", backup.display());
            }
        }
    }
    if edits.iter().all(Option::is_none) {
        println!("keep the hook files (no Matricis hooks found)");
    }
    for startup in [
        paths.startup_file(),
        paths.startup_dir.join(OLD_STARTUP_FILE),
    ] {
        match fs::read(&startup) {
            Ok(bytes) if is_our_startup_file(&bytes) => {
                println!("{} {}", verb("remove", "would remove"), startup.display());
                if !dry_run {
                    fs::remove_file(&startup)
                        .map_err(|e| format!("{}: cannot remove: {e}", startup.display()))?;
                }
            }
            Ok(_) => println!("keep {} (not a Matricis autostart file)", startup.display()),
            Err(_) => println!("keep {} (no autostart file found)", startup.display()),
        }
    }
    let shortcut = paths.shortcut();
    if shortcut.is_file() {
        println!("{} {}", verb("remove", "would remove"), shortcut.display());
        if !dry_run {
            fs::remove_file(&shortcut)
                .map_err(|e| format!("{}: cannot remove: {e}", shortcut.display()))?;
        }
    }
    if std::env::var_os("MATRICIS_SKIP_PATH").is_some() {
        println!("keep user PATH (MATRICIS_SKIP_PATH is set)");
    } else {
        println!(
            "{} user PATH entry {}",
            verb("remove", "would remove"),
            paths.bin_dir.display()
        );
        if !dry_run {
            update_user_path(&paths.bin_dir, true)?;
        }
    }
    if dry_run {
        println!("Dry run: no file is changed.");
    }
    println!(
        "The programs in {} and the data folder are kept. Quit Matricis in the menu of its icon.",
        paths.bin_dir.display()
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU32, Ordering};

    struct Temp(PathBuf);
    impl Temp {
        fn new() -> Self {
            static COUNT: AtomicU32 = AtomicU32::new(0);
            let nanos = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.subsec_nanos())
                .unwrap_or(0);
            let dir = std::env::temp_dir().join(format!(
                "matricis-cli-test-{}-{}-{nanos}",
                std::process::id(),
                COUNT.fetch_add(1, Ordering::SeqCst)
            ));
            fs::create_dir_all(&dir).unwrap();
            Temp(dir)
        }
    }
    impl Drop for Temp {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    const CMD: &str = "\"C:/bin/matricis-hook.exe\" claude_code";

    #[test]
    fn malformed_file_gives_error_and_no_write() {
        let temp = Temp::new();
        let path = temp.0.join("settings.json");
        fs::write(&path, "{ \"hooks\": ").unwrap();
        let result = plan_hook_file(&path, Tool::ClaudeCode, Some(CMD));
        assert!(result.unwrap_err().contains("not changed"));
        assert_eq!(fs::read_to_string(&path).unwrap(), "{ \"hooks\": ");
        let names: Vec<_> = fs::read_dir(&temp.0).unwrap().collect();
        assert_eq!(names.len(), 1);
    }

    #[test]
    fn apply_makes_backup_and_second_plan_is_empty() {
        let temp = Temp::new();
        let path = temp.0.join("settings.json");
        fs::write(&path, "{\"model\":\"opus\"}").unwrap();
        let edit = plan_hook_file(&path, Tool::ClaudeCode, Some(CMD))
            .unwrap()
            .unwrap();
        let backup = apply_edit(&edit).unwrap().unwrap();
        assert_eq!(fs::read_to_string(backup).unwrap(), "{\"model\":\"opus\"}");
        assert!(fs::read_to_string(&path)
            .unwrap()
            .contains("matricis-hook.exe"));
        assert!(plan_hook_file(&path, Tool::ClaudeCode, Some(CMD))
            .unwrap()
            .is_none());
        let removal = plan_hook_file(&path, Tool::ClaudeCode, None)
            .unwrap()
            .unwrap();
        apply_edit(&removal).unwrap();
        let text = fs::read_to_string(&path).unwrap();
        assert_eq!(
            settings::parse_config(&text).unwrap(),
            serde_json::json!({"model": "opus"})
        );
    }

    #[test]
    fn missing_file_is_created_without_backup() {
        let temp = Temp::new();
        let path = temp.0.join("sub").join("hooks.json");
        let edit = plan_hook_file(&path, Tool::Codex, Some(CMD))
            .unwrap()
            .unwrap();
        assert!(edit.before.is_none());
        assert!(apply_edit(&edit).unwrap().is_none());
        assert!(path.is_file());
    }

    #[test]
    fn paths_use_overrides_first() {
        let get = |name: &str| match name {
            "MATRICIS_BIN_DIR" => Some("D:\\b".to_owned()),
            "USERPROFILE" => Some("C:\\u".to_owned()),
            "APPDATA" => Some("C:\\a".to_owned()),
            _ => None,
        };
        let paths = Paths::from_lookup(&get).unwrap();
        assert_eq!(paths.bin_dir, PathBuf::from("D:\\b"));
        assert_eq!(
            paths.claude_settings,
            PathBuf::from("C:\\u").join(".claude").join("settings.json")
        );
        assert!(paths.startup_dir.ends_with("Startup"));
        assert!(Paths::from_lookup(&|_| None).is_err());
    }

    #[test]
    fn program_path_compare_ignores_case_and_slashes() {
        let installed = Path::new(r"C:\Users\A\matricis\bin\matricisd.exe");
        assert!(same_program_path(
            "c:/users/a/matricis/bin/MATRICISD.exe",
            installed
        ));
        assert!(!same_program_path(r"C:\Temp\bin\matricisd.exe", installed));
    }

    #[test]
    fn startup_script_starts_the_app_without_a_window() {
        let bytes = startup_script(Path::new("C:\\Users\\x\\bin\\matricis-tray.exe"));
        let text = String::from_utf8(bytes.clone()).unwrap();
        assert!(text.contains(
            "shell.Run \"\"\"C:\\Users\\x\\bin\\matricis-tray.exe\"\" --background\", 1, False"
        ));
        assert!(is_our_startup_file(&bytes));
        let wide = startup_script(Path::new("C:\\Users\\\u{e9}\\matricis-tray.exe"));
        assert_eq!(&wide[..2], &[0xff, 0xfe]);
        assert!(is_our_startup_file(&wide));
        assert!(!is_our_startup_file(b"MsgBox 1"));
    }

    #[test]
    fn path_merge_adds_once_and_removes_only_ours() {
        let bin = Path::new("C:\\Users\\x\\matricis\\bin");
        let path = r"C:\Tools;C:\Users\X\MATRICIS\BIN\;C:\Other";
        assert_eq!(add_path_entry(path, bin), path);
        assert_eq!(
            add_path_entry(r"C:\Tools", bin),
            r"C:\Tools;C:\Users\x\matricis\bin"
        );
        assert_eq!(remove_path_entry(path, bin), r"C:\Tools;C:\Other");
    }

    #[test]
    fn install_and_uninstall_handle_tray_in_temp_folder() {
        let temp = Temp::new();
        let source = temp.0.join("source");
        let bin = temp.0.join("bin");
        let startup = temp.0.join("startup");
        fs::create_dir_all(&source).unwrap();
        for name in PROGRAMS {
            fs::write(source.join(name), name).unwrap();
        }
        let paths = Paths {
            claude_settings: temp.0.join("claude.json"),
            codex_hooks: temp.0.join("codex.json"),
            startup_dir: startup.clone(),
            bin_dir: bin.clone(),
        };
        std::env::set_var("MATRICIS_SKIP_PATH", "1");
        install(&paths, &source, false).unwrap();
        assert!(bin.join("matricis-tray.exe").is_file());
        assert!(bin.join("intake").join("intake.py").is_file());
        assert_eq!(paths.shortcut().is_file(), cfg!(windows));
        assert!(startup.join(STARTUP_FILE).is_file());
        uninstall(&paths, false).unwrap();
        assert!(!startup.join(STARTUP_FILE).exists());
        assert!(!paths.shortcut().exists());
        std::env::remove_var("MATRICIS_SKIP_PATH");
    }
}
