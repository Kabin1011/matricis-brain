//! Tests of the store (open, migrations, corrupt file, backup) and of the router.
use matricis_core::router::{self, RouteItem};
use matricis_core::store;
use rusqlite::Connection;
use std::collections::BTreeSet;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Instant;

// ---------------------------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------------------------

/// A temporary folder. The folder is deleted when the value is dropped.
struct TempDir(PathBuf);

impl TempDir {
    fn new(label: &str) -> TempDir {
        static COUNTER: AtomicUsize = AtomicUsize::new(0);
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let path = std::env::temp_dir().join(format!(
            "matricis-test-{label}-{}-{}-{nanos}",
            std::process::id(),
            COUNTER.fetch_add(1, Ordering::SeqCst)
        ));
        fs::create_dir_all(&path).unwrap();
        TempDir(path)
    }

    fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn git(repo: &Path, args: &[&str]) {
    let output = Command::new("git")
        .arg("-C")
        .arg(repo)
        .args([
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "-c",
            "commit.gpgsign=false",
        ])
        .args(["-c", "core.autocrlf=false"])
        .args(args)
        .output()
        .expect("git must start");
    assert!(
        output.status.success(),
        "git {args:?} failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
}

fn write(path: &Path, text: &str) {
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(path, text).unwrap();
}

/// Same files as make_repo of proto/router/tests/test_router.py.
fn make_repo(root: &Path) -> PathBuf {
    let repo = root.join("repo");
    let auth = repo.join("services").join("auth");
    write(
        &auth.join("token.py"),
        "def refresh_login_token():\n    pass\n",
    );
    write(&auth.join("store.py"), "class SessionStore:\n    pass\n");
    write(&auth.join("util.py"), "import services.auth.token\n");
    let billing = repo.join("services").join("billing");
    write(
        &billing.join("README.md"),
        "# Billing\n\nHandles chargeback disputes and refund approval for shops.\n\nMore text.\n",
    );
    for name in ["ledger", "entries", "misc"] {
        write(
            &billing.join(format!("{name}.py")),
            &format!("import services.auth.token\n\ndef {name}_helper():\n    pass\n"),
        );
    }
    let inventory = repo.join("services").join("inventory");
    write(
        &inventory.join("alloc.py"),
        "class WarehouseShelfAllocator:\n    pass\n",
    );
    write(&inventory.join("one.py"), "x = 1\n");
    write(&inventory.join("two.py"), "y = 2\n");
    write(
        &inventory.join("test_alloc.py"),
        "def test_one():\n    pass\n",
    );
    let pages = repo.join("web").join("pages");
    write(
        &pages.join("a.ts"),
        "import { x } from './b'\nexport function renderInvoice() {}\n",
    );
    write(&pages.join("b.ts"), "export const x = 1\n");
    write(&pages.join("c.ts"), "import '../lib/money'\n");
    let lib = repo.join("web").join("lib");
    write(
        &lib.join("package.json"),
        "{\"name\": \"money-lib\", \"description\": \"Currency rounding helpers\"}",
    );
    write(
        &lib.join("money.ts"),
        "export function roundInvoicePrice() {}\n",
    );
    write(&lib.join("fmt.ts"), "export const formatter = 1\n");
    let output = Command::new("git")
        .arg("init")
        .arg("-q")
        .arg(&repo)
        .output()
        .expect("git must start");
    assert!(output.status.success());
    git(&repo, &["add", "."]);
    git(&repo, &["commit", "-qm", "init"]);
    repo
}

fn head(repo: &Path) -> String {
    router::head_sha(repo).unwrap()
}

fn paths(items: &[RouteItem]) -> Vec<&str> {
    items.iter().map(|item| item.rel_path.as_str()).collect()
}

fn unit_rows(conn: &Connection) -> Vec<(String, String, String, i64)> {
    let mut stmt = conn
        .prepare("SELECT rel_path, summary, source_hash, stale FROM unit ORDER BY rel_path")
        .unwrap();
    let rows = stmt
        .query_map([], |row| {
            Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?))
        })
        .unwrap();
    rows.map(|row| row.unwrap()).collect()
}

