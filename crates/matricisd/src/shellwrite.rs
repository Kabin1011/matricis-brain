//! Detection of shell writes with a git snapshot.
//!
//! A shell tool can change files. The hooks do not name those files. The daemon takes a snapshot of
//! the worktree before and after the tool call. The difference gives the changed paths.
//!
//! A snapshot has the paths that `git status` lists, each with file size and modified time.
//! The code never reads file content. The git call has a time limit. If git is slow or fails,
//! the snapshot is `None` and the daemon skips detection (fail open).
//!
//! Known limits:
//! - Git does not list ignored files. A write to an ignored file is not found.
//! - A file that a command changes and then commits or reverts is not found.
//! - A repo with more than `MAX_SNAPSHOT_PATHS` changed paths gets no snapshot.

use chrono::{DateTime, Duration as ChronoDuration, Utc};
use std::collections::{BTreeMap, HashMap};
use std::io::Read;
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc;
use std::time::{Duration, Instant, UNIX_EPOCH};

/// Time limit for one git call.
pub const GIT_TIMEOUT: Duration = Duration::from_millis(150);
/// A snapshot with more paths than this is not used.
pub const MAX_SNAPSHOT_PATHS: usize = 3000;
/// The daemon handles at most this number of changed paths for one tool call.
pub const MAX_CHANGED_PATHS: usize = 200;
/// Maximum size of the git output in bytes.
const MAX_GIT_OUTPUT: u64 = 4 * 1024 * 1024;
/// A session keeps at most this number of open snapshots.
const MAX_KEPT_PER_SESSION: usize = 8;
/// A snapshot older than this is dropped.
const KEEP_MAX_AGE_MIN: i64 = 30;
/// Maximum number of sessions in the store.
const MAX_SESSIONS: usize = 64;
/// Tool names that run a shell command (lower case).
const SHELL_TOOLS: &[&str] = &[
    "bash",
    "powershell",
    "shell",
    "local_shell",
    "shell_command",
    "exec_command",
    "exec",
    "container.exec",
    "unified_exec",
];

/// Return true if the tool runs a shell command.
pub fn is_shell_tool(name: &str) -> bool {
    SHELL_TOOLS.contains(&name.to_lowercase().as_str())
}

/// Size and modified time of one file. The modified time is in nanoseconds since the epoch.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FileStat {
    pub size: u64,
    pub modified_ns: i128,
}

/// Paths that git lists. A value of `None` means that the file does not exist (deleted).
pub type Snapshot = BTreeMap<String, Option<FileStat>>;

/// Return the paths that are new in `after`, or that have another size or modified time.
/// The result is sorted. A path that is only in `before` is not a write.
pub fn diff(before: &Snapshot, after: &Snapshot) -> Vec<String> {
    after
        .iter()
        .filter(|(path, stat)| before.get(*path) != Some(*stat))
        .map(|(path, _)| path.clone())
        .collect()
}

/// Read the paths from the output of `git status --porcelain=v1 -z`.
/// An entry is `XY path`. For a rename or a copy, the next field is the old path. It is skipped.
pub fn parse_status(output: &[u8]) -> Vec<String> {
    let mut paths = Vec::new();
    let mut fields = output.split(|b| *b == 0);
    while let Some(entry) = fields.next() {
        if entry.len() < 4 || entry[2] != b' ' {
            continue;
        }
        let (x, y) = (entry[0], entry[1]);
        if x == b'!' && y == b'!' {
            continue;
        }
        if matches!(x, b'R' | b'C') || matches!(y, b'R' | b'C') {
            fields.next();
        }
        paths.push(String::from_utf8_lossy(&entry[3..]).into_owned());
    }
    paths
}

/// Read size and modified time of a path. Return `None` if the path does not exist.
fn stat_path(worktree: &Path, rel: &str) -> Option<FileStat> {
    let meta = std::fs::symlink_metadata(worktree.join(rel)).ok()?;
    let modified_ns = meta
        .modified()
        .ok()
        .and_then(|time| time.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos() as i128)
        .unwrap_or(0);
    Some(FileStat {
        size: meta.len(),
        modified_ns,
    })
}

