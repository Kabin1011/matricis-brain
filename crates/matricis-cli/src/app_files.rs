//! Parts of the app that are not programs: the bot, the Start Menu entry and the data folder.

use std::fs;
use std::path::{Path, PathBuf};

macro_rules! bot_files {
    ($($name:literal),+ $(,)?) => {
        [$(($name, include_str!(concat!("../../../proto/intake/", $name)))),+]
    };
}

/// The Telegram bot. It is a Python program. The app starts it with the Python of the user.
pub const BOT_FILES: [(&str, &str); 17] = bot_files![
    "agents.py",
    "bot.example.json",
    "browser.py",
    "cards.py",
    "claude_cli.py",
    "codex_cli.py",
    "discover.py",
    "form.html",
    "forms.py",
    "intake.py",
    "model.py",
    "pipeline.py",
    "repeats.py",
    "repo.py",
    "rpi.py",
    "store.py",
    "telegram.py",
];

pub const SHORTCUT: &str = "Matricis.lnk";

/// Write the files of the bot into `dir`.
pub fn write_bot(dir: &Path) -> Result<(), String> {
    fs::create_dir_all(dir).map_err(|e| format!("{}: cannot create: {e}", dir.display()))?;
    for (name, text) in BOT_FILES {
        let path = dir.join(name);
        fs::write(&path, text).map_err(|e| format!("{}: cannot write: {e}", path.display()))?;
    }
    Ok(())
}

/// Make the Start Menu entry. The paths go through environment variables, so no character in a
/// path can change the script.
#[cfg(windows)]
pub fn write_shortcut(link: &Path, program: &Path) -> Result<(), String> {
    const SCRIPT: &str = "$ErrorActionPreference = 'Stop'; \
        $s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:MATRICIS_LINK); \
        $s.TargetPath = $env:MATRICIS_PROGRAM; \
        $s.WorkingDirectory = Split-Path $env:MATRICIS_PROGRAM; \
        $s.Description = 'Tasks, Telegram bot and session events'; $s.Save()";
    if let Some(folder) = link.parent() {
        fs::create_dir_all(folder)
            .map_err(|e| format!("{}: cannot create: {e}", folder.display()))?;
    }
    let output = std::process::Command::new("powershell")
        .args(["-NoProfile", "-NonInteractive", "-Command", SCRIPT])
        .env("MATRICIS_LINK", link)
        .env("MATRICIS_PROGRAM", program)
        .output()
        .map_err(|e| format!("Cannot run PowerShell: {e}"))?;
    if output.status.success() {
        return Ok(());
    }
    Err(format!(
        "{}: cannot write: {}",
        link.display(),
        String::from_utf8_lossy(&output.stderr).trim()
    ))
}

#[cfg(not(windows))]
pub fn write_shortcut(_link: &Path, _program: &Path) -> Result<(), String> {
    Ok(())
}

/// True if Windows gives this process a private copy of AppData. This applies to all programs that
/// a Store app starts, for example a terminal inside the Claude desktop app. An install from there
/// would write files that no other program can see, and would move the wrong copy of the data.
///
/// The process has no package name in this case, so `GetCurrentPackageFullName` does not help.
/// The real path of a new file shows the private copy.
pub fn has_private_appdata(appdata: &Path) -> Result<bool, String> {
    let probe = appdata.join(format!("matricis-probe-{}.tmp", std::process::id()));
    let real = fs::write(&probe, "").and_then(|()| fs::canonicalize(&probe));
    let _ = fs::remove_file(&probe);
    real.map(|path| is_private_copy(&path.to_string_lossy()))
        .map_err(|e| format!("Cannot examine {}: {e}", appdata.display()))
}

fn is_private_copy(path: &str) -> bool {
    let path = path.to_ascii_lowercase();
    path.contains("\\packages\\") && path.contains("\\localcache\\")
}

/// Folder of the data before version 0.0.2, and the folder now. `None` when a variable is missing,
/// or when `MATRICIS_HOME` selects the folder.
pub fn data_folders(get: &dyn Fn(&str) -> Option<String>) -> Option<(PathBuf, PathBuf)> {
    if get("MATRICIS_HOME").is_some_and(|home| !home.is_empty()) {
        return None;
    }
    let old = PathBuf::from(get("APPDATA").filter(|value| !value.is_empty())?).join("matricis");
    let new = matricisd::config::config_dir(None, get("USERPROFILE").as_deref())?;
    Some((old, new))
}