fn count(conn: &Connection, sql: &str) -> i64 {
    conn.query_row(sql, [], |row| row.get(0)).unwrap()
}

// ---------------------------------------------------------------------------------------------
// Store
// ---------------------------------------------------------------------------------------------

#[test]
fn open_twice_is_idempotent() {
    let dir = TempDir::new("open");
    let db = dir.path().join("deep").join("folder").join("matricis.db");
    {
        let conn = store::open(&db).unwrap();
        assert_eq!(store::last_open_note(), None);
        assert_eq!(
            count(&conn, "SELECT COUNT(*) FROM schema_version"),
            store::latest_version() as i64
        );
        assert_eq!(
            count(&conn, "SELECT MAX(version) FROM schema_version"),
            store::latest_version() as i64
        );
        let mode: String = conn
            .query_row("PRAGMA journal_mode", [], |r| r.get(0))
            .unwrap();
        assert_eq!(mode, "wal");
        assert_eq!(count(&conn, "PRAGMA foreign_keys"), 1);
        assert_eq!(
            count(&conn, "PRAGMA busy_timeout"),
            store::BUSY_TIMEOUT_MS as i64
        );
        for table in [
            "repo", "unit", "unit_fts", "edge", "session", "intent", "claim", "event", "message",
        ] {
            let found = count(
                &conn,
                &format!("SELECT COUNT(*) FROM sqlite_master WHERE name = '{table}'"),
            );
            assert_eq!(found, 1, "table {table}");
        }
        conn.execute(
            "INSERT INTO repo (repo_id, root_path, created_at) VALUES ('r', 'p', 't')",
            [],
        )
        .unwrap();
    }
    let conn = store::open(&db).unwrap();
    assert_eq!(
        count(&conn, "SELECT COUNT(*) FROM schema_version"),
        store::latest_version() as i64
    );
    assert_eq!(
        count(&conn, "SELECT COUNT(*) FROM repo"),
        1,
        "data stays after the second open"
    );
    assert_eq!(store::last_open_note(), None);
    drop(conn);
    let conn = store::open(&db).unwrap();
    assert_eq!(
        count(&conn, "SELECT COUNT(*) FROM schema_version"),
        store::latest_version() as i64
    );
}

#[test]
fn secondary_and_read_only_connections_work_with_a_writer() {
    let dir = TempDir::new("second");
    let db = dir.path().join("matricis.db");
    let main = store::open(&db).unwrap();
    let reader = store::open_read_only(&db).unwrap();
    let second = store::open_secondary(&db).unwrap();
    assert_eq!(count(&second, "PRAGMA foreign_keys"), 1);
    // A write on the second connection is visible to the reader after the commit.
    second
        .execute(
            "INSERT INTO repo (repo_id, root_path, created_at) VALUES ('r', 'p', 't')",
            [],
        )
        .unwrap();
    assert_eq!(count(&reader, "SELECT COUNT(*) FROM repo"), 1);
    // The reader cannot write.
    assert!(reader.execute("DELETE FROM repo", []).is_err());
    // A reader does not wait for a write lock that another connection holds.
    main.execute_batch("BEGIN IMMEDIATE").unwrap();
    let started = Instant::now();
    assert_eq!(count(&reader, "SELECT COUNT(*) FROM repo"), 1);
    assert!(started.elapsed().as_millis() < 500);
    main.execute_batch("ROLLBACK").unwrap();
}

#[test]
fn open_in_memory_has_the_schema() {
    let conn = store::open_in_memory().unwrap();
    assert_eq!(
        count(&conn, "SELECT COUNT(*) FROM schema_version"),
        store::latest_version() as i64
    );
    assert_eq!(count(&conn, "PRAGMA foreign_keys"), 1);
}

