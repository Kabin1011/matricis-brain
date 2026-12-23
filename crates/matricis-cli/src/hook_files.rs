//! Edit the hook files of Claude Code and Codex. Plan first, make a backup, then write.

use crate::settings::{self, Tool};
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};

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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::test_folder::Temp;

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
}