/// Run `git status` in the worktree. Return `None` on any problem, and at the latest after `timeout`.
fn run_git_status(worktree: &Path, timeout: Duration) -> Option<Vec<u8>> {
    let mut command = Command::new("git");
    command
        .arg("--no-optional-locks")
        .arg("-C")
        .arg(worktree)
        .args([
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--no-renames",
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        // CREATE_NO_WINDOW: do not open a console window.
        command.creation_flags(0x0800_0000);
    }
    output_within(command, timeout)
}

/// Threads that wait for a git process, also after its time limit.
static WAITING: AtomicUsize = AtomicUsize::new(0);
/// With so many processes at the same time, git hangs. Do not start more of them.
const MAX_WAITING: usize = 16;

/// Return the output of a program, or `None` after `timeout`.
///
/// A different thread does the work. On Windows, `git.exe` in PATH starts the real git as a child.
/// A kill ends only the first process, and the child keeps the output pipe open. A wait for the
/// end of the pipe then takes as long as git, and the hook gets no answer in time.
fn output_within(command: Command, timeout: Duration) -> Option<Vec<u8>> {
    if WAITING.load(Ordering::Relaxed) >= MAX_WAITING {
        return None;
    }
    let deadline = Instant::now() + timeout;
    let (sender, receiver) = mpsc::channel();
    WAITING.fetch_add(1, Ordering::Relaxed);
    std::thread::spawn(move || {
        let output = read_output(command, deadline);
        WAITING.fetch_sub(1, Ordering::Relaxed);
        let _ = sender.send(output);
    });
    receiver.recv_timeout(timeout).ok().flatten()
}

fn read_output(mut command: Command, deadline: Instant) -> Option<Vec<u8>> {
    let mut child = command.spawn().ok()?;
    let stdout = child.stdout.take()?;
    let reader = std::thread::spawn(move || {
        let mut buffer = Vec::new();
        let _ = stdout.take(MAX_GIT_OUTPUT).read_to_end(&mut buffer);
        buffer
    });
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                let output = reader.join().ok()?;
                return status.success().then_some(output);
            }
            Ok(None) if Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(1));
            }
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                let _ = reader.join();
                return None;
            }
        }
    }
}

/// Take a snapshot of the worktree. Return `None` if git is slow, fails or lists too many paths.
pub fn take_snapshot(worktree: &Path, timeout: Duration) -> Option<Snapshot> {
    let output = run_git_status(worktree, timeout)?;
    let paths = parse_status(&output);
    if paths.len() > MAX_SNAPSHOT_PATHS {
        return None;
    }
    Some(
        paths
            .into_iter()
            .map(|path| {
                let stat = stat_path(worktree, &path);
                (path, stat)
            })
            .collect(),
    )
}

/// One snapshot that waits for the PostToolUse of its tool call.
#[derive(Debug, Clone)]
struct Stored {
    use_id: Option<String>,
    taken_at: DateTime<Utc>,
    /// `None` if the snapshot failed. The PostToolUse then skips detection.
    snapshot: Option<Snapshot>,
}

/// Snapshots from PreToolUse, for each session. They wait for the matching PostToolUse.
#[derive(Debug, Default)]
pub struct SnapshotStore {
    by_session: HashMap<String, Vec<Stored>>,
}

impl SnapshotStore {
    pub fn new() -> Self {
        Self::default()
    }

    /// Keep a snapshot (or a failed snapshot as `None`) for a tool call.
    pub fn put(
        &mut self,
        key: &str,
        use_id: Option<&str>,
        taken_at: DateTime<Utc>,
        snapshot: Option<Snapshot>,
    ) {
        let limit = taken_at - ChronoDuration::minutes(KEEP_MAX_AGE_MIN);
        // Drop old data. This also frees the sessions that never ended.
        for list in self.by_session.values_mut() {
            list.retain(|item| item.taken_at > limit);
        }
        self.by_session.retain(|_, list| !list.is_empty());
        if self.by_session.len() >= MAX_SESSIONS && !self.by_session.contains_key(key) {
            return;
        }
        let list = self.by_session.entry(key.to_owned()).or_default();
        if let Some(id) = use_id {
            list.retain(|item| item.use_id.as_deref() != Some(id));
        }
        list.push(Stored {
            use_id: use_id.map(str::to_owned),
            taken_at,
            snapshot,
        });
        if list.len() > MAX_KEPT_PER_SESSION {
            list.remove(0);
        }
    }

    /// Take the snapshot of a tool call out of the store.
    /// With a tool use id, only the snapshot with the same id matches. Without an id, the last one matches.
    /// The outer `None` means that no snapshot exists. The inner `None` means that the snapshot failed.
    pub fn take(
        &mut self,
        key: &str,
        use_id: Option<&str>,
    ) -> Option<(DateTime<Utc>, Option<Snapshot>)> {
        let list = self.by_session.get_mut(key)?;
        let index = match use_id {
            Some(id) => list
                .iter()
                .position(|item| item.use_id.as_deref() == Some(id))?,
            None => list.len().checked_sub(1)?,
        };
        let item = list.remove(index);
        if list.is_empty() {
            self.by_session.remove(key);
        }
        Some((item.taken_at, item.snapshot))
    }

    /// Drop all snapshots of a session.
    pub fn forget(&mut self, key: &str) {
        self.by_session.remove(key);
    }