#[test]
fn newer_database_is_refused() {
    let dir = TempDir::new("newer");
    let db = dir.path().join("matricis.db");
    drop(store::open(&db).unwrap());
    let raw = Connection::open(&db).unwrap();
    raw.execute(
        "INSERT INTO schema_version (version, applied_at) VALUES (999, 't')",
        [],
    )
    .unwrap();
    drop(raw);
    assert!(store::open(&db).is_err());
}

#[test]
fn garbage_file_is_moved_and_replaced() {
    let dir = TempDir::new("corrupt");
    let db = dir.path().join("matricis.db");
    fs::write(&db, "this is not a sqlite file. ".repeat(400)).unwrap();
    let (conn, note) = store::open_with_note(&db).unwrap();
    let note = note.expect("a note must tell about the replaced file");
    assert!(note.contains("corrupt-"), "note: {note}");
    assert_eq!(
        count(&conn, "SELECT COUNT(*) FROM schema_version"),
        store::latest_version() as i64
    );
    drop(conn);
    let moved: Vec<String> = fs::read_dir(dir.path())
        .unwrap()
        .map(|e| e.unwrap().file_name().into_string().unwrap())
        .filter(|name| name.starts_with("matricis.db.corrupt-"))
        .collect();
    assert_eq!(moved.len(), 1, "files: {moved:?}");
    assert!(fs::read(dir.path().join(&moved[0]))
        .unwrap()
        .starts_with(b"this is not"));
    // The new file works and does not give a note.
    let (_conn, note) = store::open_with_note(&db).unwrap();
    assert_eq!(note, None);
}

#[test]
fn migration_v1_keeps_units_and_claims() {
    let dir = TempDir::new("migration");
    let db = dir.path().join("matricis.db");
    let raw = Connection::open(&db).unwrap();
    raw.execute_batch(matricis_core::MIGRATION_0001).unwrap();
    raw.execute("INSERT INTO schema_version VALUES (1, 't')", [])
        .unwrap();
    raw.execute(
        "INSERT INTO repo (repo_id, root_path, created_at) VALUES ('r', 'p', 't')",
        [],
    )
    .unwrap();
    raw.execute("INSERT INTO unit (unit_id, repo_id, rel_path, summary, source_hash, commit_sha, updated_at) VALUES ('r:u', 'r', 'u', 's', 'h', 'c', 't')", []).unwrap();
    raw.execute("INSERT INTO session (session_id, tool, repo_id, worktree, state, started_at, last_seen_at) VALUES ('s', 'codex', 'r', 'p', 'ACTIVE', 't', 't')", []).unwrap();
    raw.execute("INSERT INTO claim (claim_id, session_id, repo_id, rel_path, source, expires_at) VALUES ('c', 's', 'r', 'u', 'DECLARED', 't')", []).unwrap();
    drop(raw);
    let conn = store::open(&db).unwrap();
    assert_eq!(count(&conn, "SELECT COUNT(*) FROM unit"), 1);
    assert_eq!(count(&conn, "SELECT COUNT(*) FROM claim"), 1);
    assert_eq!(count(&conn, "SELECT COUNT(*) FROM unit_behaviour"), 0);
}

#[test]
fn damaged_database_is_moved_and_replaced() {
    let dir = TempDir::new("damaged");
    let db = dir.path().join("matricis.db");
    {
        let conn = store::open(&db).unwrap();
        for index in 0..200 {
            conn.execute(
                "INSERT INTO event (at, kind, detail) VALUES (?1, 'TEST', ?2)",
                rusqlite::params![format!("t{index}"), "x".repeat(200)],
            )
            .unwrap();
        }
        conn.pragma_update(None, "wal_checkpoint", "TRUNCATE").ok();
    }
    // Overwrite the schema page, after the 100 byte file header.
    let mut bytes = fs::read(&db).unwrap();
    for byte in bytes.iter_mut().skip(100).take(3000) {
        *byte = 0xFF;
    }
    fs::write(&db, &bytes).unwrap();
    let _ = fs::remove_file(dir.path().join("matricis.db-wal"));
    let _ = fs::remove_file(dir.path().join("matricis.db-shm"));
    let (conn, note) = store::open_with_note(&db).unwrap();
    assert!(note.is_some(), "a damaged file must give a note");
    assert_eq!(count(&conn, "SELECT COUNT(*) FROM event"), 0);
}

