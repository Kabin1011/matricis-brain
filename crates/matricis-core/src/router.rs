//! Router. Port of proto/router (summarize.py, index.py) and week0/matricis_w0/routing.py.
//!
//! The router returns subfolder paths with a score, a summary and a commit SHA.
//! It does not read or search code for the agent (D-001).
//!
//! Differences from the Python prototype:
//! - Symbols and imports use hand-written line scanning, not regular expressions.
//! - Manifest files use a small reader for `Cargo.toml` and `pyproject.toml`.
//! - `route` uses the bm25 column weights path=3 and summary=1.
//! - `route` uses at most 40 query terms.
use rusqlite::{params, Connection, Transaction, TransactionBehavior};
use serde::Serialize;
use sha2::{Digest, Sha256};
use std::cmp::Reverse;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::fs;
use std::path::Path;
use std::process::{Command, Stdio};

#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct RouteItem {
    pub unit_id: String,
    pub rel_path: String,
    pub score: f64,
    pub summary: String,
    pub commit_sha: String,
    pub stale: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub behaviour: Option<String>,
}

/// Result of `index_repo_stats`.
#[derive(Debug, Clone, PartialEq)]
pub struct IndexStats {
    pub repo_id: String,
    pub units: usize,
    pub files: usize,
    pub untracked_files: usize,
    pub indexed_at: String,
    pub duration_ms: u64,
}

/// Result of `mark_stale`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct StaleCounts {
    pub stale: usize,
    pub fresh: usize,
}

/// One routing unit with its summary and source hash.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UnitSummary {
    pub rel_path: String,
    pub summary: String,
    pub source_hash: String,
}

/// Summary of a whole repo. `edges` holds (importer unit, imported unit) pairs.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RepoSummary {
    pub commit_sha: String,
    pub units: Vec<UnitSummary>,
    pub edges: Vec<(String, String)>,
}

// ---------------------------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------------------------

/// Maximum length of a unit summary, in characters.
pub const MAX_SUMMARY_CHARS: usize = 1500;
/// bm25 column weight of `unit_fts.rel_path`.
pub const PATH_WEIGHT: f64 = 3.0;
/// bm25 column weight of `unit_fts.summary`.
pub const SUMMARY_WEIGHT: f64 = 1.0;
/// bm25 column weight of `unit_fts.behaviour`.
pub const BEHAVIOUR_WEIGHT: f64 = 1.0;
/// Lowest and highest value of k in `route`.
pub const MIN_K: usize = 1;
pub const MAX_K: usize = 10;

const MAX_README_CHARS: usize = 300;
const MAX_SYMBOLS: usize = 40;
const MAX_LISTED_UNITS: usize = 12;
pub(crate) const MAX_FILE_BYTES: u64 = 300_000;
const MAX_INDEX_FILES: usize = 20_000;
const MAX_QUERY_TERMS: usize = 40;
const MIN_SYMBOL_CHARS: usize = 6;
/// Maximum length of the input sent to the behaviour model.
pub const MAX_BEHAVIOUR_INPUT_CHARS: usize = 6000;
const MAX_BEHAVIOUR_FILES: usize = 4;
const BEHAVIOUR_EXCERPT_LINES: usize = 60;
const BEHAVIOUR_LINE_CHARS: usize = 200;
const MAX_BEHAVIOUR_FILE_LIST_CHARS: usize = 700;
/// Prompt sent to the behaviour model.
pub const BEHAVIOUR_PROMPT_PREFIX: &str = "You describe one software unit (a folder of a code repository) so that a search tool can find it.\nWrite 2 to 4 plain sentences. Say what the unit does for a user and which behaviour it implements.\nUse the words a person would use to ask about this behaviour. Do not repeat file names.\nDo not use markdown, lists or quotes. Give only the sentences.\n\n";
const BEHAVIOUR_ENTRY_STEMS: &[&str] = &[
    "index",
    "main",
    "app",
    "server",
    "service",
    "services",
    "controller",
    "controllers",
    "router",
    "routes",
    "handler",
    "handlers",
    "api",
    "view",
    "views",
    "page",
    "store",
];

const BUDGET_UNIT: usize = 80;
const BUDGET_MANIFEST: usize = 250;
const BUDGET_SYMBOLS: usize = 500;
const BUDGET_FILES: usize = 180;
const BUDGET_IMPORTS: usize = 100;
const BUDGET_IMPORTED_BY: usize = 100;
const BUDGET_TESTS: usize = 70;

const MANIFESTS: &[&str] = &[
    "Cargo.toml",
    "package.json",
    "pyproject.toml",
    "go.mod",
    "setup.py",
];
const SOURCE_EXT: &[&str] = &[
    ".rs", ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".cs", ".java", ".kt",
    ".swift", ".dart", ".vue", ".svelte", ".rb", ".php", ".c", ".cc", ".cpp", ".h", ".hpp",
];
pub(crate) const JS_EXT: &[&str] = &[
    ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte",
];
const GENERIC: &[&str] = &[
    "constructor",
    "default",
    "render",
    "handler",
    "index",
    "props",
    "styles",
    "config",
    "setup",
    "main",
    "build",
    "create",
    "update",
    "delete",
    "values",
    "toString",
    "__init__",
];
pub(crate) const JS_INDEX_SUFFIXES: &[&str] =
    &[".ts", ".tsx", ".js", ".jsx", "/index.ts", "/index.js"];

/// Common English words. They carry no routing signal.
const STOP_WORDS: &[&str] = &[
    "a", "about", "after", "all", "also", "am", "an", "and", "any", "are", "as", "at", "be",
    "been", "being", "but", "by", "can", "could", "did", "do", "does", "doing", "for", "from",
    "had", "has", "have", "how", "i", "if", "in", "into", "is", "it", "its", "just", "may", "me",
    "might", "more", "most", "must", "my", "no", "not", "of", "on", "or", "other", "our", "out",
    "should", "so", "some", "than", "that", "the", "their", "them", "then", "there", "these",
    "they", "this", "those", "to", "up", "us", "use", "used", "using", "was", "we", "were", "what",
    "when", "where", "which", "who", "why", "will", "with", "would", "you", "your",
];
/// Words of the question template. They are in many queries and in no unit.
const QUESTION_WORDS: &[&str] = &[
    "implemented",
    "implement",
    "affected",
    "parts",
    "change",
    "changes",
];

// ---------------------------------------------------------------------------------------------
// Public functions
// ---------------------------------------------------------------------------------------------

/// Index (or re-index) one git repo: units, summaries, source hashes, FTS5 rows. Return the repo_id.
pub fn index_repo(conn: &Connection, repo_root: &Path) -> Result<String, String> {
    index_repo_stats(conn, repo_root).map(|stats| stats.repo_id)
}

