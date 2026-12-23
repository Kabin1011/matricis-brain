//! matricis: command line interface for the Matricis daemon and hooks.
//!
//! Modules:
//! - `args`: command line parser.
//! - `http`: small HTTP client.
//! - `daemon`: connection to the daemon, start, stop and status.
//! - `settings`: merge of hooks into the JSON files of Claude Code and Codex.
//! - `install`: install and uninstall.
//! - `app_files`: the bot, the Start Menu entry and the data folder of the installed app.

pub mod app_files;
pub mod args;
pub mod daemon;
pub mod http;
pub mod install;
pub mod mcp;
pub mod settings;

use args::Command;
use daemon::Target;
use serde_json::{json, Value};
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command as ProcessCommand, Stdio};
use std::sync::{mpsc, Arc, Mutex};
use std::time::{Duration, Instant};

/// Run the command line. Return the exit code.
pub fn run(raw_args: &[String]) -> i32 {
    let command = match args::parse(raw_args) {
        Ok(command) => command,
        Err(message) => {
            eprintln!("matricis: {message}");
            eprintln!("Run: matricis --help");
            return 2;
        }
    };
    match command {
        Command::Help => {
            print!("{}", args::USAGE);
            0
        }
        Command::Version => {
            println!("matricis {}", env!("CARGO_PKG_VERSION"));
            0
        }
        Command::Install { dry_run } => report(run_install(dry_run)),
        Command::Uninstall { dry_run } => report(run_uninstall(dry_run)),
        Command::Summarize {
            repos,
            dry_run,
            jobs,
        } => report(run_summarize(&repos, dry_run, jobs)),
        Command::ImportBehaviour { path } => report(run_import_behaviour(&path)),
        Command::Ui { print_url } => run_ui(print_url),
        Command::Mcp => run_mcp(),
        other => {
            let target = match Target::from_env() {
                Ok(target) => target,
                Err(message) => {
                    eprintln!("matricis: {message}");
                    return 1;
                }
            };
            run_daemon_command(other, &target)
        }
    }
}

fn report(result: Result<(), String>) -> i32 {
    match result {
        Ok(()) => 0,
        Err(message) => {
            eprintln!("matricis: {message}");
            1
        }
    }
}

fn own_dir() -> Option<PathBuf> {
    std::env::current_exe()
        .ok()
        .and_then(|exe| exe.parent().map(Path::to_path_buf))
}

fn run_install(dry_run: bool) -> Result<(), String> {
    let paths = install::Paths::from_env()?;
    let source = own_dir().ok_or("Cannot find the folder of this program.")?;
    if dry_run {
        return install::install(&paths, &source, true);
    }
    let folders = app_files::data_folders(&|name| std::env::var(name).ok());
    let appdata = folders.as_ref().and_then(|(old, _)| old.parent());
    if appdata.map_or(Ok(false), app_files::has_private_appdata)? {
        return Err("This terminal belongs to a Store app, and Windows hides its changes from the other programs. Start the install from Explorer.".into());
    }
    // A running daemon or tray locks its program file. Stop them before the copy.
    // Stop the tray first: its watchdog starts the daemon again when the daemon is off.
    let tray_was_running = install::stop_tray(&paths);
    // Only stop the daemon that runs from the installed path, not a daemon of another folder.
    // A daemon can stop to answer but not exit (for example with a blocked thread). Thus
    // the check uses the process list, not the health call, and a process that does not
    // exit after the graceful stop is stopped by its id.
    let daemon_target = Target::from_env()
        .ok()
        .filter(|_| !install::processes_at(&paths.installed_daemon()).is_empty());
    let mut daemon_stopped = true;
    if let Some(target) = &daemon_target {
        println!("stop the running daemon before the copy");
        // The running daemon can be an old version. Its token and port are then in the old folder.
        let dir = match &folders {
            Some((old, new)) if app_files::must_move(old, new) => old.clone(),
            _ => target.dir.clone(),
        };
        let port = matricisd::config::read_port(&dir);
        let running = Target { dir, port };
        if running.healthy() {
            daemon::stop(&running);
        }
        daemon_stopped =
            install::stop_processes_at(&paths.installed_daemon(), Duration::from_secs(5));
    }
    let result = if daemon_stopped {
        install_with_data(&paths, &source, folders)
    } else {
        Err("Cannot stop the running daemon. Run \"matricis daemon stop\" and try again.".into())
    };
    if let Some(target) = &daemon_target {
        println!("start the daemon again");
        // The install can move config.toml, so read the port again.
        let target = Target::from_env().unwrap_or_else(|_| target.clone());
        daemon::start(&target, Some(paths.installed_daemon()));
    }
    // A test sets this variable. It must not open a window.
    let first_start = result.is_ok() && std::env::var_os("MATRICIS_SKIP_PATH").is_none();
    if tray_was_running || first_start {
        println!("open Matricis");
        if let Err(error) = ProcessCommand::new(paths.installed_tray()).spawn() {
            eprintln!("Cannot open Matricis: {error}");
        }
    }
    result
}