#[test]
fn backup_keeps_newest_files() {
    let dir = TempDir::new("backup");
    let conn = store::open(&dir.path().join("matricis.db")).unwrap();
    let backups = dir.path().join("backups");
    let mut made = Vec::new();
    for index in 0..5 {
        conn.execute(
            "INSERT INTO repo (repo_id, root_path, created_at) VALUES (?1, ?2, 't')",
            rusqlite::params![format!("r{index}"), format!("p{index}")],
        )
        .unwrap();
        made.push(store::backup(&conn, &backups, 3).unwrap());
    }
    let kept = store::list_backups(&backups);
    assert_eq!(kept.len(), 3);
    assert_eq!(
        kept,
        vec![made[4].clone(), made[3].clone(), made[2].clone()]
    );
    assert!(!made[0].exists() && !made[1].exists());
    let leftovers = fs::read_dir(&backups).unwrap().count();
    assert_eq!(leftovers, 3, "no temporary file stays");
    // The newest backup is a full database.
    let copy = Connection::open(&made[4]).unwrap();
    assert_eq!(count(&copy, "SELECT COUNT(*) FROM repo"), 5);
    let check: String = copy
        .query_row("PRAGMA integrity_check", [], |r| r.get(0))
        .unwrap();
    assert_eq!(check, "ok");
}

// ---------------------------------------------------------------------------------------------
// Router
// ---------------------------------------------------------------------------------------------

struct Fixture {
    _dir: TempDir,
    repo: PathBuf,
    conn: Connection,
    repo_id: String,
}

fn fixture() -> Fixture {
    let dir = TempDir::new("router");
    let repo = make_repo(dir.path());
    let conn = store::open_in_memory().unwrap();
    let repo_id = router::index_repo(&conn, &repo).unwrap();
    Fixture {
        _dir: dir,
        repo,
        conn,
        repo_id,
    }
}

#[test]
fn tokens_and_match_expression() {
    assert_eq!(
        router::tokens("refreshLoginToken v2_X"),
        vec!["refresh", "login", "token", "v2"]
    );
    assert_eq!(
        router::match_expression("Where is the refreshLoginToken?"),
        "\"refresh\"* OR \"login\"* OR \"token\"*"
    );
    assert_eq!(router::match_expression("the of a"), "");
    assert_eq!(
        router::match_expression("fix NEAR(\"x\" AND y) * ^"),
        "\"fix\" OR \"near\"*"
    );
}

#[test]
fn repo_id_is_16_hex_of_the_normal_path() {
    let id = router::repo_id_for(Path::new("C:\\Work\\Repo\\"));
    assert_eq!(id.len(), 16);
    assert!(id.chars().all(|c| c.is_ascii_hexdigit()));
    if cfg!(windows) {
        assert_eq!(id, router::repo_id_for(Path::new("c:/Work/Repo")));
        assert_eq!(
            router::normalize_root(Path::new("C:\\Work\\Repo\\")),
            "c:/Work/Repo"
        );
    }
}

