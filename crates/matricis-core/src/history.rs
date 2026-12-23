//! Components of a repository at one commit, and what the commit changed.
//!
//! A component is a folder or a file. The first level has the units of the router. A folder can be
//! opened, and its files are then the components. All data comes from git objects: the working
//! tree is never read and never changed.

use crate::facts::{self, Facts, FileSet};
use crate::router::{find_units, unit_for_file, MAX_FILE_BYTES};
use serde::Serialize;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::io::{BufRead, BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::Arc;

/// Maximum number of components on the first level. Above it, deep units join their parent folder.
const MAX_UNITS: usize = 28;
/// A folder on a lower level opens by itself while the diagram has at most this many components.
const MAX_OPEN: usize = 30;
/// Maximum number of components in one diagram. Above it, the least changed files become one box.
const MAX_BOXES: usize = 60;
/// Maximum number of files in the fact cache.
const MAX_CACHED: usize = 60_000;
/// The number of views that stay in memory.
const MAX_VIEWS: usize = 100;
/// Name of the box for the files that have no place in the diagram.
const REST: &str = "*";

#[derive(Debug, Clone, Serialize)]
pub struct Commit {
    pub sha: String,
    pub parents: Vec<String>,
    /// Branches and tags that point to this commit.
    pub refs: Vec<String>,
    pub author: String,
    /// Author time in Unix seconds.
    pub at: i64,
    pub subject: String,
    /// The message without the subject and the trailers.
    pub body: String,
    /// Agents that the commit names. Empty if the commit names none.
    pub agents: Vec<String>,
    /// Address of the agent session, if the commit has one.
    pub session_url: Option<String>,
    #[serde(skip)]
    pub files: Vec<FileChange>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Status {
    Created,
    Changed,
    Deleted,
    Unchanged,
}

#[derive(Debug, Clone, Serialize)]
pub struct FileChange {
    pub path: String,
    pub status: Status,
    /// The earlier path of a moved file.
    pub moved_from: Option<String>,
    /// Added and removed lines. `None` for a binary file.
    pub added: Option<u64>,
    pub removed: Option<u64>,
    /// Functions, types and classes that are new or gone in this file.
    pub new_names: Vec<String>,
    pub gone_names: Vec<String>,
}

#[derive(Debug, Serialize)]
pub struct Component {
    /// Path of the folder or file. "." is the box of the files in the repository folder.
    pub id: String,
    pub folder: bool,
    pub status: Status,
    /// What the component says about itself. Empty if it says nothing.
    pub about: String,
    /// Number of files at this commit. For a deleted component: before this commit.
    pub files: usize,
    pub moved_from: Option<String>,
    pub changes: Vec<FileChange>,
}

/// `from` imports `to`.
#[derive(Debug, Serialize)]
pub struct Link {
    pub from: String,
    pub to: String,
    pub status: Status,
}

#[derive(Debug, Serialize)]
pub struct View {
    pub commit: Commit,
    /// The open folder. Empty for the first level.
    pub scope: String,
    pub components: Vec<Component>,
    pub links: Vec<Link>,
}

struct Blob {
    id: String,
    size: u64,
}

type Tree = BTreeMap<String, Blob>;

/// Reads the history of repositories. It keeps the facts of each file version that it read.
#[derive(Default)]
pub struct History {
    facts: HashMap<String, Facts>,
    /// Complete views, by folder, commit and scope. A commit does not change, so a view stays
    /// correct. The start of the git processes is the slow part of a view on Windows.
    views: HashMap<(PathBuf, String, String), Arc<View>>,
}

// ---------------------------------------------------------------------------------------------
// Git
// ---------------------------------------------------------------------------------------------

fn command(repo: &Path) -> Command {
    let mut command = Command::new("git");
    command
        .arg("--no-optional-locks")
        .arg("-C")
        .arg(repo)
        // The page only reads local objects. It never downloads and never asks for a password.
        .env("GIT_NO_LAZY_FETCH", "1")
        .env("GIT_TERMINAL_PROMPT", "0")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        // CREATE_NO_WINDOW: do not open a console window.
        command.creation_flags(0x0800_0000);
    }
    command
}

fn git(repo: &Path, args: &[&str]) -> Result<String, String> {
    let output = command(repo)
        .args(args)
        .output()
        .map_err(|e| format!("cannot start git: {e}"))?;
    if !output.status.success() {
        return Err(format!(
            "git {} failed: {}",
            args.first().copied().unwrap_or(""),
            String::from_utf8_lossy(&output.stderr).trim()
        ));
    }
    Ok(String::from_utf8_lossy(&output.stdout).into_owned())
}

/// Return true if the text can be a commit id. Nothing else goes from the page to git.
pub fn is_commit_id(text: &str) -> bool {
    (7..=64).contains(&text.len()) && text.bytes().all(|b| b.is_ascii_hexdigit())
}

const LOG_FORMAT: &str = "--format=%x01%H%x00%P%x00%D%x00%an%x00%at%x00%B%x00";

fn log(repo: &Path, args: &[&str]) -> Result<Vec<Commit>, String> {
    let mut all = vec![
        "-c",
        "log.showRoot=true",
        "log",
        "-z",
        "--raw",
        "--no-abbrev",
        "--find-renames",
        "--diff-merges=first-parent",
        "--decorate=short",
        "--no-color",
        LOG_FORMAT,
    ];
    all.extend(args);
    let text = git(repo, &all)?;
    Ok(text.split('\u{1}').filter_map(parse_commit).collect())
}

fn parse_commit(record: &str) -> Option<Commit> {
    let mut fields = record.splitn(7, '\0');
    let sha = fields.next().filter(|sha| is_commit_id(sha))?;
    let parents = fields.next()?;
    let refs = fields.next()?;
    let author = fields.next()?;
    let at = fields.next()?.parse().ok()?;
    let message = Message::parse(author, fields.next()?);
    Some(Commit {
        sha: sha.to_owned(),
        parents: parents.split_whitespace().map(str::to_owned).collect(),
        refs: refs
            .split(", ")
            .map(|name| name.strip_prefix("HEAD -> ").unwrap_or(name))
            .filter(|name| !name.is_empty() && *name != "HEAD" && !name.ends_with("/HEAD"))
            .map(str::to_owned)
            .collect(),
        author: author.to_owned(),
        at,
        subject: message.subject,
        body: message.body,
        agents: message.agents,
        session_url: message.session_url,
        files: parse_raw(fields.next().unwrap_or_default()),
    })
}

/// Read `:mode mode id id STATUS`, path and, for a moved file, the new path.
fn parse_raw(text: &str) -> Vec<FileChange> {
    let mut files = Vec::new();
    let mut fields = text.split('\0').map(|field| field.trim_start_matches('\n'));
    while let Some(field) = fields.next() {
        let Some(kind) = field
            .strip_prefix(':')
            .and_then(|meta| meta.rsplit(' ').next())
        else {
            continue;
        };
        let Some(first) = fields.next() else { break };
        let moved = kind.starts_with('R');
        let copied = kind.starts_with('C');
        let path = if moved || copied {
            fields.next().unwrap_or(first)
        } else {
            first
        };
        files.push(FileChange {
            path: path.to_owned(),
            status: match kind.as_bytes().first() {
                Some(b'A' | b'C') => Status::Created,
                Some(b'D') => Status::Deleted,
                _ => Status::Changed,
            },
            moved_from: moved.then(|| first.to_owned()),
            added: None,
            removed: None,
            new_names: Vec::new(),
            gone_names: Vec::new(),
        });
    }
    files
}

/// Return the newest commits of all local and remote branches, newest first.
pub fn commits(repo: &Path, skip: usize, limit: usize) -> Result<Vec<Commit>, String> {
    let skip = format!("--skip={skip}");
    let limit = format!("--max-count={limit}");
    log(
        repo,
        &[
            "--date-order",
            &skip,
            &limit,
            "HEAD",
            "--branches",
            "--remotes",
            "--",
        ],
    )
}

/// Return one commit, or `None` if the repository does not have it.
fn commit(repo: &Path, sha: &str) -> Result<Option<Commit>, String> {
    if !is_commit_id(sha) {
        return Ok(None);
    }
    let name = format!("{sha}^{{commit}}");
    let Ok(full) = git(repo, &["rev-parse", "--verify", "--quiet", &name]) else {
        return Ok(None);
    };
    Ok(log(repo, &["--max-count=1", full.trim(), "--"])?.pop())
}

fn tree(repo: &Path, commit: &str) -> Result<Tree, String> {
    let text = git(repo, &["ls-tree", "-r", "-l", "-z", commit])?;
    Ok(text
        .split('\0')
        .filter_map(|line| {
            let (meta, path) = line.split_once('\t')?;
            let mut fields = meta.split_whitespace();
            // A submodule is a "commit" and has no content here.
            fields.nth(1).filter(|kind| *kind == "blob")?;
            let id = fields.next()?.to_owned();
            let size = fields.next()?.parse().ok()?;
            Some((path.to_owned(), Blob { id, size }))
        })
        .collect())
}

/// Return {path: (added, removed)} of a commit.
fn line_counts(repo: &Path, sha: &str) -> Result<HashMap<String, (u64, u64)>, String> {
    let text = git(
        repo,
        &[
            "-c",
            "log.showRoot=true",
            "log",
            "--max-count=1",
            "-z",
            "--numstat",
            "--find-renames",
            "--diff-merges=first-parent",
            "--format=",
            sha,
            "--",
        ],
    )?;
    let mut counts = HashMap::new();
    let mut fields = text.split('\0').map(|field| field.trim_start_matches('\n'));
    while let Some(field) = fields.next() {
        let mut parts = field.splitn(3, '\t');
        let (Some(added), Some(removed), Some(path)) = (parts.next(), parts.next(), parts.next())
        else {
            continue;
        };
        // For a moved file, the path is empty. The old path and the new path follow.
        let path = if path.is_empty() {
            fields.next();
            fields.next().unwrap_or_default()
        } else {
            path
        };
        // Git writes "-" for a binary file.
        if let (Ok(added), Ok(removed)) = (added.parse(), removed.parse()) {
            counts.insert(path.to_owned(), (added, removed));
        }
    }
    Ok(counts)
}

/// Read the contents of blobs, in the given order.
fn read_blobs(repo: &Path, ids: &[&str], mut each: impl FnMut(usize, &[u8])) -> Result<(), String> {
    let mut child = command(repo)
        .args(["cat-file", "--batch"])
        .stdin(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("cannot start git: {e}"))?;
    let (Some(mut stdin), Some(stdout)) = (child.stdin.take(), child.stdout.take()) else {
        return Err("git cat-file has no pipe".to_owned());
    };
    let list = ids.join("\n") + "\n";
    // Git writes while it reads. A different thread writes, so the two pipes cannot block.
    let writer = std::thread::spawn(move || stdin.write_all(list.as_bytes()));
    let mut output = BufReader::new(stdout);
    let mut read = || -> std::io::Result<()> {
        for index in 0..ids.len() {
            let mut header = String::new();
            output.read_line(&mut header)?;
            let Some(size) = header
                .trim_end()
                .rsplit_once(" blob ")
                .and_then(|(_, size)| size.parse::<usize>().ok())
            else {
                continue; // "missing": the object is not on this computer.
            };
            let mut content = vec![0; size + 1];
            output.read_exact(&mut content)?;
            each(index, &content[..size]);
        }
        Ok(())
    };
    let result = read();
    drop(output);
    let _ = writer.join();
    let _ = child.wait();
    result.map_err(|e| format!("git cat-file failed: {e}"))
}

// ---------------------------------------------------------------------------------------------
// Commit message
// ---------------------------------------------------------------------------------------------

struct Message {
    subject: String,
    body: String,
    agents: Vec<String>,
    session_url: Option<String>,
}

impl Message {
    fn parse(author: &str, text: &str) -> Self {
        let (subject, rest) = text.split_once('\n').unwrap_or((text, ""));
        let mut agents: Vec<String> = Vec::new();
        let mut session_url = None;
        let mut body = Vec::new();
        for line in rest.lines() {
            let lower = line.to_lowercase();
            if lower.starts_with("co-authored-by:") {
                let name = line["co-authored-by:".len()..].split('<').next();
                agents.extend(name.map(str::trim).filter(|n| is_agent(n)).map(Into::into));
            } else if lower.starts_with("claude-session:") {
                let url = line["claude-session:".len()..].trim();
                session_url = url.starts_with("https://").then(|| url.to_owned());
            } else if lower.starts_with("signed-off-by:") {
                // This line names a person who approves. It is no description.
            } else if lower.contains("generated with [claude code]") {
                agents.push("Claude Code".to_owned());
            } else {
                body.push(line);
            }
        }
        if agents.is_empty() {
            if is_agent(author) {
                agents.push(author.to_owned());
            } else if session_url.is_some() {
                agents.push("Claude".to_owned());
            }
        }
        let mut seen = HashSet::new();
        agents.retain(|agent| seen.insert(agent.clone()));
        Self {
            subject: subject.trim().to_owned(),
            body: body.join("\n").trim().to_owned(),
            agents,
            session_url,
        }
    }
}

/// Return true if a commit author or co-author is a known coding agent.
fn is_agent(name: &str) -> bool {
    const AGENTS: &[&str] = &[
        "claude", "codex", "chatgpt", "openai", "copilot", "cursor", "gemini", "devin", "aider",
        "opencode",
    ];
    name.to_lowercase()
        .split(|c: char| !c.is_alphanumeric())
        .any(|word| AGENTS.contains(&word))
}

// ---------------------------------------------------------------------------------------------
// Components
// ---------------------------------------------------------------------------------------------

/// Map each file to its unit on the first level.
fn first_level<'a>(files: &[&'a str]) -> HashMap<&'a str, &'a str> {
    let owned: Vec<String> = files.iter().map(|file| (*file).to_owned()).collect();
    let units: HashSet<String> = find_units(&owned).into_iter().collect();
    let map: HashMap<&str, &str> = files
        .iter()
        .map(|file| (*file, unit_for_file(file, &units)))
        .collect();
    let at_depth = |depth: usize| -> HashMap<&'a str, &'a str> {
        map.iter()
            .map(|(file, unit)| (*file, cut_path(unit, depth)))
            .collect()
    };
    let deepest = map.values().map(|unit| unit.split('/').count()).max();
    (1..=deepest.unwrap_or(1))
        .rev()
        .map(at_depth)
        .find(|map| map.values().collect::<HashSet<_>>().len() <= MAX_UNITS)
        .unwrap_or_else(|| at_depth(1))
}