/// Same as `index_repo`. Also return the number of units.
///
/// One transaction writes the repo row, the unit rows (stale = 0), the FTS5 rows and the edge rows.
/// The function deletes units that no longer exist.
pub fn index_repo_stats(conn: &Connection, repo_root: &Path) -> Result<IndexStats, String> {
    let started = std::time::Instant::now();
    let root_text = normalize_root(repo_root);
    let repo_id = repo_id_for(repo_root);
    // Do the slow work (git calls, file reads) before the write lock starts.
    let summary = summarize_repo(repo_root)?;
    let now = now_text();
    let files = all_files(repo_root)?;
    let tracked_count = tracked_files(repo_root)?.len();
    let untracked_files = files.len().saturating_sub(tracked_count);
    let duration_ms = started.elapsed().as_millis() as u64;
    let sql_err = |e: rusqlite::Error| e.to_string();

    let tx = Transaction::new_unchecked(conn, TransactionBehavior::Immediate).map_err(sql_err)?;
    tx.execute(
        "INSERT INTO repo (repo_id, root_path, created_at) VALUES (?1, ?2, ?3) ON CONFLICT(repo_id) DO NOTHING",
        params![repo_id, root_text, now],
    )
    .map_err(sql_err)?;
    tx.execute(
        "UPDATE repo SET indexed_at = ?2, duration_ms = ?3, unit_count = ?4, file_count = ?5, untracked_file_count = ?6 WHERE repo_id = ?1",
        params![repo_id, now, duration_ms as i64, summary.units.len() as i64, files.len() as i64, untracked_files as i64],
    ).map_err(sql_err)?;
    // Remove all old derived rows of this repo. Edges first, because of the foreign keys.
    let own_units = "SELECT unit_id FROM unit WHERE repo_id = ?1";
    tx.execute(
        &format!("DELETE FROM edge WHERE src_unit IN ({own_units}) OR dst_unit IN ({own_units})"),
        params![repo_id],
    )
    .map_err(sql_err)?;
    tx.execute(
        &format!("DELETE FROM unit_fts WHERE unit_id IN ({own_units})"),
        params![repo_id],
    )
    .map_err(sql_err)?;
    let new_ids: HashSet<String> = summary
        .units
        .iter()
        .map(|u| unit_id(&repo_id, &u.rel_path))
        .collect();
    let old_ids: Vec<String> = {
        let mut stmt = tx.prepare(own_units).map_err(sql_err)?;
        let rows = stmt
            .query_map(params![repo_id], |row| row.get(0))
            .map_err(sql_err)?;
        rows.collect::<Result<_, _>>().map_err(sql_err)?
    };
    for old in old_ids.iter().filter(|id| !new_ids.contains(*id)) {
        tx.execute("DELETE FROM unit WHERE unit_id = ?1", params![old])
            .map_err(sql_err)?;
    }
    for unit in &summary.units {
        let id = unit_id(&repo_id, &unit.rel_path);
        tx.execute(
            "INSERT INTO unit (unit_id, repo_id, rel_path, summary, source_hash, commit_sha, stale, updated_at) \
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, 0, ?7) \
             ON CONFLICT(unit_id) DO UPDATE SET summary = excluded.summary, source_hash = excluded.source_hash, \
             commit_sha = excluded.commit_sha, stale = 0, updated_at = excluded.updated_at",
            params![id, repo_id, unit.rel_path, unit.summary, unit.source_hash, summary.commit_sha, now],
        )
        .map_err(sql_err)?;
        let behaviour: Option<String> = tx
            .query_row(
                "SELECT text FROM unit_behaviour WHERE repo_id = ?1 AND unit = ?2 AND source_hash = ?3",
                params![repo_id, unit.rel_path, unit.source_hash],
                |row| row.get(0),
            )
            .ok();
        tx.execute(
            "INSERT INTO unit_fts (unit_id, rel_path, summary, behaviour) VALUES (?1, ?2, ?3, ?4)",
            params![
                id,
                unit.rel_path,
                unit.summary,
                behaviour.unwrap_or_default()
            ],
        )
        .map_err(sql_err)?;
    }
    for (src, dst) in &summary.edges {
        tx.execute(
            "INSERT OR IGNORE INTO edge (src_unit, dst_unit, kind) VALUES (?1, ?2, 'IMPORTS')",
            params![unit_id(&repo_id, src), unit_id(&repo_id, dst)],
        )
        .map_err(sql_err)?;
    }
    tx.commit().map_err(sql_err)?;
    Ok(IndexStats {
        repo_id,
        units: summary.units.len(),
        files: files.len(),
        untracked_files,
        indexed_at: now,
        duration_ms,
    })
}

/// Compare the stored source hashes with the tracked files now. Set `unit.stale`.
/// This function is cheap: it makes git calls only and reads no file.
pub fn mark_stale(conn: &Connection, repo_root: &Path) -> Result<StaleCounts, String> {
    let repo_id = repo_id_for(repo_root);
    let current = source_hashes(repo_root)?;
    let sql_err = |e: rusqlite::Error| e.to_string();
    let tx = Transaction::new_unchecked(conn, TransactionBehavior::Immediate).map_err(sql_err)?;
    let rows: Vec<(String, String, String)> = {
        let mut stmt = tx
            .prepare("SELECT unit_id, rel_path, source_hash FROM unit WHERE repo_id = ?1")
            .map_err(sql_err)?;
        let found = stmt
            .query_map(params![repo_id], |row| {
                Ok((row.get(0)?, row.get(1)?, row.get(2)?))
            })
            .map_err(sql_err)?;
        found.collect::<Result<_, _>>().map_err(sql_err)?
    };
    let mut counts = StaleCounts { stale: 0, fresh: 0 };
    for (id, rel_path, stored) in rows {
        let is_stale = current.get(&rel_path) != Some(&stored);
        tx.execute(
            "UPDATE unit SET stale = ?1 WHERE unit_id = ?2",
            params![is_stale as i64, id],
        )
        .map_err(sql_err)?;
        if is_stale {
            counts.stale += 1;
        } else {
            counts.fresh += 1;
        }
    }
    tx.commit().map_err(sql_err)?;
    Ok(counts)
}

/// Return at most k units for the query. k is clamped to 1 to 10.
/// The score is the negative bm25 value, so a higher score is better.
pub fn route(
    conn: &Connection,
    query: &str,
    k: usize,
    repo_id: Option<&str>,
) -> Result<Vec<RouteItem>, String> {
    let expression = match_expression(query);
    if expression.is_empty() {
        return Ok(Vec::new());
    }
    let limit = k.clamp(MIN_K, MAX_K) as i64;
    let repo_id = repo_id.filter(|id| !id.is_empty());
    let sql_err = |e: rusqlite::Error| e.to_string();
    let mut stmt = conn
        .prepare_cached(
            "SELECT u.unit_id, u.rel_path, -bm25(unit_fts, 0.0, ?1, ?2, ?3) AS score, u.summary, u.commit_sha, u.stale, \
             CASE WHEN b.source_hash = u.source_hash THEN b.text END \
             FROM unit_fts JOIN unit u ON u.unit_id = unit_fts.unit_id \
             LEFT JOIN unit_behaviour b ON b.repo_id = u.repo_id AND b.unit = u.rel_path \
             WHERE unit_fts MATCH ?4 AND (?5 IS NULL OR u.repo_id = ?5) \
             ORDER BY score DESC, u.unit_id \
             LIMIT ?6",
        )
        .map_err(sql_err)?;
    let rows = stmt
        .query_map(
            params![
                PATH_WEIGHT,
                SUMMARY_WEIGHT,
                BEHAVIOUR_WEIGHT,
                expression,
                repo_id,
                limit
            ],
            |row| {
                Ok(RouteItem {
                    unit_id: row.get(0)?,
                    rel_path: row.get(1)?,
                    score: row.get(2)?,
                    summary: row.get(3)?,
                    commit_sha: row.get(4)?,
                    stale: row.get::<_, i64>(5)? != 0,
                    behaviour: row.get(6)?,
                })
            },
        )
        .map_err(sql_err)?;
    rows.collect::<Result<Vec<_>, _>>().map_err(sql_err)
}

/// Turn a question into an FTS5 MATCH expression. Return an empty string if no term stays.
///
/// Steps: `tokens`; drop stop words; remove duplicates; prefix match for terms of 4 or more
/// letters; join with OR. Each term is in double quotes. A token has only a-z and 0-9, so
/// the quotes are enough for FTS5 safety.
pub fn match_expression(query: &str) -> String {
    let mut seen: HashSet<String> = HashSet::new();
    let mut parts: Vec<String> = Vec::new();
    for term in tokens(query) {
        if STOP_WORDS.contains(&term.as_str()) || QUESTION_WORDS.contains(&term.as_str()) {
            continue;
        }
        if parts.len() >= MAX_QUERY_TERMS {
            break;
        }
        if seen.insert(term.clone()) {
            parts.push(if term.len() >= 4 {
                format!("\"{term}\"*")
            } else {
                format!("\"{term}\"")
            });
        }
    }
    parts.join(" OR ")
}