#[test]
fn units_are_found() {
    let f = fixture();
    let found: BTreeSet<String> = unit_rows(&f.conn).into_iter().map(|row| row.0).collect();
    for expected in [
        "services/auth",
        "services/billing",
        "services/inventory",
        "web/pages",
        "web/lib",
    ] {
        assert!(
            found.contains(expected),
            "missing unit {expected} in {found:?}"
        );
    }
    let files = router::tracked_files(&f.repo).unwrap();
    assert!(files.contains(&"services/auth/token.py".to_string()));
    assert_eq!(router::find_units(&files).len(), found.len());
    let unit_set = found.iter().cloned().collect();
    assert_eq!(
        router::unit_for_file("services/auth/token.py", &unit_set),
        "services/auth"
    );
    assert_eq!(
        router::unit_for_file("services/zzz.txt", &unit_set),
        "services"
    );
    assert_eq!(router::unit_for_file("README.md", &unit_set), ".");
    assert_eq!(
        count(&f.conn, "SELECT COUNT(*) FROM unit"),
        found.len() as i64
    );
    assert_eq!(
        count(&f.conn, "SELECT COUNT(*) FROM unit_fts"),
        found.len() as i64
    );
}

#[test]
fn edges_are_found() {
    let f = fixture();
    let mut stmt = f
        .conn
        .prepare("SELECT src_unit, dst_unit, kind FROM edge ORDER BY 1, 2")
        .unwrap();
    let edges: Vec<(String, String, String)> = stmt
        .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))
        .unwrap()
        .map(|row| row.unwrap())
        .collect();
    let id = &f.repo_id;
    assert_eq!(
        edges,
        vec![
            (
                format!("{id}:services/billing"),
                format!("{id}:services/auth"),
                "IMPORTS".to_string()
            ),
            (
                format!("{id}:web/pages"),
                format!("{id}:web/lib"),
                "IMPORTS".to_string()
            ),
        ]
    );
}

#[test]
fn summary_is_deterministic_and_has_the_sections() {
    let f = fixture();
    let first = router::summarize_repo(&f.repo).unwrap();
    let second = router::summarize_repo(&f.repo).unwrap();
    assert_eq!(first, second);
    assert_eq!(first.commit_sha, head(&f.repo));
    // A second database gets the same rows.
    let other = store::open_in_memory().unwrap();
    router::index_repo(&other, &f.repo).unwrap();
    assert_eq!(unit_rows(&f.conn), unit_rows(&other));
    let summaries: std::collections::HashMap<&str, &str> = first
        .units
        .iter()
        .map(|u| (u.rel_path.as_str(), u.summary.as_str()))
        .collect();
    assert!(
        summaries["services/auth"].contains("refresh login token"),
        "{}",
        summaries["services/auth"]
    );
    assert!(summaries["services/auth"].contains("imported by services/billing"));
    assert!(summaries["services/billing"].contains("chargeback disputes"));
    assert!(summaries["services/billing"].contains("imports services/auth"));
    assert!(summaries["web/lib"].contains("money-lib"));
    assert!(summaries["web/lib"]
        .to_lowercase()
        .contains("currency rounding helpers"));
    assert!(summaries["web/pages"].contains("render invoice"));
    let tests_part = summaries["services/inventory"]
        .rsplit("tests")
        .next()
        .unwrap();
    assert!(
        tests_part.contains("alloc"),
        "{}",
        summaries["services/inventory"]
    );
    for unit in &first.units {
        assert!(unit.summary.chars().count() <= router::MAX_SUMMARY_CHARS);
        assert_eq!(unit.source_hash.len(), 64);
    }
    let items = router::route(&f.conn, "session store", 5, None).unwrap();
    assert_eq!(items[0].commit_sha, head(&f.repo));
    assert!(items[0].score > 0.0);
    assert!(!items[0].stale);
}

