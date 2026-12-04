//! Path helpers: git roots, linked worktrees, and paths from tool input.
//!
//! All paths in this module are text with forward slashes. The code does not follow
//! symbolic links and does not call `canonicalize`. This keeps results stable on Windows.

use serde_json::Value;
use std::fs;
use std::path::Path;

/// Roots of a git work area.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GitRoots {
    /// Top folder of the work area that holds the `.git` entry. A linked worktree has its own top folder.
    pub worktree: String,
    /// Top folder of the main repo. It is the same as `worktree` for the main work area.
    pub main: String,
    /// Name of the branch, or `None` for a detached HEAD.
    pub branch: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IndexTarget {
    pub path: String,
    pub main: String,
}

pub type IndexSkip = (String, String);
pub type IndexDiscovery = (Vec<IndexTarget>, Vec<IndexSkip>);

/// Find repos at a path or one level below it.
pub fn index_targets(start: &str) -> Result<IndexDiscovery, String> {
    if let Some(roots) = find_roots(start) {
        return Ok((
            vec![IndexTarget {
                path: roots.main.clone(),
                main: roots.main,
            }],
            Vec::new(),
        ));
    }
    let mut targets = Vec::new();
    let mut skipped = Vec::new();
    let mut entries = fs::read_dir(start)
        .map_err(|e| format!("Cannot read {start}: {e}"))?
        .flatten()
        .map(|entry| entry.path())
        .filter(|path| path.is_dir())
        .collect::<Vec<_>>();
    entries.sort_by_key(|path| !path.join(".git").is_dir());
    for path in entries {
        let text = path.to_string_lossy().into_owned();
        let Some(roots) = find_roots(&text) else {
            continue;
        };
        if targets
            .iter()
            .any(|item: &IndexTarget| item.main.eq_ignore_ascii_case(&roots.main))
        {
            skipped.push((
                text,
                "linked worktree shares the main repository".to_owned(),
            ));
        } else {
            targets.push(IndexTarget {
                path: text,
                main: roots.main,
            });
        }
    }
    if targets.is_empty() {
        return Err(format!(
            "No git work area found at {start} or one level below it."
        ));
    }
    Ok((targets, skipped))
}

/// Return true if the text is an absolute path (drive path, rooted path or UNC path).
pub fn is_absolute_text(path: &str) -> bool {
    let bytes = path.as_bytes();
    if matches!(bytes.first(), Some(b'/') | Some(b'\\')) {
        return true;
    }
    bytes.len() >= 3
        && bytes[0].is_ascii_alphabetic()
        && bytes[1] == b':'
        && matches!(bytes[2], b'/' | b'\\')
}

/// Make a path text clean: forward slashes, no `.` or `..`, no double slashes, no trailing slash.
/// The `\\?\` prefix is removed. The drive letter keeps its case.
pub fn clean(path: &str) -> String {
    let mut text = path.replace('\\', "/");
    if let Some(rest) = text.strip_prefix("//?/") {
        text = rest.to_owned();
    }
    let lead = if text.starts_with("//") {
        "//"
    } else if text.starts_with('/') {
        "/"
    } else {
        ""
    };
    let mut parts: Vec<&str> = Vec::new();
    for part in text.split('/') {
        match part {
            "" | "." => {}
            ".." => {
                let drive_only = parts.len() == 1 && parts[0].ends_with(':');
                if !parts.is_empty() && !drive_only && parts.last() != Some(&"..") {
                    parts.pop();
                } else if lead.is_empty() && !drive_only {
                    parts.push("..");
                }
            }
            other => parts.push(other),
        }
    }
    let mut result = format!("{lead}{}", parts.join("/"));
    if result.len() == 2 && result.ends_with(':') {
        result.push('/');
    }
    result
}

/// Join a relative path to a base folder and clean the result. An absolute path stays as it is.
pub fn join_clean(base: &str, path: &str) -> String {
    if is_absolute_text(path) || base.is_empty() {
        clean(path)
    } else {
        clean(&format!("{base}/{path}"))
    }
}

/// Return the parent folder of a clean path, or `None` at the top.
pub fn parent_of(path: &str) -> Option<String> {
    let index = path.rfind('/')?;
    let mut parent = if index == 0 {
        "/".to_owned()
    } else {
        path[..index].to_owned()
    };
    if parent.ends_with(':') {
        parent.push('/');
    }
    if parent == path {
        None
    } else {
        Some(parent)
    }
}