/// Move the data, then install. If the install fails, the old programs stay, so move the data back.
fn install_with_data(
    paths: &install::Paths,
    source: &Path,
    folders: Option<(PathBuf, PathBuf)>,
) -> Result<(), String> {
    let mut moved = None;
    if let Some((old, new)) = folders {
        if app_files::move_data(&old, &new)? {
            println!("move the data {} -> {}", old.display(), new.display());
            moved = Some((old, new));
        }
    }
    let result = install::install(paths, source, false);
    if let (Err(_), Some((old, new))) = (&result, moved) {
        println!("move the data back to {}", old.display());
        if let Err(error) = fs::rename(&new, &old) {
            eprintln!(
                "Cannot move the data back: {error}. It is in {}.",
                new.display()
            );
        }
    }
    result
}

fn run_uninstall(dry_run: bool) -> Result<(), String> {
    let paths = install::Paths::from_env()?;
    install::uninstall(&paths, dry_run)
}

fn run_daemon_command(command: Command, target: &Target) -> i32 {
    match command {
        Command::DaemonStart => {
            let bin_dir = install::Paths::from_env().ok().map(|p| p.bin_dir);
            let exe = daemon::find_daemon_exe(own_dir().as_deref(), bin_dir.as_deref());
            daemon::start(target, exe)
        }
        Command::DaemonStop => daemon::stop(target),
        Command::DaemonStatus => daemon::status(target),
        Command::Status => report(show_status(target)),
        Command::Route { query, repo, k } => report(show_route(target, &query, repo, k)),
        Command::Index { repos } => run_index(target, &repos),
        Command::Summarize { .. } | Command::ImportBehaviour { .. } => 0,
        Command::Ui { .. } => 0,
        // The caller handles the other commands.
        Command::Help
        | Command::Version
        | Command::Install { .. }
        | Command::Uninstall { .. }
        | Command::Mcp => 0,
    }
}

/// Open the local dashboard. Start the daemon when it is off.
pub fn open_dashboard(
    target: &Target,
    print_url: bool,
    daemon_exe: Option<&Path>,
) -> Result<(), String> {
    if !target.healthy() && daemon::start(target, daemon_exe.map(Path::to_path_buf)) != 0 {
        return Err("Cannot start the daemon.".into());
    }
    let token = target.token()?;
    let url = dashboard_url(target.port, &token);
    if print_url {
        println!("{url}");
        return Ok(());
    }
    #[cfg(windows)]
    let mut command = ProcessCommand::new("cmd");
    #[cfg(windows)]
    command.args(["/C", "start", "", &url]);
    #[cfg(not(windows))]
    let mut command = ProcessCommand::new("xdg-open");
    #[cfg(not(windows))]
    command.arg(&url);
    command
        .spawn()
        .map_err(|e| format!("Cannot open the browser: {e}"))?;
    Ok(())
}

/// Build the local dashboard URL.
pub fn dashboard_url(port: u16, token: &str) -> String {
    format!("http://127.0.0.1:{port}/ui#token={token}")
}

fn run_ui(print_url: bool) -> i32 {
    let target = match Target::from_env() {
        Ok(target) => target,
        Err(message) => {
            eprintln!("matricis: {message}");
            return 1;
        }
    };
    let bin_dir = install::Paths::from_env().ok().map(|paths| paths.bin_dir);
    let daemon_exe = daemon::find_daemon_exe(own_dir().as_deref(), bin_dir.as_deref());
    report(open_dashboard(&target, print_url, daemon_exe.as_deref()))
}