#[test]
fn reindex_after_change_updates_hash_and_clears_stale() {
    let f = fixture();
    let before: Vec<_> = unit_rows(&f.conn);
    let hash_of = |rows: &[(String, String, String, i64)], unit: &str| {
        rows.iter()
            .find(|r| r.0 == unit)
            .map(|r| r.2.clone())
            .unwrap()
    };
    let old_sha = head(&f.repo);
    assert_eq!(router::mark_stale(&f.conn, &f.repo).unwrap().stale, 0);

    write(
        &f.repo.join("services/auth/store.py"),
        "class SessionStore:\n    x = 1\n",
    );
    git(&f.repo, &["add", "."]);
    git(&f.repo, &["commit", "-qm", "change"]);
    let new_sha = head(&f.repo);
    assert_ne!(old_sha, new_sha);

    // mark_stale finds the changed unit and nothing else.
    let counts = router::mark_stale(&f.conn, &f.repo).unwrap();
    assert_eq!(counts.stale, 1);
    let items = router::route(&f.conn, "session store", 5, None).unwrap();
    let auth = items
        .iter()
        .find(|i| i.rel_path == "services/auth")
        .unwrap();
    assert!(auth.stale);
    assert_eq!(auth.commit_sha, old_sha);

    // A new index run clears the flag, stores the new hash and the new commit.
    let again = router::index_repo(&f.conn, &f.repo).unwrap();
    assert_eq!(again, f.repo_id);
    let after = unit_rows(&f.conn);
    assert_ne!(
        hash_of(&before, "services/auth"),
        hash_of(&after, "services/auth")
    );
    assert_eq!(
        hash_of(&before, "services/billing"),
        hash_of(&after, "services/billing")
    );
    assert!(after.iter().all(|row| row.3 == 0));
    let items = router::route(&f.conn, "session store", 5, None).unwrap();
    let auth = items
        .iter()
        .find(|i| i.rel_path == "services/auth")
        .unwrap();
    assert!(!auth.stale);
    assert_eq!(auth.commit_sha, new_sha);
    assert_eq!(count(&f.conn, "SELECT COUNT(*) FROM repo"), 1);
    assert_eq!(
        count(&f.conn, "SELECT COUNT(*) FROM unit"),
        before.len() as i64
    );
    assert_eq!(
        count(&f.conn, "SELECT COUNT(*) FROM unit_fts"),
        before.len() as i64
    );
}

#[test]
fn reindex_deletes_units_that_are_gone() {
    let f = fixture();
    let before = count(&f.conn, "SELECT COUNT(*) FROM unit");
    git(&f.repo, &["rm", "-rq", "services/inventory", "web/pages"]);
    git(&f.repo, &["commit", "-qm", "remove"]);
    router::index_repo(&f.conn, &f.repo).unwrap();
    let found: BTreeSet<String> = unit_rows(&f.conn).into_iter().map(|row| row.0).collect();
    // The folder "web" also goes: only 2 source files stay in it.
    for gone in ["services/inventory", "web/pages", "web"] {
        assert!(!found.contains(gone), "unit {gone} must be gone");
    }
    assert!(found.contains("services/auth") && found.contains("web/lib"));
    assert_eq!(count(&f.conn, "SELECT COUNT(*) FROM unit"), before - 3);
    assert_eq!(count(&f.conn, "SELECT COUNT(*) FROM unit_fts"), before - 3);
    // The edge from web/pages is gone. The edge from billing to auth stays.
    assert_eq!(count(&f.conn, "SELECT COUNT(*) FROM edge"), 1);
    assert!(router::route(&f.conn, "shelf allocator", 5, None)
        .unwrap()
        .iter()
        .all(|i| i.rel_path != "services/inventory"));
}

#[test]
fn route_finds_indirect_questions() {
    let f = fixture();
    // The words are in the README only. They are in no path.
    let items = router::route(
        &f.conn,
        "who approves a refund after a chargeback dispute",
        5,
        None,
    )
    .unwrap();
    assert_eq!(items[0].rel_path, "services/billing", "{:?}", paths(&items));
    // The words are in a class name only.
    let items = router::route(&f.conn, "how does shelf allocator pick a slot", 5, None).unwrap();
    assert_eq!(
        items[0].rel_path,
        "services/inventory",
        "{:?}",
        paths(&items)
    );
    // The words are in the manifest description only.
    let items = router::route(&f.conn, "currency rounding", 5, None).unwrap();
    assert_eq!(items[0].rel_path, "web/lib", "{:?}", paths(&items));
    // A query of stop words only gives no result.
    assert!(router::route(&f.conn, "the of a", 5, None)
        .unwrap()
        .is_empty());
    // Special FTS5 characters do not break the query.
    assert!(router::route(&f.conn, "\"(*) AND NEAR ^ - : refresh", 5, None).is_ok());
}