/// Split text into lower-case tokens. A camelCase name gives one token for each word.
/// A token has only a-z and 0-9, and at least 2 characters.
pub fn tokens(text: &str) -> Vec<String> {
    let mut spaced = String::with_capacity(text.len() + 8);
    let mut previous: Option<char> = None;
    for c in text.chars() {
        if previous.is_some_and(|p| p.is_ascii_lowercase()) && c.is_ascii_uppercase() {
            spaced.push(' ');
        }
        spaced.push(c);
        previous = Some(c);
    }
    spaced
        .to_lowercase()
        .split(|c: char| !(c.is_ascii_lowercase() || c.is_ascii_digit()))
        .filter(|token| token.len() > 1)
        .map(str::to_string)
        .collect()
}

/// Normalize a path: forward slashes, lower-case drive, no trailing slash.
/// The path becomes absolute first. The function does not follow symbolic links.
pub fn normalize_root(path: &Path) -> String {
    let absolute = std::path::absolute(path).unwrap_or_else(|_| path.to_path_buf());
    let text = absolute.to_string_lossy().into_owned();
    let text = text.strip_prefix(r"\\?\").unwrap_or(&text);
    let mut value = text.replace('\\', "/");
    let mut chars = value.chars();
    if let (Some(first), Some(':')) = (chars.next(), chars.next()) {
        let lower: String = first.to_lowercase().collect();
        value.replace_range(..first.len_utf8(), &lower);
    }
    if value.chars().count() > 3 {
        value = value.trim_end_matches('/').to_string();
    }
    value
}

/// repo_id: first 16 hex digits of sha256 of the normalized absolute path.
pub fn repo_id_for(path: &Path) -> String {
    let digest = Sha256::digest(normalize_root(path).as_bytes());
    hex::encode(digest)[..16].to_string()
}

/// Return the tracked files of the repo (`git ls-files -z`).
pub fn tracked_files(repo_root: &Path) -> Result<Vec<String>, String> {
    let out = git(repo_root, &["ls-files", "-z"])?;
    Ok(String::from_utf8_lossy(&out)
        .split('\0')
        .filter(|item| !item.is_empty())
        .map(str::to_string)
        .collect())
}

/// Return tracked and non-ignored untracked files, with a stable cap.
pub fn all_files(repo_root: &Path) -> Result<Vec<String>, String> {
    let mut files = tracked_files(repo_root)?;
    let out = git(
        repo_root,
        &["ls-files", "--others", "--exclude-standard", "-z"],
    )?;
    let mut untracked = String::from_utf8_lossy(&out)
        .split('\0')
        // Git lists a nested repository as a folder with a trailing slash. It is not a file, so skip it.
        .filter(|item| !item.is_empty() && !item.ends_with('/'))
        .map(str::to_string)
        .collect::<Vec<_>>();
    untracked.sort();
    files.extend(untracked);
    files.sort();
    files.dedup();
    files.truncate(MAX_INDEX_FILES);
    Ok(files)
}

/// Return {tracked path: git blob hash} (`git ls-files -s -z`).
pub fn git_blobs(repo_root: &Path) -> Result<BTreeMap<String, String>, String> {
    let out = git(repo_root, &["ls-files", "-s", "-z"])?;
    let mut blobs = BTreeMap::new();
    for item in String::from_utf8_lossy(&out).split('\0') {
        let Some((meta, path)) = item.split_once('\t') else {
            continue;
        };
        let mut fields = meta.split_whitespace();
        if let (Some(_mode), Some(hash)) = (fields.next(), fields.next()) {
            blobs.insert(path.to_string(), hash.to_string());
        }
    }
    Ok(blobs)
}

/// Return the commit SHA of HEAD (`git rev-parse HEAD`).
pub fn head_sha(repo_root: &Path) -> Result<String, String> {
    let out = git(repo_root, &["rev-parse", "HEAD"])?;
    Ok(String::from_utf8_lossy(&out).trim().to_string())
}

/// Return the routing units: manifest folders, and folders at depth 1 or 2 with 3 or more source files.
pub fn find_units(files: &[String]) -> Vec<String> {
    let mut manifest_dirs: BTreeSet<&str> = BTreeSet::new();
    let mut source_count: HashMap<&str, usize> = HashMap::new();
    let mut markdown_count: HashMap<&str, usize> = HashMap::new();
    let mut root_markdown = false;
    for file in files {
        let name = file_name(file);
        if MANIFESTS.contains(&name) || file.ends_with(".csproj") {
            manifest_dirs.insert(parent_dir(file));
        }
        if !SOURCE_EXT.contains(&suffix_of(name).as_str()) {
            if suffix_of(name) == ".md" {
                if parent_dir(file) == "." {
                    root_markdown = true;
                } else {
                    *markdown_count.entry(parent_dir(file)).or_insert(0) += 1;
                }
            }
            continue;
        }
        // Count the file in the folders of depth 1 and depth 2.
        let mut ends = file.match_indices('/').map(|(index, _)| index);
        for _depth in 0..2 {
            match ends.next() {
                Some(end) => *source_count.entry(&file[..end]).or_insert(0) += 1,
                None => break,
            }
        }
    }
    let mut units: BTreeSet<&str> = manifest_dirs
        .into_iter()
        .filter(|dir| *dir != ".")
        .collect();
    units.extend(
        source_count
            .into_iter()
            .filter(|(_, n)| *n >= 3)
            .map(|(dir, _)| dir),
    );
    units.extend(
        markdown_count
            .into_iter()
            .filter(|(_, n)| *n > 0)
            .map(|(dir, _)| dir),
    );
    if root_markdown {
        units.insert(".");
    }
    units.into_iter().map(str::to_string).collect()
}

/// Return the deepest unit that contains the file, or "." for the repo root.
pub fn unit_for_file<'a>(path: &'a str, units: &HashSet<String>) -> &'a str {
    let mut end = path.len();
    while let Some(index) = path[..end].rfind('/') {
        let candidate = &path[..index];
        if units.contains(candidate) {
            return candidate;
        }
        end = index;
    }
    "."
}

/// Return {unit: source hash} for the current tracked files. This is cheap: no file is read.
pub fn source_hashes(repo_root: &Path) -> Result<BTreeMap<String, String>, String> {
    let files = all_files(repo_root)?;
    let blobs = git_blobs(repo_root)?;
    let untracked = files
        .iter()
        .filter(|file| !blobs.contains_key(*file))
        .cloned()
        .collect::<Vec<_>>();
    let hashes = git_hash_paths(repo_root, &untracked)?;
    let blobs = blobs.into_iter().chain(hashes).collect::<BTreeMap<_, _>>();
    let units = find_units(&files);
    let unit_set: HashSet<String> = units.iter().cloned().collect();
    let members = unit_members(&files, &unit_set);
    Ok(units
        .into_iter()
        .map(|unit| {
            let hash = source_hash(members.get(&unit).map_or(&[][..], |v| &v[..]), &blobs);
            (unit, hash)
        })
        .collect())
}