/// Return the first `depth` folders of a path.
fn cut_path(path: &str, depth: usize) -> &str {
    path.match_indices('/')
        .nth(depth - 1)
        .map_or(path, |(index, _)| &path[..index])
}

/// Map each file in the open folder to a file or a subfolder.
///
/// First, each subfolder is one component. Then the smallest subfolder opens while there is space.
fn lower_level<'a>(files: &[&'a str], scope: &str) -> HashMap<&'a str, &'a str> {
    let start = if scope == "." { 0 } else { scope.len() + 1 };
    // Return the entry of a file in the folder that ends before `from`.
    let entry = |file: &'a str, from: usize| -> &'a str {
        file[from..]
            .find('/')
            .map_or(file, |index| &file[..from + index])
    };
    let mut map: HashMap<&str, &str> = files.iter().map(|f| (*f, entry(f, start))).collect();
    loop {
        let boxes: HashSet<&str> = map.values().copied().collect();
        // For each closed folder, the number of its direct entries.
        let mut inside: BTreeMap<&str, HashSet<&str>> = BTreeMap::new();
        for (file, id) in map.iter().filter(|(file, id)| file != id) {
            inside
                .entry(id)
                .or_default()
                .insert(entry(file, id.len() + 1));
        }
        let smallest = inside
            .iter()
            .min_by_key(|(id, entries)| (entries.len(), *id));
        let Some((folder, entries)) = smallest else {
            return map;
        };
        if boxes.len() - 1 + entries.len() > MAX_OPEN {
            return map;
        }
        let folder = *folder;
        for (file, id) in map.iter_mut().filter(|(_, id)| **id == folder) {
            *id = entry(file, folder.len() + 1);
        }
    }
}

