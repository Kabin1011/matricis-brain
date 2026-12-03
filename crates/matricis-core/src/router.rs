//! Router. Port of proto/router. STUB: owner M2-C.
use rusqlite::Connection;
use serde::Serialize;
use std::path::Path;

#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct RouteItem {
    pub unit_id: String,
    pub rel_path: String,
    pub score: f64,
    pub summary: String,
    pub commit_sha: String,
    pub stale: bool,
}

/// Index (or re-index) one git repo: units, summaries, source hashes, FTS5 rows. Return the repo_id.
pub fn index_repo(_conn: &Connection, _repo_root: &Path) -> Result<String, String> {
    todo!("M2-C")
}

/// Return at most k units for the query. k is 1 to 10.
pub fn route(_conn: &Connection, _query: &str, _k: usize, _repo_id: Option<&str>) -> Result<Vec<RouteItem>, String> {
    todo!("M2-C")
}