const BEHAVIOUR_MODEL: &str = "claude-haiku-5-5";
const BEHAVIOUR_PROMPT_VERSION: i64 = 1;
const BEHAVIOUR_TIMEOUT: Duration = Duration::from_secs(180);

struct BehaviourJob {
    repo_id: String,
    unit: String,
    source_hash: String,
    input: String,
}

struct BehaviourResult {
    job: BehaviourJob,
    text: Option<String>,
    calls: usize,
}

fn run_summarize(repos: &[String], dry_run: bool, jobs: usize) -> Result<(), String> {
    let target = Target::from_env()?;
    fs::create_dir_all(&target.dir)
        .map_err(|e| format!("Cannot create {}: {e}", target.dir.display()))?;
    let db_path = target.dir.join("matricis.db");
    let conn = if db_path.exists() {
        matricis_core::store::open_secondary(&db_path)
    } else {
        matricis_core::store::open(&db_path)
    }
    .map_err(|e| format!("Cannot open the database: {e}"))?;
    let mut pending = Vec::new();
    let mut roots = Vec::new();
    for repo in repos {
        let full = absolute(repo)?;
        let Some(found) = matricisd::paths::find_roots(&full) else {
            return Err(format!("No git repo found at {full}."));
        };
        let root = PathBuf::from(found.main);
        matricis_core::router::index_repo_stats(&conn, &root)
            .map_err(|e| format!("Cannot index {}: {e}", root.display()))?;
        let repo_id = matricis_core::router::repo_id_for(&root);
        for (unit, source_hash, input) in
            matricis_core::router::units_needing_behaviour(&conn, &root)
        {
            pending.push(BehaviourJob {
                repo_id: repo_id.clone(),
                unit,
                source_hash,
                input,
            });
        }
        roots.push(root);
    }
    if dry_run {
        for job in &pending {
            println!(
                "{} {} input_chars={}",
                job.repo_id,
                job.unit,
                job.input.chars().count()
            );
        }
        println!(
            "calls=0 input_chars=0 units_needing_behaviour={}",
            pending.len()
        );
        return Ok(());
    }
    let count = pending.len();
    let queue = Arc::new(Mutex::new(pending.into_iter().rev().collect::<Vec<_>>()));
    let (sender, receiver) = mpsc::channel();
    let worker_count = jobs.max(1).min(count.max(1));
    let mut handles = Vec::new();
    for _ in 0..worker_count {
        let queue = Arc::clone(&queue);
        let sender = sender.clone();
        handles.push(std::thread::spawn(move || loop {
            let job = queue.lock().ok().and_then(|mut list| list.pop());
            let Some(job) = job else { break };
            let mut calls = 0;
            let mut text = None;
            for attempt in 0..3 {
                calls += 1;
                match run_llm(
                    &(matricis_core::router::BEHAVIOUR_PROMPT_PREFIX.to_owned() + &job.input),
                ) {
                    Ok(value) if !value.trim().is_empty() => {
                        text = Some(clean_behaviour(&value));
                        break;
                    }
                    Ok(_) => {}
                    Err(_) => {}
                }
                if attempt < 2 {
                    std::thread::sleep(Duration::from_secs((attempt + 1) as u64));
                }
            }
            let _ = sender.send(BehaviourResult { job, text, calls });
        }));
    }
    drop(sender);
    let mut calls = 0;
    let mut input_chars = 0;
    let mut generated = 0;
    for result in receiver {
        calls += result.calls;
        input_chars += result.job.input.chars().count() * result.calls;
        if let Some(text) = result.text {
            matricis_core::router::store_behaviour(
                &conn,
                &result.job.repo_id,
                &result.job.unit,
                &result.job.source_hash,
                BEHAVIOUR_PROMPT_VERSION,
                BEHAVIOUR_MODEL,
                &text,
            )
            .map_err(|e| format!("Cannot store behaviour: {e}"))?;
            generated += 1;
        }
    }
    for handle in handles {
        let _ = handle.join();
    }
    for root in &roots {
        matricis_core::router::index_repo_stats(&conn, root)
            .map_err(|e| format!("Cannot update the index for {}: {e}", root.display()))?;
    }
    if target.healthy() {
        for root in roots {
            let body = json!({"repo_root": absolute(&root.to_string_lossy())?}).to_string();
            target.call("POST", "/v0/index", Some(&body), daemon::INDEX_TIMEOUT)?;
        }
    }
    println!("calls={calls} input_chars={input_chars} generated={generated} units={count}");
    Ok(())
}

