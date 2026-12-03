//! SQLite store. STUB: owner M2-C.
use rusqlite::Connection;
use std::path::Path;

/// Open or create the database, set WAL, run the integrity check and the migrations.
pub fn open(_path: &Path) -> rusqlite::Result<Connection> {
    todo!("M2-C")
}
