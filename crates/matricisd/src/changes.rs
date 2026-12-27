//! Data of the page that shows the components of each commit. This module only reads.
//!
//! The agent of a commit comes from the commit message. The event log of Matricis adds the
//! sessions that edited the same files before the commit. This is evidence, not proof: the event
//! log has no commit id. If both say nothing, the reply has no agent, and the page shows that.

use chrono::Utc;
use matricis_core::history::{self, Commit, FileChange, History, RefKind, Shown};
use rusqlite::Connection;
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap};
use std::path::Path;
use std::sync::Arc;

/// Number of commits in one reply.
pub const PAGE: usize = 150;
/// An edit that is older than this time before the commit does not count.
const EDIT_WINDOW_S: i64 = 3 * 24 * 60 * 60;

/// One write of a session to a file.
struct Edit {
    session: String,
    at: i64,
}

/// The writes of one repository: lower-case path to the edits. Windows paths ignore case.
type Edits = HashMap<String, Vec<Edit>>;

/// Return the repositories that exist on this computer, last used first.
pub fn repos(conn: &Connection) -> rusqlite::Result<Value> {
    let mut stmt = conn.prepare(
        "SELECT r.repo_id, r.root_path, MAX(s.last_seen_at) AS seen FROM repo r \
         LEFT JOIN session s ON s.repo_id = r.repo_id \
         GROUP BY r.repo_id ORDER BY seen IS NULL, seen DESC, r.root_path",
    )?;
    let rows = stmt.query_map([], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
    })?;
    let mut repos = Vec::new();
    for row in rows {
        let (id, root) = row?;
        let folder = Path::new(&root);
        if folder.join(".git").exists() {
            let name = folder.file_name().map(|name| name.to_string_lossy());
            repos.push(json!({"id": id, "name": name.unwrap_or(root.as_str().into())}));
        }
    }
    Ok(Value::Array(repos))
}

/// Return the folder of a repository that Matricis knows.
pub fn root(conn: &Connection, repo_id: &str) -> Option<String> {
    conn.query_row(
        "SELECT root_path FROM repo WHERE repo_id = ?1",
        [repo_id],
        |row| row.get(0),
    )
    .ok()
}

/// Read the file writes of all sessions in a repository.
fn edits(conn: &Connection, repo_id: &str) -> rusqlite::Result<Edits> {
    let mut stmt = conn.prepare(
        "SELECT e.rel_path, e.session_id, CAST(strftime('%s', e.at) AS INTEGER) \
         FROM event e JOIN session s ON s.session_id = e.session_id \
         WHERE s.repo_id = ?1 AND e.kind = 'HOOK_POST_TOOL' AND e.rel_path IS NOT NULL \
         AND lower(e.tool_name) IN ('edit', 'write', 'multiedit', 'notebookedit', 'apply_patch')",
    )?;
    let rows = stmt.query_map([repo_id], |row| {
        Ok((
            row.get::<_, String>(0)?,
            row.get::<_, String>(1)?,
            row.get::<_, Option<i64>>(2)?,
        ))
    })?;
    let mut edits = Edits::new();
    for row in rows {
        if let (path, session, Some(at)) = row? {
            edits
                .entry(path.to_lowercase())
                .or_default()
                .push(Edit { session, at });
        }
    }
    Ok(edits)
}

/// Return the sessions that edited the files in the time before the commit, with file counts.
fn sessions(edits: &Edits, files: &[FileChange], at: i64) -> Value {
    let mut found: BTreeMap<&str, usize> = BTreeMap::new();
    for file in files {
        let Some(list) = edits.get(&file.path.to_lowercase()) else {
            continue;
        };
        let mut names: Vec<&str> = list
            .iter()
            .filter(|edit| (at - EDIT_WINDOW_S..=at).contains(&edit.at))
            .map(|edit| edit.session.as_str())
            .collect();
        names.sort_unstable();
        names.dedup();
        for name in names {
            *found.entry(name).or_default() += 1;
        }
    }
    found
        .into_iter()
        .map(|(key, files)| {
            let (tool, id) = key.split_once(':').unwrap_or(("other", key));
            let id: String = id.chars().take(8).collect();
            json!({"tool": tool, "id": id, "files": files})
        })
        .collect()
}

fn commit_value(commit: &Commit, edits: &Edits) -> Value {
    let mut value = json!(commit);
    value["file_count"] = json!(commit.files.len());
    value["sessions"] = sessions(edits, &commit.files, commit.at);
    value
}

/// The part of the commit list that the reader wants.
pub struct Filter<'a> {
    pub skip: usize,
    /// The name of one branch. Empty for all branches.
    pub branch: &'a str,
    /// Show the remote branches too.
    pub remotes: bool,
}

/// Return one page of commits, the branches, and the number of files without a commit.
pub fn commits(
    conn: &Connection,
    repo_id: &str,
    folder: &str,
    filter: &Filter,
) -> Result<Value, String> {
    let folder = Path::new(folder);
    let mut branches = history::branches(folder)?;
    if !filter.remotes {
        branches.retain(|branch| branch.kind != RefKind::Remote);
    }
    // A branch can disappear while the page is open. The list then has all branches.
    let branch = branches.iter().find(|branch| branch.name == filter.branch);
    let shown = match (branch, filter.remotes) {
        (Some(branch), _) => Shown::Branch(branch),
        (None, true) => Shown::All,
        (None, false) => Shown::Local,
    };
    let mut commits = history::commits(folder, shown, filter.skip, PAGE + 1)?;
    let more = commits.len() > PAGE;
    commits.truncate(PAGE);
    let edits = edits(conn, repo_id).map_err(|e| e.to_string())?;
    let commits: Vec<Value> = commits.iter().map(|c| commit_value(c, &edits)).collect();
    let mut value = json!({
        "commits": commits, "more": more, "branches": branches,
        "branch": branch.map_or("", |branch| &branch.name),
    });
    // The list is still useful if git cannot read the working tree.
    if let (0, Ok(Some(found))) = (filter.skip, history::uncommitted(folder)) {
        value["uncommitted"] = json!({
            "head": found.head, "file_count": found.files.len(),
            "sessions": sessions(&edits, &found.files, Utc::now().timestamp()),
        });
    }
    Ok(value)
}

/// Return the components at one commit, or of the changes without a commit. `None` if the commit
/// does not exist.
pub fn view(
    conn: &Connection,
    history: &mut History,
    repo_id: &str,
    folder: &str,
    sha: &str,
    scope: &str,
) -> Result<Option<Value>, String> {
    let folder = Path::new(folder);
    let view = if sha == history::UNCOMMITTED {
        let view = history.uncommitted(folder, scope, Utc::now().timestamp())?;
        view.map(Arc::new)
    } else {
        history.view(folder, sha, scope)?
    };
    let Some(view) = view else {
        return Ok(None);
    };
    let edits = edits(conn, repo_id).map_err(|e| e.to_string())?;
    let mut value = json!(*view);
    value["commit"] = commit_value(&view.commit, &edits);
    for (item, component) in value["components"]
        .as_array_mut()
        .into_iter()
        .flatten()
        .zip(&view.components)
    {
        item["sessions"] = sessions(&edits, &component.changes, view.commit.at);
    }
    Ok(Some(value))
}