/// True if the data is still in the old folder.
pub fn must_move(old: &Path, new: &Path) -> bool {
    old.join("matricis.db").is_file() && !new.join("matricis.db").exists()
}

/// Move the data to the new folder. Return false when there is nothing to move.
/// The daemon must be off. A rename in one volume moves all files or none.
pub fn move_data(old: &Path, new: &Path) -> Result<bool, String> {
    if !must_move(old, new) {
        return Ok(false);
    }
    let error = |e: std::io::Error| {
        format!(
            "Cannot move the data from {} to {}: {e}",
            old.display(),
            new.display()
        )
    };
    if new.exists() {
        // A program that started early left a folder without a database. Keep its files.
        let stamp = chrono::Local::now().format("%Y%m%d-%H%M%S");
        let aside = new.with_file_name(format!("app-without-data-{stamp}"));
        fs::rename(new, aside).map_err(error)?;
    }
    if let Some(parent) = new.parent() {
        fs::create_dir_all(parent).map_err(error)?;
    }
    fs::rename(old, new).map_err(error)?;
    Ok(true)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp(name: &str) -> PathBuf {
        let dir =
            std::env::temp_dir().join(format!("matricis-files-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn data_moves_one_time_and_never_replaces_data() {
        let root = temp("move");
        let (old, new) = (root.join("old"), root.join("profile").join("app"));
        assert!(!move_data(&old, &new).unwrap(), "nothing to move");
        fs::create_dir_all(&old).unwrap();
        fs::write(old.join("matricis.db"), "data").unwrap();
        fs::write(old.join("token"), "t").unwrap();
        fs::create_dir_all(&new).unwrap();
        fs::write(new.join("token"), "early").unwrap();
        assert!(move_data(&old, &new).unwrap());
        assert_eq!(fs::read_to_string(new.join("token")).unwrap(), "t");
        assert!(!old.exists());
        let aside = fs::read_dir(root.join("profile")).unwrap().count();
        assert_eq!(aside, 2, "the early folder stays under a different name");

        fs::create_dir_all(&old).unwrap();
        fs::write(old.join("matricis.db"), "other").unwrap();
        assert!(!move_data(&old, &new).unwrap());
        assert_eq!(fs::read_to_string(new.join("matricis.db")).unwrap(), "data");
        fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn a_private_copy_is_found_from_the_real_path() {
        assert!(is_private_copy(
            r"\\?\C:\Users\u\AppData\Local\Packages\Claude_x\LocalCache\Roaming\p.tmp"
        ));
        assert!(!is_private_copy(r"\\?\C:\Users\u\AppData\Roaming\p.tmp"));
        assert!(!is_private_copy(r"\\?\D:\packages\Roaming\p.tmp"));
        let folder = temp("probe");
        assert!(!has_private_appdata(&folder).unwrap());
        assert_eq!(fs::read_dir(&folder).unwrap().count(), 0, "no file stays");
        assert!(has_private_appdata(&folder.join("missing")).is_err());
        fs::remove_dir_all(&folder).unwrap();
    }

    #[test]
    fn data_folders_follow_the_environment() {
        let get = |home: &'static str| {
            move |name: &str| match name {
                "MATRICIS_HOME" => Some(home.to_owned()),
                "APPDATA" => Some("a".to_owned()),
                "USERPROFILE" => Some("u".to_owned()),
                _ => None,
            }
        };
        let (old, new) = data_folders(&get("")).unwrap();
        assert_eq!(old, Path::new("a").join("matricis"));
        assert_eq!(new, Path::new("u").join(".matricis").join("app"));
        assert!(data_folders(&get("x")).is_none());
    }

    #[test]
    fn the_bot_has_all_its_modules() {
        let dir = temp("bot");
        write_bot(&dir).unwrap();
        for (name, text) in BOT_FILES.iter().filter(|(name, _)| name.ends_with(".py")) {
            for line in text.lines().filter(|line| !line.starts_with(' ')) {
                let mut words = line.split_whitespace();
                if !matches!(words.next(), Some("import" | "from")) {
                    continue;
                }
                let module = format!("{}.py", words.next().unwrap_or(""));
                let source = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../proto/intake");
                assert!(
                    !source.join(&module).is_file() || dir.join(&module).is_file(),
                    "{name} needs {module}"
                );
            }
        }
        fs::remove_dir_all(&dir).unwrap();
    }
}