impl History {
    /// Return the components at a commit. `scope` is empty or a folder that the page opened.
    pub fn view(
        &mut self,
        repo: &Path,
        sha: &str,
        scope: &str,
    ) -> Result<Option<Arc<View>>, String> {
        // A short id does not match a key here. Git must resolve it.
        let key = (repo.to_owned(), sha.to_owned(), scope.to_owned());
        if let Some(view) = self.views.get(&key) {
            return Ok(Some(Arc::clone(view)));
        }
        let Some(view) = self.read_view(repo, sha, scope)?.map(Arc::new) else {
            return Ok(None);
        };
        if self.views.len() >= MAX_VIEWS {
            self.views.clear();
        }
        let key = (key.0, view.commit.sha.clone(), key.2);
        self.views.insert(key, Arc::clone(&view));
        Ok(Some(view))
    }

    fn read_view(&mut self, repo: &Path, sha: &str, scope: &str) -> Result<Option<View>, String> {
        let Some(mut commit) = commit(repo, sha)? else {
            return Ok(None);
        };
        // A branch name can move to another commit, so only the commit list has the names.
        commit.refs.clear();
        let after = tree(repo, &commit.sha)?;
        let before = match commit.parents.first() {
            Some(parent) => tree(repo, parent)?,
            None => Tree::new(),
        };
        self.load(repo, [&before, &after])?;
        self.describe_changes(repo, &mut commit, &before, &after)?;

        // Both states use one map, so a component has the same border before and after the commit.
        let all: Vec<&str> = before
            .keys()
            .chain(after.keys())
            .map(String::as_str)
            .collect::<BTreeSet<_>>()
            .into_iter()
            .collect();
        let mut map = first_level(&all);
        if !scope.is_empty() {
            let unit = map
                .values()
                .copied()
                .filter(|unit| scope == *unit || scope.starts_with(&format!("{unit}/")))
                .max_by_key(|unit| unit.len());
            let inside: Vec<&str> = all
                .iter()
                .copied()
                .filter(|file| scope == "." || file.starts_with(&format!("{scope}/")))
                .filter(|file| unit.is_some() && map.get(file).copied() == unit)
                .collect();
            map = lower_level(&inside, scope);
        }
        let rest = format!("{scope}/{REST}");
        limit_boxes(&mut map, &commit.files, &rest);

        let mut components = self.components(&map, &commit.files, &before, &after);
        let renamed = join_moved(&mut components, &commit.files, &map);
        let links = links(
            self.links(&before, &map, &renamed),
            self.links(&after, &map, &renamed),
        );
        Ok(Some(View {
            commit,
            scope: scope.to_owned(),
            components,
            links,
        }))
    }