/// Return the path of `file` relative to `root`, or `None` if `file` is outside `root`.
/// The prefix test ignores letter case. Both inputs must be clean.
pub fn relative_to(root: &str, file: &str) -> Option<String> {
    let root = root.trim_end_matches('/');
    let head = file.get(..root.len())?;
    if !head.eq_ignore_ascii_case(root) {
        return None;
    }
    let rest = file.get(root.len()..)?.strip_prefix('/')?;
    if rest.is_empty() {
        None
    } else {
        Some(rest.to_owned())
    }
}

/// Find the git roots for a start folder. Walk up to find a `.git` entry.
/// A `.git` file is a linked worktree or a submodule. For a linked worktree, `main` is the main repo.
pub fn find_roots(start: &str) -> Option<GitRoots> {
    let mut current = clean(start);
    if current.is_empty() {
        return None;
    }
    loop {
        let dot_git = format!("{}/.git", current.trim_end_matches('/'));
        if let Ok(meta) = fs::metadata(&dot_git) {
            if meta.is_dir() {
                let branch = read_branch(Path::new(&dot_git));
                return Some(GitRoots {
                    worktree: current.clone(),
                    main: current,
                    branch,
                });
            }
            if meta.is_file() {
                return Some(roots_from_git_file(&current, &dot_git));
            }
        }
        current = parent_of(&current)?;
    }
}

/// Read a `.git` file of the text form `gitdir: <path>`.
fn roots_from_git_file(top: &str, dot_git: &str) -> GitRoots {
    let alone = |branch| GitRoots {
        worktree: top.to_owned(),
        main: top.to_owned(),
        branch,
    };
    let Ok(text) = fs::read_to_string(dot_git) else {
        return alone(None);
    };
    let Some(line) = text.lines().find_map(|l| l.trim().strip_prefix("gitdir:")) else {
        return alone(None);
    };
    let git_dir = join_clean(top, line.trim());
    let branch = read_branch(Path::new(&git_dir));
    // Only a linked worktree has a `commondir` file. A submodule does not have one.
    let Ok(common_text) = fs::read_to_string(format!("{git_dir}/commondir")) else {
        return alone(branch);
    };
    let common = join_clean(&git_dir, common_text.trim());
    match common.strip_suffix("/.git") {
        Some(main) if !main.is_empty() => GitRoots {
            worktree: top.to_owned(),
            main: main.to_owned(),
            branch,
        },
        _ => alone(branch),
    }
}

/// Read the branch name from `<git_dir>/HEAD`.
fn read_branch(git_dir: &Path) -> Option<String> {
    let text = fs::read_to_string(git_dir.join("HEAD")).ok()?;
    let name = text.trim().strip_prefix("ref: refs/heads/")?;
    if name.is_empty() {
        None
    } else {
        Some(name.to_owned())
    }
}

/// Return the text of the command in tool input (`command` or `cmd`, string or array).
fn command_text(tool_input: &Value) -> String {
    let command = match tool_input {
        Value::Object(map) => map
            .get("command")
            .or_else(|| map.get("cmd"))
            .cloned()
            .unwrap_or(Value::Null),
        Value::String(_) => tool_input.clone(),
        _ => Value::Null,
    };
    match command {
        Value::String(text) => text,
        Value::Array(items) => items
            .iter()
            .map(|item| {
                item.as_str()
                    .map(str::to_owned)
                    .unwrap_or_else(|| item.to_string())
            })
            .collect::<Vec<_>>()
            .join(" "),
        _ => String::new(),
    }
}

/// Return true if the tool input holds an apply_patch text.
pub fn has_patch_text(tool_input: &Value) -> bool {
    command_text(tool_input).contains("*** Begin Patch")
}

/// Return the raw paths that a tool call names: `file_path`, `path`, `notebook_path`,
/// and the file headers of an apply_patch text. The paths can be relative.
pub fn extract_raw_paths(tool_name: &str, tool_input: &Value) -> Vec<String> {
    const HEADERS: [&str; 4] = [
        "*** Update File: ",
        "*** Add File: ",
        "*** Delete File: ",
        "*** Move to: ",
    ];
    let mut found: Vec<String> = Vec::new();
    if let Value::Object(map) = tool_input {
        for key in ["file_path", "path", "notebook_path"] {
            if let Some(Value::String(value)) = map.get(key) {
                if !value.is_empty() {
                    found.push(value.clone());
                }
            }
        }
    }
    let text = command_text(tool_input);
    if tool_name.eq_ignore_ascii_case("apply_patch") || text.contains("*** Begin Patch") {
        for line in text.lines() {
            for header in HEADERS {
                if let Some(rest) = line.strip_prefix(header) {
                    let rest = rest.trim();
                    if !rest.is_empty() {
                        found.push(rest.to_owned());
                    }
                }
            }
        }
    }
    found
}