    /// Number of sessions that hold snapshots.
    pub fn sessions(&self) -> usize {
        self.by_session.len()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_child_that_keeps_the_pipe_open_does_not_extend_the_time_limit() {
        // The first process gets the kill. Its child runs for 3 seconds and holds the output pipe.
        let (program, args) = if cfg!(windows) {
            ("cmd", ["/C", "ping -n 4 127.0.0.1"])
        } else {
            ("sh", ["-c", "sleep 3; true"])
        };
        let mut command = Command::new(program);
        command.args(args).stdout(Stdio::piped());
        let start = Instant::now();
        assert!(output_within(command, Duration::from_millis(100)).is_none());
        assert!(
            start.elapsed() < Duration::from_secs(1),
            "{:?}",
            start.elapsed()
        );
    }

    fn stat(size: u64, modified_ns: i128) -> Option<FileStat> {
        Some(FileStat { size, modified_ns })
    }

    fn snap(items: &[(&str, Option<FileStat>)]) -> Snapshot {
        items
            .iter()
            .map(|(path, stat)| ((*path).to_owned(), stat.clone()))
            .collect()
    }

    #[test]
    fn diff_finds_new_changed_and_deleted_paths() {
        let before = snap(&[("a.rs", stat(10, 1)), ("b.rs", stat(20, 2))]);
        let after = snap(&[
            ("a.rs", stat(10, 1)),  // same
            ("b.rs", stat(21, 2)),  // size changed
            ("c.rs", stat(5, 3)),   // new
            ("d/e.rs", stat(1, 4)), // new in a folder
            ("gone.rs", None),      // new and deleted
        ]);
        assert_eq!(
            diff(&before, &after),
            vec!["b.rs", "c.rs", "d/e.rs", "gone.rs"]
        );
    }

    #[test]
    fn diff_finds_a_changed_modified_time() {
        let before = snap(&[("a.rs", stat(10, 1))]);
        let after = snap(&[("a.rs", stat(10, 2))]);
        assert_eq!(diff(&before, &after), vec!["a.rs"]);
    }

    #[test]
    fn diff_ignores_paths_that_only_the_first_snapshot_has() {
        let before = snap(&[("a.rs", stat(10, 1)), ("b.rs", stat(1, 1))]);
        let after = snap(&[("b.rs", stat(1, 1))]);
        assert!(diff(&before, &after).is_empty());
        assert!(diff(&Snapshot::new(), &Snapshot::new()).is_empty());
    }

    #[test]
    fn parse_status_reads_entries() {
        let output = b" M src/a.rs\0?? new file.txt\0A  added.rs\0 D gone.rs\0";
        assert_eq!(
            parse_status(output),
            vec!["src/a.rs", "new file.txt", "added.rs", "gone.rs"]
        );
        assert!(parse_status(b"").is_empty());
    }

    #[test]
    fn parse_status_skips_old_path_of_a_rename_and_ignored_entries() {
        let output = b"R  new.rs\0old.rs\0!! target/x\0?? t.rs\0";
        assert_eq!(parse_status(output), vec!["new.rs", "t.rs"]);
    }

    #[test]
    fn shell_tool_names() {
        for name in ["Bash", "PowerShell", "shell", "exec_command", "local_shell"] {
            assert!(is_shell_tool(name), "{name}");
        }
        for name in ["Edit", "Write", "apply_patch", "Read", ""] {
            assert!(!is_shell_tool(name), "{name}");
        }
    }

    #[test]
    fn store_matches_by_id_or_by_last() {
        let t = Utc::now();
        let mut store = SnapshotStore::new();
        store.put("s", Some("id1"), t, Some(snap(&[("a", None)])));
        store.put("s", Some("id2"), t, Some(snap(&[("b", None)])));
        // A tool use id picks its own snapshot.
        let (_, first) = store.take("s", Some("id1")).unwrap();
        assert!(first.unwrap().contains_key("a"));
        // An unknown id does not match.
        assert!(store.take("s", Some("zzz")).is_none());
        // Without an id the last one matches.
        let (_, last) = store.take("s", None).unwrap();
        assert!(last.unwrap().contains_key("b"));
        assert!(store.take("s", None).is_none());
        assert_eq!(store.sessions(), 0);
    }

    #[test]
    fn store_keeps_a_failed_snapshot_as_a_marker() {
        let t = Utc::now();
        let mut store = SnapshotStore::new();
        store.put("s", None, t, Some(Snapshot::new()));
        store.put("s", None, t, None);
        let (_, last) = store.take("s", None).unwrap();
        assert!(last.is_none());
    }

    #[test]
    fn store_limits_old_and_many_snapshots() {
        let t = Utc::now();
        let mut store = SnapshotStore::new();
        for n in 0..20 {
            store.put("s", Some(&format!("id{n}")), t, Some(Snapshot::new()));
        }
        assert!(store.take("s", Some("id0")).is_none());
        assert!(store.take("s", Some("id19")).is_some());
        // An old snapshot is dropped at the next put.
        store.put(
            "old",
            None,
            t - ChronoDuration::minutes(40),
            Some(Snapshot::new()),
        );
        store.put("new", None, t, Some(Snapshot::new()));
        assert!(store.take("old", None).is_none());
        store.forget("new");
        assert!(store.take("new", None).is_none());
    }
}
