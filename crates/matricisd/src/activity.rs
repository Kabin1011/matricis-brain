//! Check that the hooks really work: compare the last hook event with the last Claude Code session.
//!
//! On 23 December 2026 the daemon got no event for a day while sessions ran, and nothing showed it.
//! This module reads only the change time of the session files of Claude Code. It never reads their content.

use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

/// The result of the file search stays valid for this time. The page asks each few seconds.
pub const CACHE: Duration = Duration::from_secs(60);
/// A session file can change without a hook, for example at the end of a turn. Ignore short differences.
const TOLERANCE_S: i64 = 15 * 60;

/// Folder where Claude Code keeps one folder for each project.
pub fn claude_projects() -> Option<PathBuf> {
    let profile = std::env::var_os("USERPROFILE").or_else(|| std::env::var_os("HOME"))?;
    Some(Path::new(&profile).join(".claude").join("projects"))
}

/// The intake bot starts Claude without hooks, in its data folder or in a temporary folder.
fn is_bot_folder(name: &str) -> bool {
    name.contains("--matricis-") || name.contains("-Temp-")
}

/// Return the change time of the newest session file, in Unix seconds.
pub fn last_session_change(projects: &Path) -> Option<i64> {
    let seconds = |time: SystemTime| Some(time.duration_since(UNIX_EPOCH).ok()?.as_secs() as i64);
    std::fs::read_dir(projects)
        .ok()?
        .flatten()
        .filter(|folder| !is_bot_folder(&folder.file_name().to_string_lossy()))
        .filter_map(|folder| std::fs::read_dir(folder.path()).ok())
        .flat_map(|files| files.flatten())
        .filter(|file| file.path().extension().is_some_and(|e| e == "jsonl"))
        .filter_map(|file| seconds(file.metadata().ok()?.modified().ok()?))
        .max()
}

/// Number of hook calls with a problem.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct HookErrors {
    /// The daemon did not get the event.
    pub lost: usize,
    /// The daemon got the event, but the hook did not wait for the answer.
    pub late: usize,
}

/// Count the lines of `hook-errors.log` that are not older than `within`.
/// The hook writes at most one line of each kind in a minute, so the real number can be higher.
pub fn hook_errors(dir: &Path, within: Duration) -> HookErrors {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_secs());
    let mut errors = HookErrors::default();
    for line in std::fs::read_to_string(dir.join("hook-errors.log"))
        .unwrap_or_default()
        .lines()
    {
        let mut words = line.split_whitespace();
        let time = words.next().and_then(|word| word.parse::<u64>().ok());
        if time.is_none_or(|at| now.saturating_sub(at) > within.as_secs()) {
            continue;
        }
        if words.any(|word| word == "kind=late") {
            errors.late += 1;
        } else {
            errors.lost += 1;
        }
    }
    errors
}

/// Compare the two times. `missing` means: a session ran, and Matricis did not get its events.
pub fn recording(last_event: Option<i64>, last_session: Option<i64>) -> Value {
    let missing = last_session.is_some_and(|s| s > last_event.unwrap_or(0) + TOLERANCE_S);
    json!({"missing": missing, "last_event": last_event, "last_session": last_session})
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn missing_events_are_found() {
        assert_eq!(recording(Some(1000), Some(1100))["missing"], false);
        assert_eq!(recording(Some(1000), Some(5000))["missing"], true);
        assert_eq!(recording(None, Some(5000))["missing"], true);
        assert_eq!(recording(None, None)["missing"], false);
        assert_eq!(recording(Some(5000), Some(1000))["missing"], false);
    }

    #[test]
    fn only_real_sessions_count() {
        let root = std::env::temp_dir().join(format!("matricisd-activity-{}", std::process::id()));
        let write = |folder: &str, file: &str| {
            std::fs::create_dir_all(root.join(folder)).unwrap();
            std::fs::write(root.join(folder).join(file), "x").unwrap();
        };
        write("C--Users-a--matricis-intake-source", "1.jsonl");
        write("C--Users-a-AppData-Local-Temp-tmp1", "1.jsonl");
        write("C--Users-a-project", "notes.txt");
        assert_eq!(last_session_change(&root), None);
        write("C--Users-a-project", "1.jsonl");
        assert!(last_session_change(&root).unwrap() > 1_000_000);
        std::fs::remove_dir_all(&root).unwrap();
        assert_eq!(last_session_change(&root), None);
    }
}