/// Make the paths relative to the worktree root. Paths outside the root are dropped.
/// The result is sorted and has no duplicates. Folder `.git` entries are dropped.
pub fn relative_paths(raw: &[String], cwd: &str, worktree: &str) -> Vec<String> {
    let mut result: Vec<String> = raw
        .iter()
        .filter_map(|value| relative_to(worktree, &join_clean(cwd, value)))
        .filter(|rel| rel != ".git" && !rel.starts_with(".git/"))
        .collect();
    result.sort();
    result.dedup();
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn clean_handles_dots_and_slashes() {
        assert_eq!(clean("C:\\a\\b\\..\\c\\"), "C:/a/c");
        assert_eq!(clean("c:/a/./b//c"), "c:/a/b/c");
        assert_eq!(clean("C:\\"), "C:/");
        assert_eq!(clean("C:/.."), "C:/");
        assert_eq!(clean("/a/../.."), "/");
        assert_eq!(clean("\\\\?\\C:\\x"), "C:/x");
        assert_eq!(clean("a/../../b"), "../b");
    }

    #[test]
    fn absolute_detection() {
        assert!(is_absolute_text("C:\\x"));
        assert!(is_absolute_text("c:/x"));
        assert!(is_absolute_text("/x"));
        assert!(!is_absolute_text("src/a.rs"));
        assert!(!is_absolute_text("C:x"));
    }

    #[test]
    fn relative_to_checks_prefix() {
        assert_eq!(
            relative_to("c:/r", "C:/r/src/a.rs").as_deref(),
            Some("src/a.rs")
        );
        assert_eq!(relative_to("c:/r", "c:/rr/a.rs"), None);
        assert_eq!(relative_to("c:/r", "c:/r"), None);
        assert_eq!(relative_to("c:/", "c:/a.rs").as_deref(), Some("a.rs"));
    }

    #[test]
    fn parent_stops_at_top() {
        assert_eq!(parent_of("c:/a/b").as_deref(), Some("c:/a"));
        assert_eq!(parent_of("c:/a").as_deref(), Some("c:/"));
        assert_eq!(parent_of("c:/"), None);
        assert_eq!(parent_of("/a").as_deref(), Some("/"));
        assert_eq!(parent_of("/"), None);
    }

    #[test]
    fn extracts_plain_paths() {
        let input = json!({"file_path": "src/a.rs", "path": "b.rs", "notebook_path": "n.ipynb", "other": "x"});
        assert_eq!(
            extract_raw_paths("Edit", &input),
            vec!["src/a.rs", "b.rs", "n.ipynb"]
        );
        assert!(extract_raw_paths("Edit", &json!(null)).is_empty());
    }

    #[test]
    fn extracts_patch_headers() {
        let patch =
            "*** Begin Patch\n*** Update File: src/a.rs\n@@\n-x\n+y\n*** Add File: b.rs\n+z\n\
                     *** Delete File: c.rs\n*** Move to: d.rs\n*** End Patch\n";
        let input = json!({"command": ["apply_patch", patch]});
        assert_eq!(
            extract_raw_paths("apply_patch", &input),
            vec!["src/a.rs", "b.rs", "c.rs", "d.rs"]
        );
        // A shell tool with a patch text gives the same paths.
        assert_eq!(extract_raw_paths("shell", &input).len(), 4);
        assert!(has_patch_text(&input));
        // Without patch text, the headers are not read.
        let plain = json!({"command": "echo '*** Update File: x'"});
        assert!(extract_raw_paths("Bash", &plain).is_empty());
    }

    #[test]
    fn relative_paths_skip_outside_and_git() {
        let raw = vec![
            "src/a.rs".to_owned(),
            "C:\\repo\\src\\a.rs".to_owned(),
            "C:/other/x.rs".to_owned(),
            "../escape.rs".to_owned(),
            ".git/config".to_owned(),
        ];
        let rel = relative_paths(&raw, "C:/repo", "C:/repo");
        assert_eq!(rel, vec!["src/a.rs"]);
        let sub = relative_paths(&["x.rs".to_owned()], "C:/repo/sub", "C:/repo");
        assert_eq!(sub, vec!["sub/x.rs"]);
    }
}