/// Summarize every routing unit of a repo. The result is the same for the same tracked files.
pub fn summarize_repo(repo_root: &Path) -> Result<RepoSummary, String> {
    let files = all_files(repo_root)?;
    let tracked = tracked_files(repo_root)?;
    let blobs = git_blobs(repo_root)?;
    let untracked = files
        .iter()
        .filter(|file| !tracked.contains(*file))
        .cloned()
        .collect::<Vec<_>>();
    let hashes = git_hash_paths(repo_root, &untracked)?;
    let blobs = blobs.into_iter().chain(hashes).collect::<BTreeMap<_, _>>();
    let units = find_units(&files);
    let unit_set: HashSet<String> = units.iter().cloned().collect();
    let members = unit_members(&files, &unit_set);
    let analysis = analyze_files(repo_root, &files, &units, &unit_set);

    let mut imports: HashMap<&str, Vec<(&str, usize)>> = HashMap::new();
    let mut imported_by: HashMap<&str, Vec<(&str, usize)>> = HashMap::new();
    for ((src, dst), count) in &analysis.edges {
        if unit_set.contains(src) && unit_set.contains(dst) {
            imports.entry(src).or_default().push((dst, *count));
            imported_by.entry(dst).or_default().push((src, *count));
        }
    }
    let ranked = |list: Option<&Vec<(&str, usize)>>| -> Vec<String> {
        let mut list = list.cloned().unwrap_or_default();
        list.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(b.0)));
        list.into_iter().map(|(unit, _)| unit.to_string()).collect()
    };

    let mut out = Vec::with_capacity(units.len());
    for unit in &units {
        let unit_files: &[String] = members.get(unit).map_or(&[], |v| &v[..]);
        let symbols: Vec<String> = analysis
            .symbols
            .get(unit)
            .map(|set| set.iter().cloned().collect())
            .unwrap_or_default();
        let text = summarize_unit(
            repo_root,
            unit,
            unit_files,
            &symbols,
            analysis.markdown.get(unit).map_or(&[][..], Vec::as_slice),
            &ranked(imports.get(unit.as_str())),
            &ranked(imported_by.get(unit.as_str())),
        );
        out.push(UnitSummary {
            rel_path: unit.clone(),
            summary: text,
            source_hash: source_hash(unit_files, &blobs),
        });
    }
    let edges: Vec<(String, String)> = analysis
        .edges
        .keys()
        .filter(|(src, dst)| unit_set.contains(src) && unit_set.contains(dst))
        .cloned()
        .collect();
    Ok(RepoSummary {
        commit_sha: head_sha(repo_root)?,
        units: out,
        edges,
    })
}

/// Return units that have no behaviour text for their current source hash.
pub fn units_needing_behaviour(
    conn: &Connection,
    repo_root: &Path,
) -> Vec<(String, String, String)> {
    let repo_id = repo_id_for(repo_root);
    let Ok(summary) = summarize_repo(repo_root) else {
        return Vec::new();
    };
    let Ok(files) = tracked_files(repo_root) else {
        return Vec::new();
    };
    let units: HashSet<String> = summary
        .units
        .iter()
        .map(|unit| unit.rel_path.clone())
        .collect();
    let members = unit_members(&files, &units);
    summary
        .units
        .into_iter()
        .filter_map(|unit| {
            let present = conn
                .query_row(
                    "SELECT 1 FROM unit_behaviour WHERE repo_id = ?1 AND unit = ?2 AND source_hash = ?3 AND text <> ''",
                    params![repo_id, unit.rel_path, unit.source_hash],
                    |_| Ok(()),
                )
                .is_ok();
            if present {
                return None;
            }
            let files = members.get(&unit.rel_path).map_or(&[][..], Vec::as_slice);
            Some((
                unit.rel_path.clone(),
                unit.source_hash,
                build_behaviour_input(repo_root, &unit.rel_path, &unit.summary, files),
            ))
        })
        .collect()
}

/// Store one behaviour text. A later import replaces the earlier row for the unit.
pub fn store_behaviour(
    conn: &Connection,
    repo_id: &str,
    unit: &str,
    source_hash: &str,
    prompt_version: i64,
    model: &str,
    text: &str,
) -> rusqlite::Result<()> {
    conn.execute(
        "INSERT INTO unit_behaviour (repo_id, unit, source_hash, prompt_version, model, text, created_at) \
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7) \
         ON CONFLICT(repo_id, unit) DO UPDATE SET source_hash = excluded.source_hash, \
         prompt_version = excluded.prompt_version, model = excluded.model, text = excluded.text, created_at = excluded.created_at",
        params![repo_id, unit, source_hash, prompt_version, model, text, now_text()],
    )?;
    Ok(())
}

fn build_behaviour_input(repo_root: &Path, unit: &str, summary: &str, files: &[String]) -> String {
    let mut file_list = files.iter().map(|path| file_name(path)).collect::<Vec<_>>();
    file_list.sort_unstable();
    let mut listed = file_list.join(", ");
    if listed.chars().count() > MAX_BEHAVIOUR_FILE_LIST_CHARS {
        listed = truncate_chars(&listed, MAX_BEHAVIOUR_FILE_LIST_CHARS);
        if let Some(index) = listed.rfind(',') {
            listed.truncate(index);
        }
        listed.push_str(", ...");
    }
    let head = format!(
        "Unit path: {unit}\nSummary: {summary}\nFiles ({}): {listed}\n",
        files.len()
    );
    let chosen = select_behaviour_files(repo_root, files);
    let mut output = head.clone();
    let mut remaining = MAX_BEHAVIOUR_INPUT_CHARS.saturating_sub(head.chars().count());
    for (position, path) in chosen.iter().enumerate() {
        let title = format!("\n--- excerpt of {}\n", file_name(path));
        let left = chosen.len() - position;
        let share = remaining.saturating_sub(title.chars().count() * left) / left;
        if share == 0 {
            break;
        }
        let body = behaviour_excerpt(repo_root, path, share);
        if body.trim().is_empty() {
            continue;
        }
        output.push_str(&title);
        output.push_str(&body);
        output.push('\n');
        remaining = remaining.saturating_sub(title.chars().count() + body.chars().count() + 1);
    }
    truncate_chars(&output, MAX_BEHAVIOUR_INPUT_CHARS)
}

fn select_behaviour_files(repo_root: &Path, files: &[String]) -> Vec<String> {
    let mut ranked = Vec::new();
    for path in files {
        let lower = path.to_lowercase();
        let name = file_name(&lower);
        let suffix = suffix_of(name);
        if !SOURCE_EXT.contains(&suffix.as_str())
            || lower.starts_with("test/")
            || lower.starts_with("tests/")
            || lower.starts_with("spec/")
            || lower.starts_with("__tests__/")
            || lower.contains("/test/")
            || lower.contains("/tests/")
            || lower.contains("/__tests__/")
            || lower.contains("/spec/")
            || name.starts_with("test_")
            || name.ends_with("_test.py")
            || name.ends_with("_test.rs")
            || name.ends_with("_test.js")
            || name.ends_with("_test.ts")
            || name.ends_with("_test.tsx")
            || name.ends_with("_test.go")
            || name.ends_with("_test.cs")
            || name.ends_with("_test.java")
            || name.ends_with("_test.kt")
            || name.ends_with("_test.swift")
            || name.ends_with("_test.dart")
            || name.ends_with("_test.rb")
            || name.ends_with("_test.php")
            || name.contains(".test.")
            || name.contains(".spec.")
            || lower.contains("secret")
            || lower.contains("credential")
            || lower.contains("password")
            || lower.contains("private_key")
            || name.ends_with(".env")
            || name.ends_with(".pem")
            || name.ends_with(".key")
            || lower.contains(".min.")
            || lower.contains(".bundle.")
            || lower.contains(".generated.")
            || name.ends_with(".g.dart")
            || name.ends_with(".designer.cs")
        {
            continue;
        }
        let Ok(metadata) = fs::metadata(repo_root.join(path)) else {
            continue;
        };
        if metadata.len() == 0 || metadata.len() > MAX_FILE_BYTES {
            continue;
        }
        let stem = stem_of(name);
        let priority = if BEHAVIOUR_ENTRY_STEMS.contains(&stem) {
            0
        } else {
            1
        };
        ranked.push((priority, Reverse(metadata.len()), path.clone()));
    }
    ranked.sort();
    ranked
        .into_iter()
        .take(MAX_BEHAVIOUR_FILES)
        .map(|(_, _, path)| path)
        .collect()
}