    /// Read the facts of all files that are not in the cache.
    fn load(&mut self, repo: &Path, trees: [&Tree; 2]) -> Result<(), String> {
        if self.facts.len() > MAX_CACHED {
            self.facts.clear();
        }
        let mut wanted: BTreeMap<&str, &str> = BTreeMap::new();
        for (path, blob) in trees.into_iter().flatten() {
            if facts::is_readable(path)
                && blob.size <= MAX_FILE_BYTES
                && !self.facts.contains_key(&blob.id)
            {
                wanted.insert(&blob.id, path);
            }
        }
        if wanted.is_empty() {
            return Ok(());
        }
        let ids: Vec<&str> = wanted.keys().copied().collect();
        let paths: Vec<&str> = wanted.values().copied().collect();
        read_blobs(repo, &ids, |index, content| {
            let text = String::from_utf8_lossy(content);
            self.facts
                .insert(ids[index].to_owned(), facts::read(paths[index], &text));
        })
    }

    fn fact(&self, tree: &Tree, path: &str) -> Option<&Facts> {
        self.facts.get(&tree.get(path)?.id)
    }

    /// Add the line counts and the new and gone names to the changed files.
    fn describe_changes(
        &self,
        repo: &Path,
        commit: &mut Commit,
        before: &Tree,
        after: &Tree,
    ) -> Result<(), String> {
        let counts = line_counts(repo, &commit.sha)?;
        let none = BTreeSet::new();
        for file in &mut commit.files {
            if let Some((added, removed)) = counts.get(&file.path) {
                file.added = Some(*added);
                file.removed = Some(*removed);
            }
            let old_path = file.moved_from.as_ref().unwrap_or(&file.path);
            let old = self.fact(before, old_path).map_or(&none, |f| &f.names);
            let new = self.fact(after, &file.path).map_or(&none, |f| &f.names);
            file.new_names = new.difference(old).cloned().collect();
            file.gone_names = old.difference(new).cloned().collect();
        }
        Ok(())
    }

