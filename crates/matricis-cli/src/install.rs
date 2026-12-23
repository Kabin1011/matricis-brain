//! Install and uninstall: programs, hooks, the Start Menu entry and the start at logon.
//!
//! The functions plan all changes first. A malformed hook file stops the run before any write.
//! `setup` stops the old version before the install and starts the new one after it.

use crate::app_files;
use crate::hook_files::{apply_edit, plan_hook_file, FileEdit};
use crate::settings::{self, Tool};
use crate::user_path;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

/// Programs that the installer copies.
pub const PROGRAMS: [&str; 4] = [
    "matricisd.exe",
    "matricis-hook.exe",
    "matricis.exe",
    "matricis-tray.exe",
];
/// Scripts of older versions in the Startup folder. Windows removes VBScript in a later version.
const OLD_STARTUP_FILES: [&str; 2] = ["matricisd.vbs", "matricis.vbs"];
/// A program that ran during the install keeps its file under a name with this part.
const ASIDE: &str = ".old-";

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

    /// Entry in the Startup folder. It starts the app without a window.
    pub fn startup_file(&self) -> PathBuf {
        self.startup_dir.join(app_files::SHORTCUT)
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

/// True for a test: change files only. Do not change PATH, and do not start or stop a program.
pub fn files_only() -> bool {
    std::env::var_os("MATRICIS_SKIP_PATH").is_some()
}

/// Return true if the bytes look like a Matricis autostart script.
fn is_our_script(bytes: &[u8]) -> bool {
    let plain: Vec<u8> = bytes.iter().copied().filter(|b| *b != 0).collect();
    let text = String::from_utf8_lossy(&plain);
    text.contains("matricisd.exe") || text.contains("matricis-tray.exe")
}

/// The autostart scripts of older versions that are in the Startup folder.
fn old_scripts(paths: &Paths) -> Vec<PathBuf> {
    OLD_STARTUP_FILES
        .iter()
        .map(|name| paths.startup_dir.join(name))
        .filter(|path| fs::read(path).is_ok_and(|bytes| is_our_script(&bytes)))
        .collect()
}

/// True if Windows refuses the write because a process uses the file. 32 = sharing violation,
/// 5 = access denied (a running program), 1224 = a process that stopped a moment ago has the file mapped.
fn is_in_use(error: &std::io::Error) -> bool {
    matches!(error.raw_os_error(), Some(32 | 5 | 1224))
}

/// Copy one program. An agent session can run the hook or the MCP server at each moment, and Windows
/// then locks the file. Try again for one second. Then give the old file a different name: Windows
/// permits this for a running program.
pub fn copy_program(from: &Path, to: &Path) -> Result<(), String> {
    let text = |error: std::io::Error| format!("{}: cannot copy: {error}", to.display());
    if let Some(folder) = to.parent() {
        fs::create_dir_all(folder).map_err(text)?;
    }
    for _ in 0..5 {
        match fs::copy(from, to) {
            Err(error) if is_in_use(&error) => std::thread::sleep(Duration::from_millis(200)),
            result => return result.map(|_| ()).map_err(text),
        }
    }
    let stamp = chrono::Utc::now().timestamp_millis();
    let mut aside = to.as_os_str().to_owned();
    aside.push(format!("{ASIDE}{stamp}"));
    fs::rename(to, &aside).map_err(text)?;
    fs::copy(from, to).map(|_| ()).map_err(|error| {
        let _ = fs::rename(&aside, to);
        text(error)
    })
}

/// Delete the files that `copy_program` moved aside. A file that a process still uses stays until the next install.
fn remove_aside(bin_dir: &Path) {
    for entry in fs::read_dir(bin_dir).into_iter().flatten().flatten() {
        if entry.file_name().to_string_lossy().contains(ASIDE) {
            let _ = fs::remove_file(entry.path());
        }
    }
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

/// Print one step of the work. Return true if the caller must do it now.
struct Steps {
    dry_run: bool,
}

impl Steps {
    fn next(&self, verb: &str, rest: &str) -> bool {
        let would = if self.dry_run { "would " } else { "" };
        println!("{would}{verb} {rest}");
        !self.dry_run
    }

    fn edit(&self, edit: &FileEdit) -> Result<(), String> {
        let note = if edit.before.is_some() {
            "backup first"
        } else {
            "new file"
        };
        let now = self.next("edit", &format!("{} ({note})", edit.path.display()));
        for change in &edit.changes {
            println!("  {change}");
        }
        if now {
            if let Some(backup) = apply_edit(edit)? {
                println!("  backup: {}", backup.display());
            }
        }
        Ok(())
    }

    fn remove(&self, path: &Path) -> Result<(), String> {
        if path.is_file() && self.next("remove", &path.display().to_string()) {
            fs::remove_file(path).map_err(|e| format!("{}: cannot remove: {e}", path.display()))?;
        }
        Ok(())
    }

    fn user_path(&self, bin_dir: &Path, remove: bool) -> Result<(), String> {
        let verb = if remove { "remove from" } else { "add to" };
        if !files_only() && self.next(verb, &format!("the user PATH: {}", bin_dir.display())) {
            user_path::update(bin_dir, remove)?;
        }
        Ok(())
    }

    fn end(&self) {
        if self.dry_run {
            println!("Dry run: no file is changed.");
        }
    }
}

/// Run the install. Print each change. With `dry_run`, write nothing.
pub fn install(paths: &Paths, source_dir: &Path, dry_run: bool) -> Result<(), String> {
    let missing = missing_programs(source_dir);
    if !missing.is_empty() {
        return Err(format!(
            "These programs are missing in {}: {}. Build them with \"cargo build --release\".",
            source_dir.display(),
            missing.join(", ")
        ));
    }
    // Plan all hook edits first. A malformed file stops the install here.
    let hooks = [
        (&paths.claude_settings, Tool::ClaudeCode),
        (&paths.codex_hooks, Tool::Codex),
    ];
    let mut edits = Vec::new();
    for (path, tool) in hooks {
        let command = settings::hook_command(&paths.bin_dir, tool);
        edits.push((path, plan_hook_file(path, tool, Some(&command))?));
    }

    let steps = Steps { dry_run };
    if !dry_run {
        remove_aside(&paths.bin_dir);
    }
    for name in PROGRAMS {
        let (from, to) = (source_dir.join(name), paths.bin_dir.join(name));
        if same_file(&from, &to) {
            println!("keep {} (already the installed program)", to.display());
        } else if steps.next("copy", &format!("{} -> {}", from.display(), to.display())) {
            copy_program(&from, &to)?;
        }
    }
    if steps.next(
        "write",
        &format!("the bot in {}", paths.bot_dir().display()),
    ) {
        app_files::write_bot(&paths.bot_dir())?;
    }
    let app = paths.installed_tray();
    for (link, arguments, name) in [
        (paths.shortcut(), "", "the Start Menu entry"),
        (paths.startup_file(), "--background", "the start at logon"),
    ] {
        if steps.next("write", &format!("{name} {}", link.display())) {
            app_files::write_shortcut(&link, &app, arguments)?;
        }
    }
    for script in old_scripts(paths) {
        steps.remove(&script)?;
    }
    for (path, edit) in &edits {
        match edit {
            Some(edit) => steps.edit(edit)?,
            None => println!("keep {} (hooks are already correct)", path.display()),
        }
    }
    steps.user_path(&paths.bin_dir, false)?;
    steps.end();
    if edits[1].1.is_some() {
        println!("Next: run /hooks in Codex CLI to trust the new hooks.");
    }
    if edits.iter().any(|(_, edit)| edit.is_some()) {
        println!("Restart the open Claude Code and Codex sessions.");
    }
    Ok(())
}

/// Run the uninstall. Print each change. With `dry_run`, write nothing.
pub fn uninstall(paths: &Paths, dry_run: bool) -> Result<(), String> {
    let steps = Steps { dry_run };
    let edits = [
        plan_hook_file(&paths.claude_settings, Tool::ClaudeCode, None)?,
        plan_hook_file(&paths.codex_hooks, Tool::Codex, None)?,
    ];
    if edits.iter().all(Option::is_none) {
        println!("keep the hook files (no Matricis hooks found)");
    }
    for edit in edits.iter().flatten() {
        steps.edit(edit)?;
    }
    for link in [paths.startup_file(), paths.shortcut()] {
        steps.remove(&link)?;
    }
    for script in old_scripts(paths) {
        steps.remove(&script)?;
    }
    steps.user_path(&paths.bin_dir, true)?;
    steps.end();
    println!(
        "The programs in {} and the data folder are kept. Quit Matricis in the menu of its icon.",
        paths.bin_dir.display()
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::test_folder::Temp;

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
        assert_ne!(paths.startup_file(), paths.shortcut());
        assert!(Paths::from_lookup(&|_| None).is_err());
    }

    #[test]
    fn only_our_scripts_are_removed() {
        let temp = Temp::new();
        let paths = Paths {
            claude_settings: temp.0.join("c"),
            codex_hooks: temp.0.join("x"),
            startup_dir: temp.0.clone(),
            bin_dir: temp.0.join("bin"),
        };
        let wide: Vec<u8> = "shell.Run \"matricis-tray.exe\""
            .encode_utf16()
            .flat_map(u16::to_le_bytes)
            .collect();
        fs::write(temp.0.join("matricisd.vbs"), wide).unwrap();
        fs::write(temp.0.join("matricis.vbs"), "MsgBox 1").unwrap();
        assert_eq!(old_scripts(&paths), [temp.0.join("matricisd.vbs")]);
    }

    #[test]
    fn a_program_that_runs_does_not_stop_the_copy() {
        let temp = Temp::new();
        let (from, to) = (temp.0.join("new.exe"), temp.0.join("bin").join("a.exe"));
        fs::write(&from, "new").unwrap();
        fs::create_dir_all(temp.0.join("bin")).unwrap();
        fs::write(&to, "old").unwrap();
        #[cfg(windows)]
        let lock = {
            use std::os::windows::fs::OpenOptionsExt;
            // FILE_SHARE_READ | FILE_SHARE_DELETE, as for a running program.
            let mut options = fs::OpenOptions::new();
            options.read(true).share_mode(5).open(&to).unwrap()
        };
        copy_program(&from, &to).unwrap();
        assert_eq!(fs::read_to_string(&to).unwrap(), "new");
        #[cfg(windows)]
        drop(lock);
        remove_aside(&temp.0.join("bin"));
        assert_eq!(fs::read_dir(temp.0.join("bin")).unwrap().count(), 1);
    }
}