fn behaviour_excerpt(repo_root: &Path, path: &str, max_chars: usize) -> String {
    let text = read_text(repo_root, path);
    let body = text
        .lines()
        .take(BEHAVIOUR_EXCERPT_LINES)
        .map(|line| {
            truncate_chars(line, BEHAVIOUR_LINE_CHARS)
                .trim_end()
                .to_string()
        })
        .collect::<Vec<_>>()
        .join("\n");
    truncate_chars(&body, max_chars)
}

fn truncate_chars(text: &str, max: usize) -> String {
    text.chars().take(max).collect()
}

// ---------------------------------------------------------------------------------------------
// Git and files
// ---------------------------------------------------------------------------------------------

fn git(repo_root: &Path, args: &[&str]) -> Result<Vec<u8>, String> {
    let mut command = Command::new("git");
    command
        .arg("-C")
        .arg(repo_root)
        .args(args)
        .stdin(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        // CREATE_NO_WINDOW: do not open a console window.
        command.creation_flags(0x0800_0000);
    }
    let output = command
        .output()
        .map_err(|e| format!("cannot start git: {e}"))?;
    if !output.status.success() {
        return Err(format!(
            "git {} failed: {}",
            args.first().copied().unwrap_or(""),
            String::from_utf8_lossy(&output.stderr).trim()
        ));
    }
    Ok(output.stdout)
}

fn git_hash_paths(repo_root: &Path, paths: &[String]) -> Result<BTreeMap<String, String>, String> {
    if paths.is_empty() {
        return Ok(BTreeMap::new());
    }
    let mut command = Command::new("git");
    command
        .arg("-C")
        .arg(repo_root)
        .args(["hash-object", "--stdin-paths"]);
    command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x0800_0000);
    }
    let mut child = command
        .spawn()
        .map_err(|e| format!("cannot start git: {e}"))?;
    if let Some(mut stdin) = child.stdin.take() {
        use std::io::Write;
        for path in paths {
            stdin
                .write_all(path.as_bytes())
                .map_err(|e| e.to_string())?;
            stdin.write_all(b"\n").map_err(|e| e.to_string())?;
        }
    }
    let output = child.wait_with_output().map_err(|e| e.to_string())?;
    if !output.status.success() {
        return Err(format!(
            "git hash-object failed: {}",
            String::from_utf8_lossy(&output.stderr).trim()
        ));
    }
    let hashes = String::from_utf8_lossy(&output.stdout)
        .lines()
        .map(str::to_owned)
        .collect::<Vec<_>>();
    Ok(paths.iter().cloned().zip(hashes).collect())
}

/// Read a text file. Return an empty string for a missing, large or unreadable file.
fn read_text(repo_root: &Path, rel: &str) -> String {
    let full = repo_root.join(rel);
    match fs::metadata(&full) {
        Ok(meta) if meta.is_file() && meta.len() <= MAX_FILE_BYTES => {}
        _ => return String::new(),
    }
    fs::read(&full)
        .map(|bytes| {
            if bytes.contains(&0) {
                String::new()
            } else {
                String::from_utf8_lossy(&bytes).into_owned()
            }
        })
        .unwrap_or_default()
}

fn markdown_terms(text: &str) -> Vec<String> {
    let mut terms = Vec::new();
    let mut front_matter = false;
    for (number, line) in text.lines().enumerate() {
        let line = line.trim();
        if number == 0 && line == "---" {
            front_matter = true;
            continue;
        }
        if front_matter {
            if line == "---" {
                front_matter = false;
                continue;
            }
            if let Some(value) = line.strip_prefix("title:") {
                terms.push(trim(value.trim().trim_matches(['\"', '\'']), 120));
            }
            continue;
        }
        if let Some(value) = line.strip_prefix("# ") {
            terms.push(trim(value, 120));
        }
        if let Some(value) = line.strip_prefix("## ") {
            terms.push(trim(value, 120));
        }
        let mut rest = line;
        while let Some(start) = rest.find("[[") {
            let after = &rest[start + 2..];
            let Some(end) = after.find("]]") else { break };
            terms.push(trim(after[..end].split('|').next().unwrap_or(""), 80));
            rest = &after[end + 2..];
        }
        let chars = line.as_bytes();
        for (index, byte) in chars.iter().enumerate() {
            if *byte == b'#' && (index == 0 || chars[index - 1].is_ascii_whitespace()) {
                let end = chars[index + 1..]
                    .iter()
                    .position(|c| !c.is_ascii_alphanumeric() && *c != b'_' && *c != b'-')
                    .map_or(chars.len(), |n| index + 1 + n);
                if end > index + 1 {
                    terms.push(line[index..end].to_owned());
                }
            }
        }
    }
    terms
        .into_iter()
        .filter(|term| !term.is_empty())
        .take(MAX_SYMBOLS)
        .collect()
}

fn unit_id(repo_id: &str, rel_path: &str) -> String {
    format!("{repo_id}:{rel_path}")
}

fn now_text() -> String {
    chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
}

pub(crate) fn file_name(path: &str) -> &str {
    path.rsplit('/').next().unwrap_or(path)
}

pub(crate) fn parent_dir(path: &str) -> &str {
    path.rfind('/').map_or(".", |index| &path[..index])
}

/// Lower-case file suffix with the dot, or an empty string.
pub(crate) fn suffix_of(name: &str) -> String {
    match name.rfind('.') {
        Some(index) if index > 0 && index + 1 < name.len() => name[index..].to_lowercase(),
        _ => String::new(),
    }
}

fn stem_of(name: &str) -> &str {
    match name.rfind('.') {
        Some(index) if index > 0 && index + 1 < name.len() => &name[..index],
        _ => name,
    }
}

/// Return {unit: sorted files}. A file belongs to its deepest unit.
fn unit_members(files: &[String], units: &HashSet<String>) -> HashMap<String, Vec<String>> {
    let mut members: HashMap<String, Vec<String>> = HashMap::new();
    for file in files {
        members
            .entry(unit_for_file(file, units).to_string())
            .or_default()
            .push(file.clone());
    }
    for list in members.values_mut() {
        list.sort();
    }
    members
}

/// sha256 over the sorted (path, blob hash) pairs of the given files.
fn source_hash(paths: &[String], blobs: &BTreeMap<String, String>) -> String {
    let mut sorted: Vec<&String> = paths.iter().collect();
    sorted.sort();
    let mut hasher = Sha256::new();
    for path in sorted {
        hasher.update(path.as_bytes());
        hasher.update(b"\0");
        hasher.update(blobs.get(path).map_or("", String::as_str).as_bytes());
        hasher.update(b"\n");
    }
    hex::encode(hasher.finalize())
}

// ---------------------------------------------------------------------------------------------
// Symbols and import edges
// ---------------------------------------------------------------------------------------------

struct Analysis {
    /// Unit to the set of symbol names that the unit defines.
    symbols: BTreeMap<String, BTreeSet<String>>,
    /// (importer unit, imported unit) to the number of imports.
    edges: BTreeMap<(String, String), usize>,
    markdown: BTreeMap<String, Vec<String>>,
}