    fn components(
        &self,
        map: &HashMap<&str, &str>,
        changes: &[FileChange],
        before: &Tree,
        after: &Tree,
    ) -> Vec<Component> {
        let mut members: BTreeMap<&str, Vec<&str>> = BTreeMap::new();
        for (file, id) in map {
            members.entry(id).or_default().push(file);
        }
        members
            .into_iter()
            .map(|(id, mut files)| {
                files.sort_unstable();
                let count = |tree: &Tree| files.iter().filter(|f| tree.contains_key(**f)).count();
                let (old, new) = (count(before), count(after));
                let changes: Vec<FileChange> = changes
                    .iter()
                    .filter(|change| map.get(change.path.as_str()) == Some(&id))
                    .cloned()
                    .collect();
                let moved_out = changes.is_empty() && old != new;
                let status = match (old, new) {
                    (_, 0) => Status::Deleted,
                    (0, _) => Status::Created,
                    _ if changes.is_empty() && !moved_out => Status::Unchanged,
                    _ => Status::Changed,
                };
                let tree = if new == 0 { before } else { after };
                Component {
                    id: id.to_owned(),
                    folder: files != [id],
                    status,
                    about: self.about(tree, id, &files),
                    files: if new == 0 { old } else { new },
                    moved_from: None,
                    changes,
                }
            })
            .collect()
    }

