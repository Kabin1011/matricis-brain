//! matricis: command line interface for the Matricis daemon and hooks.
//!
//! Modules:
//! - `args`: command line parser.
//! - `behaviour`: text for the router.
//! - `http`: small HTTP client.
//! - `daemon`: connection to the daemon, start, stop and status.
//! - `settings`: merge of hooks into the JSON files of Claude Code and Codex.
//! - `hook_files`: plan, backup and write of these files.
//! - `install`: install and uninstall of the files.
//! - `setup`: the complete install, with the stop and the start of the programs.
//! - `app_files`: the bot and the shortcuts of the installed app.
//! - `processes`: programs that run from the installed folder.
//! - `user_path`: the PATH of the user.
//! - `update`: find and get a new version.

pub mod app_files;
pub mod args;
mod behaviour;
pub mod daemon;
pub mod hook_files;
pub mod http;
pub mod install;
pub mod mcp;
pub mod processes;
pub mod settings;
pub mod setup;
#[cfg(test)]
mod test_folder;
pub mod update;
pub mod user_path;

use args::Command;
use daemon::Target;
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::process::Command as ProcessCommand;
use std::time::Duration;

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
            println!("matricis {}", matricis_core::VERSION);
            0
        }
        Command::Install { dry_run, force } => report(setup::run(dry_run, force)),
        Command::Uninstall { dry_run } => report(run_uninstall(dry_run)),
        Command::Summarize {
            repos,
            dry_run,
            jobs,
        } => report(behaviour::summarize(&repos, dry_run, jobs)),
        Command::ImportBehaviour { path } => report(behaviour::import(&path)),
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