fn analyze_files(
    repo_root: &Path,
    files: &[String],
    units: &[String],
    unit_set: &HashSet<String>,
) -> Analysis {
    let file_set: HashSet<&str> = files.iter().map(String::as_str).collect();
    let mut py_modules: HashMap<String, &str> = HashMap::new();
    for rel in files {
        if let Some(stem) = rel.strip_suffix(".py") {
            let module = stem.replace('/', ".");
            let module = module
                .strip_suffix(".__init__")
                .map_or(module.clone(), str::to_string);
            py_modules.insert(module, rel);
        }
    }
    let mut analysis = Analysis {
        symbols: BTreeMap::new(),
        edges: BTreeMap::new(),
        markdown: BTreeMap::new(),
    };
    for rel in files {
        let unit = unit_for_file(rel, unit_set);
        if unit == "." {
            continue; // The repo root is not a unit. No summary and no edge uses it.
        }
        let suffix = suffix_of(file_name(rel));
        if suffix == ".md" {
            let terms = markdown_terms(&read_text(repo_root, rel));
            let list = analysis.markdown.entry(unit.to_string()).or_default();
            list.extend(terms);
            continue;
        }
        let is_js = JS_EXT.contains(&suffix.as_str());
        let is_py = suffix == ".py";
        let symbol_kind = is_js || matches!(suffix.as_str(), ".py" | ".rs" | ".go" | ".cs");
        let lower = rel.to_lowercase();
        let wants_symbols = symbol_kind
            && !lower.contains("test")
            && !rel.contains("/vendor/")
            && !rel.contains("node_modules");
        if !(wants_symbols || is_js || is_py) {
            continue;
        }
        let text = read_text(repo_root, rel);
        if wants_symbols {
            let mut names: Vec<&str> = Vec::new();
            scan_symbols(&suffix, is_js, &text, &mut names);
            let set = analysis.symbols.entry(unit.to_string()).or_default();
            for name in names.into_iter().filter(|name| !GENERIC.contains(name)) {
                set.insert(name.to_string());
            }
        }
        let mut targets: Vec<String> = Vec::new();
        if is_js {
            for spec in js_import_specs(&text) {
                let target = if spec.starts_with('@') || spec.starts_with('~') {
                    // Alias "@/x" or "~/x" means "<package root>/src/x".
                    let root = units.iter().find(|u| {
                        rel.strip_prefix(u.as_str())
                            .is_some_and(|r| r.starts_with("/src/"))
                    });
                    let joined = match root {
                        Some(root) => format!("{root}/src/{}", &spec[2..]),
                        None => format!("src/{}", &spec[2..]),
                    };
                    normpath(&joined)
                } else {
                    normpath(&format!("{}/{spec}", parent_dir(rel)))
                };
                if file_set.contains(target.as_str()) {
                    targets.push(target);
                    continue;
                }
                let found = JS_INDEX_SUFFIXES
                    .iter()
                    .map(|extra| format!("{target}{extra}"))
                    .find(|candidate| file_set.contains(candidate.as_str()));
                targets.extend(found);
            }
        } else if is_py {
            for module in py_import_modules(&text) {
                let parent_module = module.rsplit_once('.').map_or(module, |(head, _)| head);
                for key in [module, parent_module] {
                    if let Some(target) = py_modules.get(key) {
                        targets.push((*target).to_string());
                        break;
                    }
                }
            }
        }
        for target in targets {
            let dst = unit_for_file(&target, unit_set);
            if dst != unit && dst != "." {
                *analysis
                    .edges
                    .entry((unit.to_string(), dst.to_string()))
                    .or_insert(0) += 1;
            }
        }
    }
    analysis
}

/// Posix path normalization like `os.path.normpath` for a relative path.
pub(crate) fn normpath(path: &str) -> String {
    let mut stack: Vec<&str> = Vec::new();
    for part in path.split('/') {
        match part {
            "" | "." => {}
            ".." => {
                if stack.last().is_some_and(|last| *last != "..") {
                    stack.pop();
                } else {
                    stack.push("..");
                }
            }
            other => stack.push(other),
        }
    }
    if stack.is_empty() {
        ".".to_string()
    } else {
        stack.join("/")
    }
}

pub(crate) fn is_word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

/// Skip one or more white-space characters. Return `None` if there is none.
fn skip_ws1(text: &str) -> Option<&str> {
    let rest = text.trim_start();
    (rest.len() != text.len()).then_some(rest)
}

/// Read a name at the start of the text. Return (name, rest) if the name has enough characters.
fn take_name(
    text: &str,
    first_ok: impl Fn(char) -> bool,
    rest_ok: impl Fn(char) -> bool,
) -> Option<(&str, &str)> {
    let mut chars = text.char_indices();
    let (_, first) = chars.next()?;
    if !first_ok(first) {
        return None;
    }
    let mut end = first.len_utf8();
    let mut count = 1;
    for (index, c) in chars {
        if !rest_ok(c) {
            break;
        }
        end = index + c.len_utf8();
        count += 1;
    }
    (count >= MIN_SYMBOL_CHARS).then(|| (&text[..end], &text[end..]))
}

fn ident_start(c: char) -> bool {
    c.is_ascii_alphabetic() || c == '_'
}

fn js_ident_start(c: char) -> bool {
    c.is_ascii_alphabetic() || c == '_' || c == '$'
}

fn js_ident_rest(c: char) -> bool {
    is_word(c) || c == '$'
}

/// Collect the symbol names of one file. The rules follow SYMBOL_RE of week 0.
fn scan_symbols<'a>(suffix: &str, is_js: bool, text: &'a str, out: &mut Vec<&'a str>) {
    for line in text.lines() {
        if is_js {
            out.extend(js_symbol(line));
            continue;
        }
        match suffix {
            ".py" => out.extend(py_symbol(line)),
            ".rs" => out.extend(rs_symbol(line)),
            ".go" => out.extend(go_symbol(line)),
            ".cs" => cs_symbols(line, out),
            _ => {}
        }
    }
}

/// `class NAME`, `def NAME`, `async def NAME` at the start of the line.
fn py_symbol(line: &str) -> Option<&str> {
    ["class", "def", "async def"].iter().find_map(|keyword| {
        let rest = skip_ws1(line.strip_prefix(keyword)?)?;
        take_name(rest, ident_start, is_word).map(|(name, _)| name)
    })
}

/// `[pub[(...)]] fn|struct|enum|trait NAME`.
fn rs_symbol(line: &str) -> Option<&str> {
    let mut text = line.trim_start();
    if let Some(after_pub) = text.strip_prefix("pub") {
        let mut rest = after_pub;
        if rest.starts_with('(') {
            rest = &rest[rest.find(')')? + 1..];
        }
        text = skip_ws1(rest)?;
    }
    ["fn", "struct", "enum", "trait"]
        .iter()
        .find_map(|keyword| {
            let rest = skip_ws1(text.strip_prefix(keyword)?)?;
            take_name(rest, ident_start, is_word).map(|(name, _)| name)
        })
}

/// `func [(receiver)] NAME` or `type NAME` at the start of the line.
fn go_symbol(line: &str) -> Option<&str> {
    if let Some(after) = line.strip_prefix("func") {
        let trimmed = after.trim_start();
        let rest = if trimmed.starts_with('(') {
            trimmed
                .find(')')
                .map_or(after, |close| &trimmed[close + 1..])
        } else {
            after
        };
        if let Some(rest) = skip_ws1(rest) {
            return take_name(rest, ident_start, is_word).map(|(name, _)| name);
        }
        return None;
    }
    let rest = skip_ws1(line.strip_prefix("type")?)?;
    take_name(rest, ident_start, is_word).map(|(name, _)| name)
}

/// `class|interface|record|struct NAME` anywhere in the line. A line can have more than one.
fn cs_symbols<'a>(line: &'a str, out: &mut Vec<&'a str>) {
    let mut index = 0;
    while index < line.len() {
        let rest = &line[index..];
        let boundary = !line[..index].chars().next_back().is_some_and(is_word);
        let found = boundary
            .then(|| {
                ["class", "interface", "record", "struct"]
                    .iter()
                    .find_map(|keyword| {
                        let after = skip_ws1(rest.strip_prefix(keyword)?)?;
                        take_name(after, ident_start, is_word)
                    })
            })
            .flatten();
        match found {
            Some((name, remaining)) => {
                out.push(name);
                index = line.len() - remaining.len();
            }
            None => index += rest.chars().next().map_or(1, char::len_utf8),
        }
    }
}