#[test]
fn route_filters_by_repo_and_clamps_k() {
    let f = fixture();
    let second_dir = TempDir::new("second");
    let other = make_repo(second_dir.path());
    let other_id = router::index_repo(&f.conn, &other).unwrap();
    assert_ne!(other_id, f.repo_id);

    let both = router::route(&f.conn, "session store", 10, None).unwrap();
    assert!(both.iter().any(|i| i.unit_id.starts_with(&f.repo_id)));
    assert!(both.iter().any(|i| i.unit_id.starts_with(&other_id)));

    let only = router::route(&f.conn, "session store", 10, Some(&other_id)).unwrap();
    assert!(!only.is_empty());
    assert!(only
        .iter()
        .all(|i| i.unit_id.starts_with(&format!("{other_id}:"))));
    assert!(
        router::route(&f.conn, "session store", 10, Some("0000000000000000"))
            .unwrap()
            .is_empty()
    );

    // k is clamped to 1..=10.
    assert_eq!(
        router::route(&f.conn, "session store", 0, None)
            .unwrap()
            .len(),
        1
    );
    assert_eq!(
        router::route(&f.conn, "session store", 1, None)
            .unwrap()
            .len(),
        1
    );
    assert_eq!(
        router::route(&f.conn, "services web billing auth", 3, None)
            .unwrap()
            .len(),
        3
    );
    let wide = router::route(
        &f.conn,
        "services web billing auth inventory pages lib token",
        1000,
        None,
    )
    .unwrap();
    assert_eq!(wide.len(), 10);
    // Scores fall from the best to the worst result.
    assert!(wide.windows(2).all(|pair| pair[0].score >= pair[1].score));
}

