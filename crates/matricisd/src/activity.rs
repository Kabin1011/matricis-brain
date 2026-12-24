//! Check that the hooks really work: compare the last hook event with the last Claude Code session.
//!
//! On 23 December 2026 the daemon got no event for a day while sessions ran, and nothing showed it.
//! This module reads the change time of the session files of Claude Code. For the newest files, it also reads the
//! time of the last message, because a different program can change the time of an old file. It keeps no content.

use serde_json::{json, Value};
use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

/// The result of the file search stays valid for this time. The page asks each few seconds.
pub const CACHE: Duration = Duration::from_secs(60);
/// A session file can change without a hook, for example at the end of a turn. Ignore short differences.
const TOLERANCE_S: i64 = 15 * 60;
/// Size of the part at the end of a session file that has the time of the last message.
const TAIL_BYTES: u64 = 64 * 1024;

/// Folder where Claude Code keeps one folder for each project.
pub fn claude_projects() -> Option<PathBuf> {
    let profile = std::env::var_os("USERPROFILE").or_else(|| std::env::var_os("HOME"))?;
    Some(Path::new(&profile).join(".claude").join("projects"))
}

/// The intake bot starts Claude without hooks, in its data folder or in a temporary folder.
fn is_bot_folder(name: &str) -> bool {
    name.contains("--matricis-") || name.contains("-Temp-")
}

/// Return the time of the last message in a session file. Return `None` when the end of the file has no such time.
fn last_message(path: &Path) -> Option<i64> {
    const KEY: &str = "\"timestamp\":\"";
    let mut file = File::open(path).ok()?;
    let size = file.metadata().ok()?.len();
    file.seek(SeekFrom::Start(size.saturating_sub(TAIL_BYTES)))
        .ok()?;
    let mut tail = Vec::new();
    file.read_to_end(&mut tail).ok()?;
    let tail = String::from_utf8_lossy(&tail);
    tail.match_indices(KEY)
        .filter_map(|(at, _)| tail[at + KEY.len()..].split('"').next())
        .filter_map(|text| chrono::DateTime::parse_from_rfc3339(text).ok())
        .map(|time| time.timestamp())
        .max()
}

/// Return the time of the newest session, in Unix seconds. A file without a readable time counts with its change
/// time: a false alarm is better than a loss that nobody sees.
pub fn last_session_change(projects: &Path) -> Option<i64> {
    let seconds = |time: SystemTime| Some(time.duration_since(UNIX_EPOCH).ok()?.as_secs() as i64);
    let mut files: Vec<(i64, PathBuf)> = std::fs::read_dir(projects)
        .ok()?
        .flatten()
        .filter(|folder| !is_bot_folder(&folder.file_name().to_string_lossy()))
        .filter_map(|folder| std::fs::read_dir(folder.path()).ok())
        .flat_map(|files| files.flatten())
        .filter(|file| file.path().extension().is_some_and(|e| e == "jsonl"))
        .filter_map(|file| {
            Some((
                seconds(file.metadata().ok()?.modified().ok()?)?,
                file.path(),
            ))
        })
        .collect();
    files.sort_unstable_by(|a, b| b.cmp(a));
    let mut newest = None;
    for (changed, path) in files {
        // A message is not newer than the change of its file, so the files after this one cannot be newer.
        if newest.is_some_and(|time| time >= changed) {
            break;
        }
        newest = newest.max(Some(last_message(&path).unwrap_or(changed).min(changed)));
    }
    newest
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
    fn a_new_change_time_of_an_old_session_is_no_session() {
        let root = std::env::temp_dir().join(format!("matricisd-old-{}", std::process::id()));
        std::fs::create_dir_all(root.join("C--a")).unwrap();
        let write = |file: &str, text: &str| {
            std::fs::write(root.join("C--a").join(file), text).unwrap();
        };
        let line = |time: &str| {
            format!("{{\"message\":\"say \\\"timestamp\\\":\\\"2026-12-24T09:00:00Z\\\"\",\"timestamp\":\"{time}\"}}\n")
        };
        let at = |time: &str| {
            Some(
                chrono::DateTime::parse_from_rfc3339(time)
                    .unwrap()
                    .timestamp(),
            )
        };
        // All files have the change time of now. Only the time of the last message counts.
        write("old.jsonl", &line("2020-12-08T10:00:00.123Z"));
        assert_eq!(last_session_change(&root), at("2020-12-08T10:00:00Z"));
        let long = "x".repeat(TAIL_BYTES as usize);
        let two = format!(
            "{long}{}{}",
            line("2020-12-09T10:00:00Z"),
            line("2020-12-10T10:00:00Z")
        );
        write("resumed.jsonl", &two);
        assert_eq!(last_session_change(&root), at("2020-12-10T10:00:00Z"));
        // Without a readable time, the change time counts, so that a real loss stays visible.
        write(
            "other.jsonl",
            &format!("{}{long}", line("2020-12-08T10:00:00Z")),
        );
        assert!(last_session_change(&root) > at("2026-01-01T00:00:00Z"));
        std::fs::remove_dir_all(&root).unwrap();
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