/// `[export [default]] [async] function[*]|class NAME`, or `export const NAME =`.
fn js_symbol(line: &str) -> Option<&str> {
    let mut text = line.trim_start();
    if let Some(after) = text.strip_prefix("export").and_then(skip_ws1) {
        text = after;
        if let Some(after_default) = text.strip_prefix("default").and_then(skip_ws1) {
            text = after_default;
        }
    }
    if let Some(after) = text.strip_prefix("async").and_then(skip_ws1) {
        text = after;
    }
    let declared = if let Some(rest) = text.strip_prefix("function") {
        Some(rest.strip_prefix('*').unwrap_or(rest))
    } else {
        text.strip_prefix("class")
    };
    if let Some(rest) = declared.and_then(skip_ws1) {
        if let Some((name, _)) = take_name(rest, js_ident_start, js_ident_rest) {
            return Some(name);
        }
    }
    let rest = line
        .trim_start()
        .strip_prefix("export")
        .and_then(skip_ws1)?;
    let rest = rest.strip_prefix("const").and_then(skip_ws1)?;
    let (name, after) = take_name(rest, js_ident_start, js_ident_rest)?;
    after.trim_start().starts_with('=').then_some(name)
}

/// Find the relative import paths in JS or TS text: `from './x'`, `import './x'`,
/// `require('./x')`, `import('./x')`. A path starts with `./`, `../`, `@/` or `~/`.
fn js_import_specs(text: &str) -> Vec<&str> {
    let mut specs = Vec::new();
    let mut skip_until = 0;
    for (index, c) in text.char_indices() {
        if index < skip_until || (c != '\'' && c != '"') {
            continue;
        }
        let before = text[..index].trim_end();
        let had_space = before.len() != index;
        let after_keyword = (had_space && (before.ends_with("from") || before.ends_with("import")))
            || before.ends_with("require(")
            || before.ends_with("import(");
        if !after_keyword {
            continue;
        }
        let rest = &text[index + 1..];
        let Some(end) = rest.find(['\'', '"']) else {
            continue;
        };
        let spec = &rest[..end];
        let prefix_len = if spec.starts_with("../") {
            3
        } else if spec.starts_with("./") || spec.starts_with("@/") || spec.starts_with("~/") {
            2
        } else {
            continue;
        };
        if spec.len() > prefix_len {
            specs.push(spec);
            skip_until = index + 1 + end + 1;
        }
    }
    specs
}

/// Find the module names of `from X import` and `import X` at the start of a line.
fn py_import_modules(text: &str) -> Vec<&str> {
    let is_module_char = |c: char| is_word(c) || c == '.';
    let mut modules = Vec::new();
    for line in text.lines() {
        let line = line.trim_start();
        if let Some(rest) = line.strip_prefix("from").and_then(skip_ws1) {
            let end = rest
                .find(|c: char| !is_module_char(c))
                .unwrap_or(rest.len());
            if end > 0 && skip_ws1(&rest[end..]).is_some_and(|after| after.starts_with("import")) {
                modules.push(&rest[..end]);
            }
        } else if let Some(rest) = line.strip_prefix("import").and_then(skip_ws1) {
            let end = rest
                .find(|c: char| !is_module_char(c))
                .unwrap_or(rest.len());
            if end > 0 {
                modules.push(&rest[..end]);
            }
        }
    }
    modules
}

// ---------------------------------------------------------------------------------------------
// Summary text
// ---------------------------------------------------------------------------------------------

/// Cut text to at most `limit` characters, at a word boundary when possible.
fn trim(text: &str, limit: usize) -> String {
    let text = text.split_whitespace().collect::<Vec<_>>().join(" ");
    let chars: Vec<char> = text.chars().collect();
    if chars.len() <= limit {
        return text;
    }
    let mut cut: String = chars[..limit].iter().collect();
    if chars[limit] != ' ' {
        if let Some((head, _)) = cut.rsplit_once(' ') {
            cut = head.to_string();
        }
    }
    cut.trim_end_matches([' ', ',', ';', ':', '.']).to_string()
}

/// Join items with commas. Stop before the character budget is full.
fn joined(items: &[String], budget: usize) -> String {
    let mut out: Vec<&str> = Vec::new();
    let mut used = 0;
    for item in items {
        let length = item.chars().count();
        if used + length + 2 > budget {
            break;
        }
        out.push(item);
        used += length + 2;
    }
    out.join(", ")
}

/// Return at most 40 symbols as word phrases, most typical vocabulary first.
fn symbol_phrases(names: &[String]) -> Vec<String> {
    let phrases: BTreeSet<String> = names
        .iter()
        .map(|name| tokens(name).join(" "))
        .filter(|phrase| !phrase.is_empty())
        .collect();
    let mut frequency: HashMap<&str, usize> = HashMap::new();
    for phrase in &phrases {
        for word in phrase.split(' ') {
            *frequency.entry(word).or_insert(0) += 1;
        }
    }
    let typical = |phrase: &str| -> f64 {
        let words: Vec<&str> = phrase.split(' ').collect();
        let total: usize = words.iter().map(|word| frequency[word]).sum();
        -(total as f64) / words.len() as f64
    };
    let mut ranked: Vec<(f64, &String)> = phrases
        .iter()
        .map(|phrase| (typical(phrase), phrase))
        .collect();
    ranked.sort_by(|a, b| a.0.total_cmp(&b.0).then_with(|| a.1.cmp(b.1)));
    ranked
        .into_iter()
        .take(MAX_SYMBOLS)
        .map(|(_, phrase)| phrase.clone())
        .collect()
}

/// Unique file stems as words, in a stable order: shallow files first, then by name.
fn stem_words(paths: &[&String]) -> Vec<String> {
    let mut sorted: Vec<&&String> = paths.iter().collect();
    sorted.sort_by(|a, b| {
        a.matches('/')
            .count()
            .cmp(&b.matches('/').count())
            .then_with(|| a.cmp(b))
    });
    let mut seen: HashSet<String> = HashSet::new();
    let mut out = Vec::new();
    for path in sorted {
        let words = tokens(stem_of(file_name(path))).join(" ");
        if !words.is_empty() && seen.insert(words.clone()) {
            out.push(words);
        }
    }
    out
}

/// True for a test file. Same rule as _TEST_RE of the prototype. The path must be lower-case.
fn is_test_path(lower: &str) -> bool {
    let parts: Vec<&str> = lower.split('/').collect();
    let folders = &parts[..parts.len().saturating_sub(1)];
    if folders
        .iter()
        .any(|part| matches!(*part, "test" | "tests" | "__tests__" | "spec"))
    {
        return true;
    }
    if parts.iter().any(|part| part.starts_with("test_")) {
        return true;
    }
    ["test", "spec"].iter().any(|word| {
        ['.', '_', '-']
            .iter()
            .any(|sep| lower.contains(&format!("{sep}{word}.")))
    })
}

/// Return (name, description) from package.json, Cargo.toml or pyproject.toml of the unit.
fn manifest_info(repo_root: &Path, unit: &str) -> (String, String) {
    let mut name = String::new();
    let mut description = String::new();
    let json_text = read_text(repo_root, &format!("{unit}/package.json"));
    if let Ok(serde_json::Value::Object(map)) =
        serde_json::from_str::<serde_json::Value>(&json_text)
    {
        let text_of = |key: &str| match map.get(key) {
            Some(serde_json::Value::String(text)) => text.clone(),
            _ => String::new(),
        };
        name = text_of("name");
        description = text_of("description");
    }
    for (file_name, table) in [("Cargo.toml", "package"), ("pyproject.toml", "project")] {
        if !name.is_empty() && !description.is_empty() {
            break;
        }
        let Ok(bytes) = fs::read(repo_root.join(unit).join(file_name)) else {
            continue;
        };
        let (toml_name, toml_description) =
            toml_table_strings(&String::from_utf8_lossy(&bytes), table);
        if name.is_empty() {
            name = toml_name;
        }
        if description.is_empty() {
            description = toml_description;
        }
    }
    (name, description)
}