/// Run the MCP server. Each tool call reads the daemon target again, so a daemon that starts later
/// is found. A failure gives a tool error, not an exit.
fn run_mcp() -> i32 {
    let mut route = |body: &Value| -> Result<Value, String> {
        let target = Target::from_env()?;
        target.call(
            "POST",
            "/v0/route",
            Some(&body.to_string()),
            Duration::from_secs(2),
        )
    };
    mcp::serve(&mut route)
}

/// The LLM command for behaviour text. On Windows, npm installs `claude` as `claude.cmd`, and a
/// process start does not find a `.cmd` file from a name without extension. So look in PATH.
fn default_llm_command() -> String {
    if cfg!(windows) {
        if let Some(path) = std::env::var_os("PATH") {
            for dir in std::env::split_paths(&path) {
                for name in ["claude.exe", "claude.cmd"] {
                    let candidate = dir.join(name);
                    if candidate.is_file() {
                        return candidate.to_string_lossy().into_owned();
                    }
                }
            }
        }
    }
    "claude".into()
}

fn clean_behaviour(text: &str) -> String {
    let compact = text.replace(['`', '*', '#', '>'], "");
    let compact = compact.split_whitespace().collect::<Vec<_>>().join(" ");
    compact.chars().take(700).collect()
}

fn run_llm(prompt: &str) -> Result<String, String> {
    let executable = std::env::var("MATRICIS_LLM_CMD").unwrap_or_else(|_| default_llm_command());
    let stamp = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|value| value.as_nanos())
        .unwrap_or(0);
    let cwd = std::env::temp_dir().join(format!("matricis-llm-{}-{stamp}", std::process::id()));
    fs::create_dir_all(&cwd).map_err(|e| format!("cannot create LLM folder: {e}"))?;
    let mut command = ProcessCommand::new(executable);
    command
        .args([
            "-p",
            "--model",
            BEHAVIOUR_MODEL,
            "--no-session-persistence",
            "--disable-slash-commands",
            "--tools",
            "",
            "--",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .current_dir(&cwd);
    let result = (|| {
        let mut child = command
            .spawn()
            .map_err(|e| format!("cannot start LLM: {e}"))?;
        child
            .stdin
            .take()
            .ok_or("LLM stdin is unavailable")?
            .write_all(prompt.as_bytes())
            .map_err(|e| e.to_string())?;
        let deadline = Instant::now() + BEHAVIOUR_TIMEOUT;
        loop {
            if child.try_wait().map_err(|e| e.to_string())?.is_some() {
                break;
            }
            if Instant::now() >= deadline {
                let _ = child.kill();
                return Err("LLM timeout".into());
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        let output = child.wait_with_output().map_err(|e| e.to_string())?;
        if !output.status.success() {
            return Err(String::from_utf8_lossy(&output.stderr).into_owned());
        }
        Ok(String::from_utf8_lossy(&output.stdout).into_owned())
    })();
    let _ = fs::remove_dir_all(&cwd);
    result
}

fn run_import_behaviour(path: &str) -> Result<(), String> {
    let target = Target::from_env()?;
    let db_path = target.dir.join("matricis.db");
    let conn = matricis_core::store::open(&db_path)
        .map_err(|e| format!("Cannot open the database: {e}"))?;
    let text = fs::read_to_string(path).map_err(|e| format!("Cannot read {path}: {e}"))?;
    let mut imported = 0;
    let mut repo_ids = std::collections::BTreeSet::new();
    for (line, raw) in text.lines().enumerate() {
        if raw.trim().is_empty() {
            continue;
        }
        let value: Value = serde_json::from_str(raw)
            .map_err(|e| format!("Invalid JSON on line {}: {e}", line + 1))?;
        let get = |key: &str| {
            value
                .get(key)
                .and_then(Value::as_str)
                .ok_or_else(|| format!("Missing string key {key} on line {}", line + 1))
        };
        let repo_id = get("repo_id")?;
        let unit = get("unit")?;
        let source_hash = get("source_hash")?;
        let model = get("model")?;
        let behaviour = get("text")?;
        let version = value
            .get("prompt_version")
            .and_then(Value::as_i64)
            .ok_or_else(|| format!("Missing integer key prompt_version on line {}", line + 1))?;
        matricis_core::router::store_behaviour(
            &conn,
            repo_id,
            unit,
            source_hash,
            version,
            model,
            behaviour,
        )
        .map_err(|e| format!("Cannot store line {}: {e}", line + 1))?;
        imported += 1;
        repo_ids.insert(repo_id.to_owned());
    }
    for repo_id in repo_ids {
        let root: Option<String> = conn
            .query_row(
                "SELECT root_path FROM repo WHERE repo_id = ?1",
                [&repo_id],
                |row| row.get(0),
            )
            .ok();
        if let Some(root) = root {
            matricis_core::router::index_repo_stats(&conn, Path::new(&root))
                .map_err(|e| format!("Cannot update the index for {root}: {e}"))?;
        }
    }
    println!("imported={imported}");
    Ok(())
}

fn text<'a>(value: &'a Value, key: &str) -> &'a str {
    value.get(key).and_then(Value::as_str).unwrap_or("-")
}

fn list<'a>(value: &'a Value, key: &str) -> &'a [Value] {
    value
        .get(key)
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[])
}

