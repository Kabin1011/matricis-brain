//! SQLite store: open, WAL, integrity check, migrations and online backup.
//!
//! Rules:
//! - `open` creates the parent folder and the database file.
//! - `open` sets WAL, foreign keys and a busy timeout of 2 seconds.
//! - `open` runs `PRAGMA integrity_check`. A damaged file is renamed and a new file is created.
//! - Migrations run in one transaction. The table `schema_version` holds the applied versions.
//! - `backup` uses the SQLite online backup API. It keeps the newest N backup files.
use rusqlite::backup::Backup;
use rusqlite::{ffi, params, Connection, ErrorCode, OpenFlags, TransactionBehavior};
use std::cell::RefCell;
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

/// Time that SQLite waits for a lock, in milliseconds.
pub const BUSY_TIMEOUT_MS: u64 = 2000;

/// All migrations in order: (version, SQL). To add a migration, append one entry.
/// Versions must rise by one. Never change an entry that was released.
pub static MIGRATIONS: &[(u32, &str)] = &[
    (1, crate::MIGRATION_0001),
    (2, crate::MIGRATION_0002),
    (3, crate::MIGRATION_0003),
];

/// File name prefix and suffix of the backup files.
const BACKUP_PREFIX: &str = "matricis-";
const BACKUP_SUFFIX: &str = ".db";

thread_local! {
    static LAST_OPEN_NOTE: RefCell<Option<String>> = const { RefCell::new(None) };
}

/// Return the note of the last `open` call in this thread.
/// The note is `Some` only if `open` replaced a damaged database file.
pub fn last_open_note() -> Option<String> {
    LAST_OPEN_NOTE.with(|cell| cell.borrow().clone())
}

/// Return the highest migration version that this build knows.
pub fn latest_version() -> u32 {
    MIGRATIONS
        .iter()
        .map(|(version, _)| *version)
        .max()
        .unwrap_or(0)
}

/// Open or create the database, set WAL, run the integrity check and the migrations.
/// The note of the call is available with `last_open_note`.
pub fn open(path: &Path) -> rusqlite::Result<Connection> {
    let (conn, note) = open_with_note(path)?;
    LAST_OPEN_NOTE.with(|cell| *cell.borrow_mut() = note);
    Ok(conn)
}

/// Same as `open`. Also return a note if the old file was damaged and was moved away.
pub fn open_with_note(path: &Path) -> rusqlite::Result<(Connection, Option<String>)> {
    if let Some(parent) = path.parent() {
        if !parent.as_os_str().is_empty() {
            fs::create_dir_all(parent).map_err(|e| io_error("cannot create folder", parent, &e))?;
        }
    }
    let mut note = None;
    let mut conn = match open_checked(path)? {
        Opened::Healthy(conn) => conn,
        Opened::Damaged(reason) => {
            let moved = quarantine(path)?;
            note = Some(format!(
                "database file was damaged ({reason}); moved to {}; created a new database",
                moved.display()
            ));
            match open_checked(path)? {
                Opened::Healthy(conn) => conn,
                Opened::Damaged(reason) => {
                    return Err(custom_error(format!(
                        "new database file is damaged: {reason}"
                    )));
                }
            }
        }
    };
    migrate(&mut conn)?;
    Ok((conn, note))
}

/// Open a second connection to a database that `open` has already prepared.
/// The connection can read and write. It does not check the integrity and does not migrate.
/// Use it for a long job (index build) so that the main connection stays free.
pub fn open_secondary(path: &Path) -> rusqlite::Result<Connection> {
    let conn = Connection::open(path)?;
    conn.busy_timeout(Duration::from_millis(BUSY_TIMEOUT_MS))?;
    conn.pragma_update(None, "foreign_keys", true)?;
    Ok(conn)
}

/// Open a read-only connection to a database that `open` has already prepared (WAL mode).
/// A reader does not wait for a writer and does not block a writer.
pub fn open_read_only(path: &Path) -> rusqlite::Result<Connection> {
    let conn = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    conn.busy_timeout(Duration::from_millis(BUSY_TIMEOUT_MS))?;
    Ok(conn)
}