/// Read the string values of `name` and `description` in one TOML table.
/// The reader knows basic and literal single-line strings only. Other values give an empty string.
fn toml_table_strings(text: &str, table: &str) -> (String, String) {
    let mut in_table = false;
    let mut name = String::new();
    let mut description = String::new();
    for line in text.lines() {
        let line = line.trim();
        if line.starts_with('[') {
            in_table = line.trim_end_matches(' ') == format!("[{table}]");
            continue;
        }
        if !in_table {
            continue;
        }
        let Some((key, value)) = line.split_once('=') else {
            continue;
        };
        let target = match key.trim() {
            "name" => &mut name,
            "description" => &mut description,
            _ => continue,
        };
        if target.is_empty() {
            *target = toml_string(value.trim());
        }
    }
    (name, description)
}

fn toml_string(value: &str) -> String {
    if let Some(body) = value.strip_prefix('"') {
        if body.starts_with("\"\"") {
            return String::new(); // A multi-line string. The reader does not support it.
        }
        let mut out = String::new();
        let mut chars = body.chars();
        while let Some(c) = chars.next() {
            match c {
                '"' => return out,
                '\\' => match chars.next() {
                    Some('n') => out.push('\n'),
                    Some('t') => out.push('\t'),
                    Some(other) => out.push(other),
                    None => break,
                },
                other => out.push(other),
            }
        }
        return out;
    }
    if let Some(body) = value.strip_prefix('\'') {
        if let Some(end) = body.find('\'') {
            return body[..end].to_string();
        }
    }
    String::new()
}

/// First text paragraph of a README, without headings, badges and markup.
fn first_paragraph(text: &str, limit: usize) -> String {
    let text = strip_html_comments(text);
    let mut blocks: Vec<Vec<&str>> = vec![Vec::new()];
    for line in text.lines() {
        if line.trim().is_empty() {
            if !blocks.last().is_some_and(Vec::is_empty) {
                blocks.push(Vec::new());
            }
        } else if let Some(block) = blocks.last_mut() {
            block.push(line);
        }
    }
    const SKIP: &[&str] = &["#", "![", "[![", "<", "```", "---", "===", "|", "<!--"];
    for block in blocks {
        let lines: Vec<String> = block
            .iter()
            .map(|line| line.trim())
            .filter(|line| !line.is_empty() && !SKIP.iter().any(|prefix| line.starts_with(prefix)))
            .map(strip_links)
            .collect();
        let paragraph = trim(&lines.join(" "), limit);
        if paragraph.chars().count() >= 10 {
            return paragraph;
        }
    }
    String::new()
}

fn strip_html_comments(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(start) = rest.find("<!--") {
        out.push_str(&rest[..start]);
        out.push(' ');
        match rest[start..].find("-->") {
            Some(end) => rest = &rest[start + end + 3..],
            None => return out,
        }
    }
    out.push_str(rest);
    out
}

/// Replace `[text](target)` with `text`.
fn strip_links(line: &str) -> String {
    let mut out = String::with_capacity(line.len());
    let mut rest = line;
    while let Some(open) = rest.find('[') {
        let after = &rest[open + 1..];
        let link = after.find(']').and_then(|close| {
            let target = after[close + 1..].strip_prefix('(')?;
            let end = target.find(')')?;
            Some((&after[..close], &target[end + 1..]))
        });
        match link {
            Some((label, tail)) => {
                out.push_str(&rest[..open]);
                out.push_str(label);
                rest = tail;
            }
            None => {
                out.push_str(&rest[..=open]);
                rest = after;
            }
        }
    }
    out.push_str(rest);
    out
}

/// First paragraph of the README that is directly inside the unit.
fn readme_paragraph(repo_root: &Path, unit: &str, unit_files: &[String]) -> String {
    let mut names: Vec<&String> = unit_files
        .iter()
        .filter(|file| {
            parent_dir(file) == unit && file_name(file).to_lowercase().starts_with("readme")
        })
        .collect();
    names.sort();
    names.first().map_or(String::new(), |name| {
        first_paragraph(&read_text(repo_root, name), MAX_README_CHARS)
    })
}

/// Build the summary text of one unit.
///
/// Sections in order: unit, manifest name and description, README paragraph, symbols,
/// files, imports, imported by, tests.
fn summarize_unit(
    repo_root: &Path,
    unit: &str,
    unit_files: &[String],
    symbols: &[String],
    markdown: &[String],
    imports: &[String],
    imported_by: &[String],
) -> String {
    let (tests, own): (Vec<&String>, Vec<&String>) = unit_files
        .iter()
        .partition(|f| is_test_path(&f.to_lowercase()));
    let (name, description) = manifest_info(repo_root, unit);
    let prefix = format!("{unit}/");
    let folders: BTreeSet<String> = own
        .iter()
        .filter_map(|file| file.strip_prefix(&prefix))
        .filter_map(|rest| rest.split_once('/').map(|(folder, _)| folder.to_string()))
        .collect();
    let manifest = [name, trim(&description, 200)]
        .into_iter()
        .filter(|part| !part.is_empty())
        .collect::<Vec<_>>()
        .join(". ");
    let mut file_items: Vec<String> = folders.into_iter().collect();
    file_items.extend(stem_words(&own));
    let listed = |items: &[String]| {
        items
            .iter()
            .take(MAX_LISTED_UNITS)
            .cloned()
            .collect::<Vec<_>>()
    };
    let parts: [(usize, String); 9] = [
        (BUDGET_UNIT, format!("unit {unit}")),
        (BUDGET_MANIFEST, manifest),
        (
            MAX_SUMMARY_CHARS,
            readme_paragraph(repo_root, unit, unit_files),
        ),
        (
            BUDGET_SYMBOLS,
            if symbols.is_empty() {
                String::new()
            } else {
                format!(
                    "symbols {}",
                    joined(&symbol_phrases(symbols), BUDGET_SYMBOLS)
                )
            },
        ),
        (
            BUDGET_SYMBOLS,
            if markdown.is_empty() {
                String::new()
            } else {
                format!("markdown {}", joined(markdown, BUDGET_SYMBOLS))
            },
        ),
        (
            BUDGET_FILES,
            if own.is_empty() {
                String::new()
            } else {
                format!("files {}", joined(&file_items, BUDGET_FILES))
            },
        ),
        (
            BUDGET_IMPORTS,
            if imports.is_empty() {
                String::new()
            } else {
                format!("imports {}", joined(&listed(imports), BUDGET_IMPORTS))
            },
        ),
        (
            BUDGET_IMPORTED_BY,
            if imported_by.is_empty() {
                String::new()
            } else {
                format!(
                    "imported by {}",
                    joined(&listed(imported_by), BUDGET_IMPORTED_BY)
                )
            },
        ),
        (
            BUDGET_TESTS,
            if tests.is_empty() {
                String::new()
            } else {
                format!("tests {}", joined(&stem_words(&tests), BUDGET_TESTS))
            },
        ),
    ];
    let text = parts
        .iter()
        .filter(|(_, value)| !value.is_empty())
        .map(|(budget, value)| trim(value, *budget))
        .collect::<Vec<_>>()
        .join(". ");
    trim(&text, MAX_SUMMARY_CHARS)
}
