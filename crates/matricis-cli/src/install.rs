//! Install and uninstall: programs, hooks and the autostart entry.
//!
//! The functions plan all changes first. A malformed hook file stops the run before any write.

use crate::settings::{self, Tool};
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};

/// Programs that the installer copies.
pub const PROGRAMS: [&str; 3] = ["matricisd.exe", "matricis-hook.exe", "matricis.exe"];
/// Name of the autostart file in the Startup folder.
pub const STARTUP_FILE: &str = "matricisd.vbs";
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

/// Build the bytes of the autostart file. It starts the daemon with a hidden window.
/// A path with non-ASCII characters needs UTF-16 with a byte order mark.
pub fn startup_script(daemon_exe: &Path) -> Vec<u8> {
    let exe = daemon_exe.to_string_lossy();
    let text = format!(
        "{VBS_TITLE}\r\nSet shell = CreateObject(\"WScript.Shell\")\r\nshell.Run \"\"\"{exe}\"\"\", 0, False\r\n"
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
    String::from_utf8_lossy(&plain).contains("matricisd.exe")
}

/// Copy one program. Return a clear error if the target is in use.
fn copy_program(from: &Path, to: &Path) -> Result<(), String> {
    fs::create_dir_all(to.parent().unwrap_or(Path::new(".")))
        .map_err(|e| format!("{}: cannot create the folder: {e}", to.display()))?;
    fs::copy(from, to).map(|_| ()).map_err(|error| {
        // Windows error 32 = sharing violation. Error 5 = access denied (a running program).
        if matches!(error.raw_os_error(), Some(32) | Some(5)) {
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
    let script = startup_script(&paths.installed_daemon());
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
            "{} {} (starts {} hidden at logon)",
            verb("write", "would write"),
            startup.display(),
            paths.installed_daemon().display()
        );
        if !dry_run {
            write_atomic(&startup, &script)?;
        }
    }
    if dry_run {
        println!("Dry run: no file is changed.");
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
    let startup = paths.startup_file();
    match fs::read(&startup) {
        Ok(bytes) if is_our_startup_file(&bytes) => {
            println!("{} {}", verb("remove", "would remove"), startup.display());
            if !dry_run {
                fs::remove_file(&startup)
                    .map_err(|e| format!("{}: cannot remove: {e}", startup.display()))?;
            }
        }
        Ok(_) => println!(
            "keep {} (the file does not start matricisd.exe)",
            startup.display()
        ),
        Err(_) => println!("keep {} (no autostart file found)", startup.display()),
    }
    if dry_run {
        println!("Dry run: no file is changed.");
    }
    println!(
        "The programs in {} and the configuration folder are kept. Run \"matricis daemon stop\" to stop the daemon.",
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
    fn startup_script_runs_hidden() {
        let bytes = startup_script(Path::new("C:\\Users\\x\\bin\\matricisd.exe"));
        let text = String::from_utf8(bytes.clone()).unwrap();
        assert!(text.contains("shell.Run \"\"\"C:\\Users\\x\\bin\\matricisd.exe\"\"\", 0, False"));
        assert!(is_our_startup_file(&bytes));
        let wide = startup_script(Path::new("C:\\Users\\\u{e9}\\matricisd.exe"));
        assert_eq!(&wide[..2], &[0xff, 0xfe]);
        assert!(is_our_startup_file(&wide));
        assert!(!is_our_startup_file(b"MsgBox 1"));
    }
}