/// Format the reply of `GET /v0/status` as plain text.
pub fn format_status(status: &Value) -> String {
    let mut out = String::new();
    let sessions = list(status, "sessions");
    out.push_str(&format!("Sessions: {}\n", sessions.len()));
    for item in sessions {
        out.push_str(&format!(
            "  {}  {}  branch {}  last seen {}\n    repo {}  worktree {}\n",
            text(item, "session_id"),
            text(item, "state"),
            text(item, "branch"),
            text(item, "last_seen_at"),
            text(item, "repo_id"),
            text(item, "worktree"),
        ));
    }
    let claims = list(status, "claims");
    out.push_str(&format!("Claims: {}\n", claims.len()));
    for item in claims {
        out.push_str(&format!(
            "  {}  by {}  until {}\n",
            text(item, "rel_path"),
            text(item, "session_id"),
            text(item, "expires_at"),
        ));
    }
    let overlaps = list(status, "overlaps");
    out.push_str(&format!("Overlaps: {}\n", overlaps.len()));
    for item in overlaps {
        let paths: Vec<&str> = list(item, "paths")
            .iter()
            .filter_map(Value::as_str)
            .collect();
        out.push_str(&format!(
            "  {} {}  {} with {}  {}\n",
            text(item, "level"),
            text(item, "kind"),
            text(item, "session_id"),
            text(item, "other_session"),
            paths.join(", "),
        ));
    }
    out
}

fn show_status(target: &Target) -> Result<(), String> {
    let status = target.call("GET", "/v0/status", None, daemon::SHORT_TIMEOUT)?;
    let health = target.health()?;
    let local = target
        .token()
        .ok()
        .map(|token| matricisd::config::token_fingerprint(&token));
    let remote = health.get("token_fingerprint").and_then(Value::as_str);
    println!("The daemon is running on 127.0.0.1:{}.", target.port);
    daemon::print_health_warnings(&target.dir, local.as_deref(), remote);
    print!("{}", format_status(&status));
    Ok(())
}

/// Format the reply of `POST /v0/route` as plain text.
pub fn format_route(result: &Value) -> String {
    let items = list(result, "results");
    if items.is_empty() {
        return "No result. Index the repo first: matricis index <repo path>\n".to_owned();
    }
    let mut out = String::new();
    for (number, item) in items.iter().enumerate() {
        let score = item.get("score").and_then(Value::as_f64).unwrap_or(0.0);
        let stale = if item.get("stale").and_then(Value::as_bool) == Some(true) {
            "  STALE"
        } else {
            ""
        };
        out.push_str(&format!(
            "{}. {}  score {:.2}  commit {}{}\n   {}\n",
            number + 1,
            text(item, "rel_path"),
            score,
            text(item, "commit_sha"),
            stale,
            text(item, "summary"),
        ));
    }
    out
}

/// Make an absolute path text. The daemon has another working folder.
fn absolute(path: &str) -> Result<String, String> {
    std::path::absolute(path)
        .map(|p| p.to_string_lossy().into_owned())
        .map_err(|e| format!("Bad path {path}: {e}"))
}