/// Open a new database in memory. Foreign keys are on. The migrations are applied.
pub fn open_in_memory() -> rusqlite::Result<Connection> {
    let mut conn = Connection::open_in_memory()?;
    conn.pragma_update(None, "foreign_keys", true)?;
    migrate(&mut conn)?;
    Ok(conn)
}

/// Copy the database to a new file in `dest_dir` with the online backup API.
/// Then delete the oldest backup files so that at most `keep` files stay (`keep` is at least 1).
/// Return the path of the new file.
pub fn backup(conn: &Connection, dest_dir: &Path, keep: usize) -> rusqlite::Result<PathBuf> {
    fs::create_dir_all(dest_dir).map_err(|e| io_error("cannot create folder", dest_dir, &e))?;
    let (final_path, part_path) = new_backup_paths(dest_dir);
    {
        let mut dst = Connection::open(&part_path)?;
        {
            let copy = Backup::new(conn, &mut dst)?;
            copy.run_to_completion(256, Duration::from_millis(2), None)?;
        }
        dst.close().map_err(|(_, e)| e)?;
    }
    fs::rename(&part_path, &final_path)
        .map_err(|e| io_error("cannot rename backup", &part_path, &e))?;
    prune_backups(dest_dir, keep.max(1));
    Ok(final_path)
}

/// Return the file names of the backups in `dest_dir`, newest first.
pub fn list_backups(dest_dir: &Path) -> Vec<PathBuf> {
    let mut names: Vec<String> = match fs::read_dir(dest_dir) {
        Ok(entries) => entries
            .filter_map(|entry| entry.ok())
            .filter_map(|entry| entry.file_name().into_string().ok())
            .filter(|name| name.starts_with(BACKUP_PREFIX) && name.ends_with(BACKUP_SUFFIX))
            .collect(),
        Err(_) => Vec::new(),
    };
    // The time stamp in the name sorts in time order.
    names.sort_unstable_by(|a, b| b.cmp(a));
    names.into_iter().map(|name| dest_dir.join(name)).collect()
}

// ---------------------------------------------------------------------------------------------
// Internal parts
// ---------------------------------------------------------------------------------------------

enum Opened {
    Healthy(Connection),
    Damaged(String),
}

/// Open the file, set the pragmas and check the integrity.
fn open_checked(path: &Path) -> rusqlite::Result<Opened> {
    let conn = Connection::open(path)?;
    match configure_and_check(&conn) {
        Ok(None) => Ok(Opened::Healthy(conn)),
        Ok(Some(reason)) => {
            // Close the file before the caller renames it.
            drop(conn);
            Ok(Opened::Damaged(reason))
        }
        Err(e) if is_corruption(&e) => {
            drop(conn);
            Ok(Opened::Damaged(e.to_string()))
        }
        Err(e) => Err(e),
    }
}

/// Return `None` for a healthy database. Return the reason for a damaged database.
fn configure_and_check(conn: &Connection) -> rusqlite::Result<Option<String>> {
    conn.busy_timeout(Duration::from_millis(BUSY_TIMEOUT_MS))?;
    let mode: String =
        conn.pragma_update_and_check(None, "journal_mode", "WAL", |row| row.get(0))?;
    if !mode.eq_ignore_ascii_case("wal") {
        return Err(custom_error(format!(
            "cannot set WAL mode (mode is {mode})"
        )));
    }
    conn.pragma_update(None, "foreign_keys", true)?;
    let mut stmt = conn.prepare("PRAGMA integrity_check")?;
    let lines: Vec<String> = stmt
        .query_map([], |row| row.get(0))?
        .collect::<Result<_, _>>()?;
    if lines.len() == 1 && lines[0] == "ok" {
        Ok(None)
    } else {
        let first: Vec<&str> = lines.iter().take(3).map(String::as_str).collect();
        Ok(Some(format!("integrity_check: {}", first.join("; "))))
    }
}

