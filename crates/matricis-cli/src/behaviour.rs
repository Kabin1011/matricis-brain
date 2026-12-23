//! Text about the behaviour of each unit, for the router: make it with a model, or import it.

use crate::absolute;
use crate::daemon::{self, Target};
use serde_json::{json, Value};
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{mpsc, Arc, Mutex};
use std::time::{Duration, Instant};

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

pub fn summarize(repos: &[String], dry_run: bool, jobs: usize) -> Result<(), String> {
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
    let mut command = Command::new(executable);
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

pub fn import(path: &str) -> Result<(), String> {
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