#[test]
fn behaviour_is_indexed_only_for_a_matching_hash() {
    let dir = TempDir::new("behaviour");
    let repo = make_repo(dir.path());
    let conn = store::open_in_memory().unwrap();
    router::index_repo(&conn, &repo).unwrap();
    let hash: String = conn
        .query_row(
            "SELECT source_hash FROM unit WHERE rel_path = 'services/auth'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    let repo_id = router::repo_id_for(&repo);
    router::store_behaviour(
        &conn,
        &repo_id,
        "services/auth",
        &hash,
        1,
        "test",
        "quantum login behaviour",
    )
    .unwrap();
    router::index_repo(&conn, &repo).unwrap();
    let result = router::route(&conn, "quantum", 5, Some(&repo_id)).unwrap();
    assert_eq!(result[0].rel_path, "services/auth");
    assert_eq!(
        result[0].behaviour.as_deref(),
        Some("quantum login behaviour")
    );
    router::store_behaviour(
        &conn,
        &repo_id,
        "services/auth",
        "stale",
        1,
        "test",
        "stale quantum",
    )
    .unwrap();
    router::index_repo(&conn, &repo).unwrap();
    assert!(router::route(&conn, "stale", 5, Some(&repo_id))
        .unwrap()
        .is_empty());
}

#[test]
fn behaviour_input_has_the_prototype_cap() {
    let dir = TempDir::new("input");
    let repo = make_repo(dir.path());
    let conn = store::open_in_memory().unwrap();
    router::index_repo(&conn, &repo).unwrap();
    for (_, _, input) in router::units_needing_behaviour(&conn, &repo) {
        assert!(input.chars().count() <= router::MAX_BEHAVIOUR_INPUT_CHARS);
    }
}

#[test]
fn route_p95_latency_is_below_200_ms() {
    let f = fixture();
    let queries = [
        "refresh login token",
        "refund chargeback dispute",
        "currency rounding",
        "session store",
        "shelf allocator slot",
        "render invoice page",
        "who approves a refund",
        "where is the formatter",
        "which parts are affected if I change services/auth",
        "warehouse",
    ];
    let mut times: Vec<f64> = (0..50)
        .map(|index| {
            let started = Instant::now();
            router::route(&f.conn, queries[index % queries.len()], 5, None).unwrap();
            started.elapsed().as_secs_f64() * 1000.0
        })
        .collect();
    times.sort_by(|a, b| a.total_cmp(b));
    let p95 = times[(times.len() * 95).div_ceil(100) - 1];
    println!(
        "route latency: p95 {p95:.3} ms, max {:.3} ms",
        times[times.len() - 1]
    );
    assert!(p95 < 200.0, "p95 was {p95} ms");
}

/// Run with: cargo test -p matricis-core --test store_router -- --ignored --nocapture
#[test]
#[ignore]
fn index_time_of_this_repo() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("..").join("..");
    let conn = store::open_in_memory().unwrap();
    let started = Instant::now();
    let stats = router::index_repo_stats(&conn, &root).unwrap();
    println!(
        "indexed {} units in {:.1} ms",
        stats.units,
        started.elapsed().as_secs_f64() * 1000.0
    );
    let again = Instant::now();
    router::index_repo_stats(&conn, &root).unwrap();
    println!(
        "second run: {:.1} ms",
        again.elapsed().as_secs_f64() * 1000.0
    );
}

#[test]
fn untracked_markdown_is_routable_and_ignored_markdown_is_not() {
    let dir = TempDir::new("markdown");
    let repo = dir.path().join("repo");
    fs::create_dir_all(&repo).unwrap();
    write(&repo.join(".gitignore"), "ignored.md\n");
    let output = Command::new("git")
        .arg("init")
        .arg("-q")
        .arg(&repo)
        .output()
        .unwrap();
    assert!(output.status.success());
    git(&repo, &["add", ".gitignore"]);
    git(&repo, &["commit", "-qm", "init"]);
    write(
        &repo.join("notes").join("knowledge.md"),
        "---\ntitle: Quantum Title\n---\n# Astronomy Heading\nSee [[Nebula Target]].\nUse #stellar-tag.\n",
    );
    write(&repo.join("ignored.md"), "# SecretIgnoredUnique\n");
    let conn = store::open_in_memory().unwrap();
    router::index_repo(&conn, &repo).unwrap();
    for query in [
        "astronomy heading",
        "nebula target",
        "stellar-tag",
        "quantum title",
    ] {
        let results = router::route(&conn, query, 5, None).unwrap();
        assert!(
            results.iter().any(|item| item.rel_path == "notes"),
            "query {query:?}: {results:?}"
        );
    }
    assert!(router::route(&conn, "secretignoredunique", 5, None)
        .unwrap()
        .is_empty());
}

#[test]
fn nested_untracked_repository_does_not_break_indexing() {
    let dir = TempDir::new("nested-repo");
    let repo = make_repo(dir.path());
    let nested = repo.join("nested");
    fs::create_dir_all(&nested).unwrap();
    let output = Command::new("git")
        .arg("init")
        .arg("-q")
        .arg(&nested)
        .output()
        .unwrap();
    assert!(output.status.success());
    write(&nested.join("private.md"), "# Nested repository\n");
    let files = router::all_files(&repo).unwrap();
    assert!(!files.iter().any(|file| file == "nested/"));
    assert!(!files.iter().any(|file| file.starts_with("nested/")));
    let conn = store::open_in_memory().unwrap();
    assert!(router::index_repo(&conn, &repo).is_ok());
}