    /// Find a sentence that says what the component is: its own file, or the main file of a folder.
    fn about(&self, tree: &Tree, id: &str, files: &[&str]) -> String {
        const MAIN: &[&str] = &[
            "Cargo.toml",
            "package.json",
            "pyproject.toml",
            "README.md",
            "src/lib.rs",
            "src/main.rs",
            "__init__.py",
            "index.ts",
            "src/index.ts",
            "src/main.tsx",
        ];
        let text = |path: &str| {
            self.fact(tree, path)
                .map(|facts| facts.about.clone())
                .filter(|about| !about.is_empty())
        };
        if files == [id] {
            return text(id).unwrap_or_default();
        }
        if id == "." || id.ends_with(REST) {
            return String::new();
        }
        MAIN.iter()
            .find_map(|name| text(&format!("{id}/{name}")))
            .unwrap_or_default()
    }

    /// Return the pairs of components where a file of the first imports a file of the second.
    fn links(
        &self,
        tree: &Tree,
        map: &HashMap<&str, &str>,
        renamed: &HashMap<String, String>,
    ) -> BTreeSet<(String, String)> {
        let set = FileSet::new(
            tree.iter()
                .map(|(path, blob)| (path.as_str(), self.facts.get(&blob.id))),
        );
        let place = |file: &str| {
            let id = *map.get(file)?;
            Some(renamed.get(id).map_or(id, String::as_str))
        };
        let mut links = BTreeSet::new();
        for (path, blob) in tree {
            let (Some(from), Some(facts)) = (place(path), self.facts.get(&blob.id)) else {
                continue;
            };
            for import in &facts.imports {
                let to = set.resolve(path, import).and_then(place);
                if let Some(to) = to.filter(|to| *to != from) {
                    links.insert((from.to_owned(), to.to_owned()));
                }
            }
        }
        links
    }
}

/// If the diagram has too many boxes, put the files with the smallest changes in one box.
fn limit_boxes<'a>(map: &mut HashMap<&'a str, &'a str>, changes: &[FileChange], rest: &'a str) {
    let boxes: BTreeSet<&str> = map.values().copied().collect();
    if boxes.len() <= MAX_BOXES {
        return;
    }
    let mut size: HashMap<&str, u64> = HashMap::new();
    for change in changes {
        if let Some(id) = map.get(change.path.as_str()) {
            *size.entry(id).or_default() +=
                1 + change.added.unwrap_or(0) + change.removed.unwrap_or(0);
        }
    }
    let mut ranked: Vec<&str> = boxes.into_iter().collect();
    ranked.sort_by_key(|id| std::cmp::Reverse(size.get(id).copied().unwrap_or(0)));
    let kept: HashSet<&str> = ranked.into_iter().take(MAX_BOXES - 1).collect();
    for id in map.values_mut().filter(|id| !kept.contains(**id)) {
        *id = rest;
    }
}

