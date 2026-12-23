//! Shared logic for Matricis MVP-1.
//!
//! Modules:
//! - `coord`: coordination engine. It must give the same results as spec/reference/coord_model.py
//!   for all scenarios in spec/scenarios.
//! - `store`: SQLite store (WAL, FTS5), migrations, integrity check, backup.
//! - `facts`: what one source file is, defines and imports.
//! - `history`: components of a repository at one commit, and what the commit changed.
//! - `router`: routing units, deterministic summaries, FTS5 route() (port of proto/router).

pub mod coord;
pub mod facts;
pub mod history;
pub mod router;
pub mod store;

/// Version of this build. The release workflow sets `MATRICIS_VERSION`. A build on a computer of a
/// developer ends with `-dev`.
pub const VERSION: &str = match option_env!("MATRICIS_VERSION") {
    Some(version) => version,
    None => concat!(env!("CARGO_PKG_VERSION"), "-dev"),
};

/// Version of the protocol (spec, section 6).
pub const PROTOCOL_VERSION: u32 = 0;

/// Data model v0 (spec, section 5). Applied in one transaction at daemon start.
pub const MIGRATION_0001: &str = include_str!("../migrations/0001_init.sql");
pub const MIGRATION_0002: &str = include_str!("../migrations/0002_behaviour.sql");
pub const MIGRATION_0003: &str = include_str!("../migrations/0003_index_stats.sql");

#[cfg(test)]
mod tests {
    #[test]
    fn migration_creates_core_tables() {
        for table in [
            "repo", "unit", "session", "intent", "claim", "event", "message",
        ] {
            assert!(super::MIGRATION_0001.contains(&format!("CREATE TABLE {table} ")));
        }
    }
}
