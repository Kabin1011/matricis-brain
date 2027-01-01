//! Parts of the app that are not programs: the bot and the shortcuts.

use std::fs;
use std::path::Path;

macro_rules! bot_files {
    ($($name:literal),+ $(,)?) => {
        [$(($name, include_str!(concat!("../../../proto/intake/", $name)))),+]
    };
}

/// The Telegram bot. It is a Python program. The app starts it with the Python of the user.
pub const BOT_FILES: [(&str, &str); 35] = bot_files![
    "agents.py",
    "board.py",
    "bot.example.json",
    "cards.py",
    "claude_cli.py",
    "codex_cli.py",
    "combine.py",
    "desk.py",
    "discover.py",
    "english.py",
    "errands.py",
    "form.html",
    "form.js",
    "forms.json",
    "forms.py",
    "gather.py",
    "handoff.py",
    "intake.py",
    "live.py",
    "live_cli.py",
    "model.py",
    "notion.py",
    "notion_guard.py",
    "orchestrator.py",
    "pipeline.py",
    "places.py",
    "questions.py",
    "repeats.py",
    "repo.py",
    "sessions.py",
    "store.py",
    "talk.py",
    "telegram.py",
    "telegram_api.py",
    "verify.py",
];

pub const SHORTCUT: &str = "Matricis.lnk";
/// A different name, so that a search in the Start Menu does not find two entries "Matricis".
pub const LOGON_SHORTCUT: &str = "Matricis at logon.lnk";

/// Write the files of the bot into `dir`.
pub fn write_bot(dir: &Path) -> Result<(), String> {
    fs::create_dir_all(dir).map_err(|e| format!("{}: cannot create: {e}", dir.display()))?;
    for (name, text) in BOT_FILES {
        let path = dir.join(name);
        fs::write(&path, text).map_err(|e| format!("{}: cannot write: {e}", path.display()))?;
    }
    Ok(())
}

/// Make a shortcut to the app. The paths go through environment variables, so no character in a
/// path can change the script.
#[cfg(windows)]
pub fn write_shortcut(link: &Path, program: &Path, arguments: &str) -> Result<(), String> {
    const SCRIPT: &str = "$ErrorActionPreference = 'Stop'; \
        $s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:MATRICIS_LINK); \
        $s.TargetPath = $env:MATRICIS_PROGRAM; \
        $s.Arguments = $env:MATRICIS_ARGUMENTS; \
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
        .env("MATRICIS_ARGUMENTS", arguments)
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
pub fn write_shortcut(_link: &Path, _program: &Path, _arguments: &str) -> Result<(), String> {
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

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    fn temp(name: &str) -> PathBuf {
        let dir =
            std::env::temp_dir().join(format!("matricis-files-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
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