/// A moved component is one changed component, not a deleted one and a created one.
/// Return {old id: new id}.
fn join_moved(
    components: &mut Vec<Component>,
    changes: &[FileChange],
    map: &HashMap<&str, &str>,
) -> HashMap<String, String> {
    // For each old component, the components that got its files, and the number of files.
    let mut targets: HashMap<&str, (BTreeSet<&str>, usize)> = HashMap::new();
    for change in changes {
        let old = change.moved_from.as_deref().and_then(|path| map.get(path));
        if let (Some(old), Some(new)) = (old, map.get(change.path.as_str())) {
            let entry = targets.entry(old).or_default();
            entry.0.insert(new);
            entry.1 += 1;
        }
    }
    let mut renamed: HashMap<String, String> = HashMap::new();
    let mut taken: HashSet<&str> = HashSet::new();
    let status: HashMap<String, (Status, usize)> = components
        .iter()
        .map(|item| (item.id.clone(), (item.status, item.files)))
        .collect();
    let mut olds: Vec<_> = targets.into_iter().collect();
    olds.sort();
    for (old, (news, count)) in olds {
        let Some(new) = news.first().filter(|_| news.len() == 1) else {
            continue;
        };
        let all_moved = status.get(old) == Some(&(Status::Deleted, count));
        let is_new = status
            .get(*new)
            .is_some_and(|(status, _)| *status == Status::Created);
        if all_moved && is_new && taken.insert(new) {
            renamed.insert(old.to_owned(), (*new).to_owned());
        }
    }
    components.retain(|item| !renamed.contains_key(&item.id));
    for (old, new) in &renamed {
        if let Some(item) = components.iter_mut().find(|item| item.id == *new) {
            item.status = Status::Changed;
            item.moved_from = Some(old.clone());
        }
    }
    renamed
}

fn links(before: BTreeSet<(String, String)>, after: BTreeSet<(String, String)>) -> Vec<Link> {
    before
        .union(&after)
        .map(|pair| Link {
            from: pair.0.clone(),
            to: pair.1.clone(),
            status: match (before.contains(pair), after.contains(pair)) {
                (true, true) => Status::Unchanged,
                (false, _) => Status::Created,
                _ => Status::Deleted,
            },
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_message_gives_the_agent_and_a_clean_description() {
        let message = Message::parse(
            "Kabin",
            "Add x\n\nWhy.\n\nCo-Authored-By: a@b.c <a@b.c>\nCo-Authored-By: Claude Opus 5.6 <n@a.com>\nClaude-Session: https://claude.ai/code/s\n",
        );
        assert_eq!(message.subject, "Add x");
        assert_eq!(message.body, "Why.");
        assert_eq!(message.agents, ["Claude Opus 5.6"]);
        assert_eq!(
            message.session_url.as_deref(),
            Some("https://claude.ai/code/s")
        );
        assert_eq!(Message::parse("Codex", "x").agents, ["Codex"]);
        // An unknown agent stays unknown. A name that only contains an agent name is no agent.
        for author in ["Kabin", "Claudette Codexa"] {
            assert!(Message::parse(author, "Ask Claude\n\nCodex did it")
                .agents
                .is_empty());
        }
        let bad = Message::parse("Kabin", "x\n\nClaude-Session: javascript:alert(1)");
        assert_eq!(bad.session_url, None);
    }

    #[test]
    fn the_first_level_joins_deep_units_when_there_are_too_many() {
        let files: Vec<String> = (0..40)
            .map(|i| format!("apps/a{}/p{i}/package.json", i % 4))
            .collect();
        let refs: Vec<&str> = files.iter().map(String::as_str).collect();
        let units: BTreeSet<&str> = first_level(&refs).into_values().collect();
        assert_eq!(
            units.into_iter().collect::<Vec<_>>(),
            ["apps/a0", "apps/a1", "apps/a2", "apps/a3"]
        );
    }

    #[test]
    fn a_large_folder_stays_closed_and_small_folders_open() {
        let mut files: Vec<String> = (0..40).map(|i| format!("web/pages/p{i}.ts")).collect();
        files.push("web/lib/a.ts".to_owned());
        files.push("web/lib/b.ts".to_owned());
        let refs: Vec<&str> = files.iter().map(String::as_str).collect();
        let ids: BTreeSet<&str> = lower_level(&refs, "web").into_values().collect();
        assert_eq!(
            ids.into_iter().collect::<Vec<_>>(),
            ["web/lib/a.ts", "web/lib/b.ts", "web/pages"]
        );
    }
}