fn is_corruption(error: &rusqlite::Error) -> bool {
    matches!(
        error.sqlite_error_code(),
        Some(ErrorCode::DatabaseCorrupt) | Some(ErrorCode::NotADatabase)
    )
}

/// Rename the damaged file (and its WAL files) to `<name>.corrupt-<timestamp>`.
fn quarantine(path: &Path) -> rusqlite::Result<PathBuf> {
    let name = path
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_else(|| "matricis.db".to_string());
    let stamp = chrono::Utc::now().format("%Y%m%dT%H%M%S%3fZ").to_string();
    let mut target_name = format!("{name}.corrupt-{stamp}");
    let mut counter = 1;
    while path.with_file_name(&target_name).exists() {
        target_name = format!("{name}.corrupt-{stamp}-{counter}");
        counter += 1;
    }
    let target = path.with_file_name(&target_name);
    fs::rename(path, &target).map_err(|e| io_error("cannot rename damaged file", path, &e))?;
    // A stale WAL file must not attach to the new database. Move it with the old file.
    for suffix in ["-wal", "-shm"] {
        let side = path.with_file_name(format!("{name}{suffix}"));
        if side.exists() {
            let side_target = path.with_file_name(format!("{target_name}{suffix}"));
            if fs::rename(&side, &side_target).is_err() {
                let _ = fs::remove_file(&side);
            }
        }
    }
    Ok(target)
}

fn current_version(conn: &Connection) -> rusqlite::Result<u32> {
    let has_table: bool = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version')",
        [],
        |row| row.get(0),
    )?;
    if !has_table {
        return Ok(0);
    }
    conn.query_row(
        "SELECT COALESCE(MAX(version), 0) FROM schema_version",
        [],
        |row| row.get(0),
    )
}

/// Apply all new migrations in one transaction.
fn migrate(conn: &mut Connection) -> rusqlite::Result<()> {
    let latest = latest_version();
    let seen = current_version(conn)?;
    if seen > latest {
        return Err(custom_error(format!(
            "database schema version {seen} is newer than this program (version {latest})"
        )));
    }
    if seen == latest {
        return Ok(());
    }
    let tx = conn.transaction_with_behavior(TransactionBehavior::Immediate)?;
    // Read the version again. Another process can have migrated since the first read.
    let current = current_version(&tx)?;
    for (version, sql) in MIGRATIONS.iter().filter(|(version, _)| *version > current) {
        tx.execute_batch(sql)?;
        tx.execute(
            "INSERT INTO schema_version (version, applied_at) VALUES (?1, ?2)",
            params![version, now_text()],
        )?;
    }
    tx.commit()
}

fn now_text() -> String {
    chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
}

/// Return a new unique pair (final path, temporary path) for a backup.
fn new_backup_paths(dest_dir: &Path) -> (PathBuf, PathBuf) {
    loop {
        let stamp = chrono::Utc::now().format("%Y%m%dT%H%M%S%6fZ").to_string();
        let final_path = dest_dir.join(format!("{BACKUP_PREFIX}{stamp}{BACKUP_SUFFIX}"));
        let part_path = dest_dir.join(format!("{BACKUP_PREFIX}{stamp}{BACKUP_SUFFIX}.part"));
        if !final_path.exists() && !part_path.exists() {
            return (final_path, part_path);
        }
        std::thread::sleep(Duration::from_millis(1));
    }
}

fn prune_backups(dest_dir: &Path, keep: usize) {
    for old in list_backups(dest_dir).into_iter().skip(keep) {
        // A file that cannot be deleted stays. The next backup tries again.
        let _ = fs::remove_file(old);
    }
}

fn custom_error(message: String) -> rusqlite::Error {
    rusqlite::Error::SqliteFailure(ffi::Error::new(ffi::SQLITE_ERROR), Some(message))
}

fn io_error(what: &str, path: &Path, error: &std::io::Error) -> rusqlite::Error {
    rusqlite::Error::SqliteFailure(
        ffi::Error::new(ffi::SQLITE_CANTOPEN),
        Some(format!("{what} {}: {error}", path.display())),
    )
}