/// Find the repo id for a path in a git repo.
pub fn repo_id_for_path(path: &str) -> Result<String, String> {
    let full = absolute(path)?;
    let roots = matricisd::paths::find_roots(&full)
        .ok_or_else(|| format!("No git repo found at {full}."))?;
    Ok(matricis_core::router::repo_id_for(Path::new(&roots.main)))
}

fn show_route(
    target: &Target,
    query: &str,
    repo: Option<String>,
    k: Option<u32>,
) -> Result<(), String> {
    let mut body = json!({"query": query});
    if let Some(repo) = repo {
        body["repo_id"] = json!(repo_id_for_path(&repo)?);
    }
    if let Some(k) = k {
        body["k"] = json!(k);
    }
    let result = target.call(
        "POST",
        "/v0/route",
        Some(&body.to_string()),
        daemon::SHORT_TIMEOUT,
    )?;
    print!("{}", format_route(&result));
    Ok(())
}

fn run_index(target: &Target, repos: &[String]) -> i32 {
    let mut failed = false;
    for repo in repos {
        let outcome = absolute(repo).and_then(|full| {
            let body = json!({"repo_root": full}).to_string();
            target
                .call("POST", "/v0/index", Some(&body), daemon::INDEX_TIMEOUT)
                .map(|reply| (full, reply))
        });
        match outcome {
            Ok((full, reply)) => {
                for item in list(&reply, "indexed") {
                    println!(
                        "Indexed {}: {} units, {} files, repo id {}",
                        text(item, "path"),
                        item.get("units").and_then(Value::as_u64).unwrap_or(0),
                        item.get("files").and_then(Value::as_u64).unwrap_or(0),
                        text(item, "repo_id")
                    );
                }
                for item in list(&reply, "skipped") {
                    println!("Skipped {}: {}", text(item, "path"), text(item, "reason"));
                }
                if reply.get("indexed").and_then(Value::as_array).is_none() {
                    println!(
                        "Indexed {full}: {} units, repo id {}",
                        reply.get("units").and_then(Value::as_u64).unwrap_or(0),
                        text(&reply, "repo_id")
                    );
                }
            }
            Err(message) => {
                eprintln!("matricis: {repo}: {message}");
                failed = true;
            }
        }
    }
    i32::from(failed)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn route_text_shows_path_score_summary_and_sha() {
        let result = json!({"results": [
            {"rel_path": "src/auth", "score": 3.21456, "summary": "Login code", "commit_sha": "abc123", "stale": true},
            {"rel_path": "src/db", "score": 1.0, "summary": "Storage", "commit_sha": "def456", "stale": false}
        ]});
        let text = format_route(&result);
        assert!(text.contains("1. src/auth  score 3.21  commit abc123  STALE\n   Login code\n"));
        assert!(text.contains("2. src/db  score 1.00  commit def456\n   Storage\n"));
        assert!(format_route(&json!({"results": []})).contains("No result"));
    }

    #[test]
    fn dashboard_url_puts_token_in_fragment() {
        assert_eq!(
            dashboard_url(47700, "abc"),
            "http://127.0.0.1:47700/ui#token=abc"
        );
    }

    #[test]
    fn status_text_lists_sessions_claims_overlaps() {
        let status = json!({
            "sessions": [{"session_id": "codex:s1", "state": "ACTIVE", "branch": "main",
                          "last_seen_at": "2026-12-04T10:00:00Z", "repo_id": "r1", "worktree": "C:/r"}],
            "claims": [{"session_id": "codex:s1", "rel_path": "src/a.py", "expires_at": "2026-12-04T10:05:00Z"}],
            "overlaps": [{"session_id": "codex:s1", "level": "WARN", "kind": "SAME_FILE",
                          "other_session": "claude_code:s2", "paths": ["src/a.py"]}]
        });
        let text = format_status(&status);
        assert!(text.contains("Sessions: 1\n  codex:s1  ACTIVE  branch main"));
        assert!(text.contains("Claims: 1\n  src/a.py  by codex:s1  until 2026-12-04T10:05:00Z"));
        assert!(
            text.contains("Overlaps: 1\n  WARN SAME_FILE  codex:s1 with claude_code:s2  src/a.py")
        );
        assert!(format_status(&json!({})).contains("Sessions: 0"));
    }

    #[test]
    fn repo_id_needs_a_git_repo() {
        assert!(repo_id_for_path("Z:\\no\\such\\folder").is_err());
    }
}
