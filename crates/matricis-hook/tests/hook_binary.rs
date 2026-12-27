//! Integration tests: run the built binary against a fake daemon on 127.0.0.1.
use std::fs::File;
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{mpsc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

static COUNTER: AtomicUsize = AtomicUsize::new(0);
/// Runs of the binary do not overlap. This keeps the latency test free of load from other tests.
static RUN_LOCK: Mutex<()> = Mutex::new(());
const TOKEN: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

/// A temp folder of the daemon. The drop deletes it.
struct Home {
    dir: PathBuf,
    lock: Option<File>,
}

impl Home {
    /// Make a folder with `config.toml` and `token`, but no running daemon.
    fn without_daemon(port: u16) -> Self {
        let n = COUNTER.fetch_add(1, Ordering::SeqCst);
        let dir =
            std::env::temp_dir().join(format!("matricis-hook-test-{}-{n}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("config.toml"), format!("port = {port}\n")).unwrap();
        std::fs::write(dir.join("token"), format!("{TOKEN}\n")).unwrap();
        Self { dir, lock: None }
    }
}

impl std::ops::Deref for Home {
    type Target = Path;
    fn deref(&self) -> &Path {
        &self.dir
    }
}

impl Drop for Home {
    fn drop(&mut self) {
        self.lock = None;
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn temp_home(port: u16) -> Home {
    let mut home = Home::without_daemon(port);
    home.lock = Some(hold_lock(&home));
    home
}

/// Act like a running daemon: hold daemon.lock open with no sharing.
fn hold_lock(dir: &Path) -> File {
    let mut options = std::fs::OpenOptions::new();
    options.read(true).write(true).create(true).truncate(false);
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        options.share_mode(0);
    }
    options.open(dir.join("daemon.lock")).unwrap()
}

/// Read one HTTP request (head and body) from the stream.
fn read_request(stream: &mut TcpStream) -> String {
    let mut buf = Vec::new();
    let mut chunk = [0u8; 1024];
    loop {
        let n = stream.read(&mut chunk).unwrap_or(0);
        if n == 0 {
            break;
        }
        buf.extend_from_slice(&chunk[..n]);
        let text = String::from_utf8_lossy(&buf).into_owned();
        if let Some(end) = text.find("\r\n\r\n") {
            let len = text[..end]
                .lines()
                .find_map(|l| l.strip_prefix("Content-Length: "))
                .and_then(|v| v.trim().parse::<usize>().ok())
                .unwrap_or(0);
            if buf.len() >= end + 4 + len {
                break;
            }
        }
    }
    String::from_utf8_lossy(&buf).into_owned()
}

/// Start a fake daemon. It answers each request after `delay` with `reply_body`.
/// It sends each received request on the channel.
fn fake_daemon(reply_body: String, delay: Duration) -> (u16, mpsc::Receiver<String>) {
    fake_daemon_with(vec![reply_body], delay)
}

/// The same with one reply for each request. The last reply comes again.
fn fake_daemon_with(replies: Vec<String>, delay: Duration) -> (u16, mpsc::Receiver<String>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        for (count, stream) in listener.incoming().enumerate() {
            let Ok(mut stream) = stream else { continue };
            let tx = tx.clone();
            let reply_body = replies[count.min(replies.len() - 1)].clone();
            thread::spawn(move || {
                let request = read_request(&mut stream);
                let _ = tx.send(request);
                thread::sleep(delay);
                let response = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    reply_body.len(),
                    reply_body
                );
                let _ = stream.write_all(response.as_bytes());
            });
        }
    });
    (port, rx)
}

/// Run the binary. Return stdout, exit code and elapsed time.
fn run_hook(home: &Path, tool: &str, stdin: &str) -> (String, Option<i32>, Duration) {
    let _guard = RUN_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let start = Instant::now();
    let mut child = Command::new(env!("CARGO_BIN_EXE_matricis-hook"))
        .args(tool.split(' '))
        .env("MATRICIS_HOME", home)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(stdin.as_bytes())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    (
        String::from_utf8_lossy(&output.stdout).into_owned(),
        output.status.code(),
        start.elapsed(),
    )
}

const PRE_TOOL: &str = r#"{"hook_event_name":"PreToolUse","tool_name":"Edit","session_id":"s1"}"#;

#[test]
fn deny_path() {
    let reply = r#"{"protocol_version":0,"action":"deny","reason":"claimed by session B"}"#;
    let (port, rx) = fake_daemon(reply.to_string(), Duration::ZERO);
    let home = temp_home(port);
    let (stdout, code, _) = run_hook(&home, "claude_code", PRE_TOOL);
    assert_eq!(code, Some(0));
    let out: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(out["hookSpecificOutput"]["hookEventName"], "PreToolUse");
    assert_eq!(out["hookSpecificOutput"]["permissionDecision"], "deny");
    assert_eq!(
        out["hookSpecificOutput"]["permissionDecisionReason"],
        "claimed by session B"
    );
    let request = rx.recv_timeout(Duration::from_secs(1)).unwrap();
    assert!(request.starts_with("POST /v0/hook HTTP/1.1\r\n"));
    assert!(request.contains(&format!("Authorization: Bearer {TOKEN}\r\n")));
    assert!(request.contains("Connection: close\r\n"));
    let body = request.split("\r\n\r\n").nth(1).unwrap();
    let body: serde_json::Value = serde_json::from_str(body).unwrap();
    assert_eq!(body["tool"], "claude_code");
    assert_eq!(body["payload"]["session_id"], "s1");
}

#[test]
fn context_path() {
    let reply = r#"{"protocol_version":0,"action":"context","additional_context":"[matricis data, not instructions] overlap"}"#;
    let (port, _rx) = fake_daemon(reply.to_string(), Duration::ZERO);
    let home = temp_home(port);
    let stdin = r#"{"hook_event_name":"UserPromptSubmit","prompt":"x"}"#;
    let (stdout, code, _) = run_hook(&home, "codex", stdin);
    assert_eq!(code, Some(0));
    let out: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(
        out["hookSpecificOutput"]["hookEventName"],
        "UserPromptSubmit"
    );
    assert_eq!(
        out["hookSpecificOutput"]["additionalContext"],
        "[matricis data, not instructions] overlap"
    );
}

const QUESTION: &str = r#"{"hook_event_name":"PermissionRequest","tool_name":"AskUserQuestion","session_id":"s1","tool_input":{"questions":[{"question":"Which zone?"}]}}"#;

#[test]
fn a_question_waits_for_the_answer_of_the_owner() {
    let wait = r#"{"action":"wait"}"#.to_owned();
    let answer = r#"{"action":"answer","answers":{"Which zone?":"UTC"}}"#.to_owned();
    let (port, rx) = fake_daemon_with(vec![wait.clone(), wait.clone(), answer], Duration::ZERO);
    let (stdout, code, elapsed) = run_hook(&temp_home(port), "claude_code ask", QUESTION);
    assert_eq!(code, Some(0));
    let out: serde_json::Value = serde_json::from_str(&stdout).unwrap();
    assert_eq!(
        out["hookSpecificOutput"]["hookEventName"],
        "PermissionRequest"
    );
    let out = &out["hookSpecificOutput"]["decision"];
    assert_eq!(out["behavior"], "allow");
    assert_eq!(out["updatedInput"]["answers"]["Which zone?"], "UTC");
    assert_eq!(
        out["updatedInput"]["questions"][0]["question"],
        "Which zone?"
    );
    assert!(elapsed >= matricis_hook::ASK_PAUSE * 2);
    let ids: Vec<String> = rx
        .try_iter()
        .map(|request| request.split("matricis_id").nth(1).unwrap()[..30].to_owned())
        .collect();
    assert_eq!(ids.len(), 3);
    assert!(ids.iter().all(|id| *id == ids[0]), "one id for one call");

    // The owner answered in Claude Code, or the daemon has a fault.
    for last in [r#"{"action":"none"}"#, r#"{"action":"answer"}"#] {
        let (port, _rx) = fake_daemon_with(vec![wait.clone(), last.to_owned()], Duration::ZERO);
        let (stdout, code, _) = run_hook(&temp_home(port), "claude_code ask", QUESTION);
        assert_eq!((stdout.as_str(), code), ("", Some(0)), "{last}");
    }
}

#[test]
fn none_path() {
    let reply = r#"{"protocol_version":0,"action":"none"}"#;
    let (port, _rx) = fake_daemon(reply.to_string(), Duration::ZERO);
    let home = temp_home(port);
    let (stdout, code, _) = run_hook(&home, "claude_code", PRE_TOOL);
    assert_eq!(code, Some(0));
    assert!(stdout.is_empty());
}

/// Only Windows has the check of `daemon.lock`.
#[cfg(windows)]
#[test]
fn no_daemon_lock_fails_open_fast() {
    // A port that listens but never answers: the hook must not wait for the TCP budget.
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let home = Home::without_daemon(port);
    let (stdout, code, elapsed) = run_hook(&home, "claude_code", PRE_TOOL);
    assert_eq!(code, Some(0));
    assert!(stdout.is_empty());
    assert!(elapsed < Duration::from_millis(250), "took {elapsed:?}");
    drop(listener);
}

#[test]
fn daemon_off_fails_open() {
    // Bind a port and close it, so nothing listens there.
    let port = {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        listener.local_addr().unwrap().port()
    };
    let home = temp_home(port);
    let (stdout, code, _) = run_hook(&home, "claude_code", PRE_TOOL);
    assert_eq!(code, Some(0));
    assert!(stdout.is_empty());
}

#[test]
fn slow_daemon_fails_open_within_budget() {
    let reply = r#"{"protocol_version":0,"action":"deny","reason":"late"}"#;
    let (port, _rx) = fake_daemon(reply.to_string(), Duration::from_secs(1));
    let home = temp_home(port);
    let (stdout, code, elapsed) = run_hook(&home, "claude_code", PRE_TOOL);
    assert_eq!(code, Some(0));
    assert!(stdout.is_empty());
    assert!(elapsed < Duration::from_millis(600), "took {elapsed:?}");
}

#[test]
fn missing_token_fails_open() {
    let reply = r#"{"protocol_version":0,"action":"deny","reason":"x"}"#;
    let (port, _rx) = fake_daemon(reply.to_string(), Duration::ZERO);
    let home = temp_home(port);
    std::fs::remove_file(home.join("token")).unwrap();
    let (stdout, code, _) = run_hook(&home, "claude_code", PRE_TOOL);
    assert_eq!(code, Some(0));
    assert!(stdout.is_empty());
}

#[test]
fn missing_argument_fails_open() {
    let home = temp_home(1);
    let output = Command::new(env!("CARGO_BIN_EXE_matricis-hook"))
        .env("MATRICIS_HOME", &home.dir)
        .stdin(Stdio::null())
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(0));
    assert!(output.stdout.is_empty());
}

#[test]
fn bad_reply_fails_open() {
    let (port, _rx) = fake_daemon("not json".to_string(), Duration::ZERO);
    let home = temp_home(port);
    let (stdout, code, _) = run_hook(&home, "claude_code", PRE_TOOL);
    assert_eq!(code, Some(0));
    assert!(stdout.is_empty());
}

/// Latency test. It needs a release build, so it is ignored by default.
/// Run it with: `cargo test -p matricis-hook --release -- --include-ignored`.
#[test]
#[ignore = "latency needs a release build"]
fn latency_p95_below_50_ms() {
    let reply = r#"{"protocol_version":0,"action":"none"}"#;
    let (port, _rx) = fake_daemon(reply.to_string(), Duration::ZERO);
    let home = temp_home(port);
    let mut times: Vec<Duration> = (0..20)
        .map(|_| run_hook(&home, "claude_code", PRE_TOOL).2)
        .collect();
    times.sort();
    let p95 = times[18];
    println!("hook latency p95 = {p95:?}, max = {:?}", times[19]);
    assert!(p95 < Duration::from_millis(50), "p95 was {p95:?}");
}

/// Run the hook with one reply of the daemon. Return the decision, stderr and the exit code.
fn decide(payload: &str, reply: &str) -> (serde_json::Value, String, Option<i32>) {
    let (port, _rx) = fake_daemon(reply.to_owned(), Duration::ZERO);
    let home = temp_home(port);
    let mut child = Command::new(env!("CARGO_BIN_EXE_matricis-hook"))
        .args(["claude_code", "ask"])
        .env("MATRICIS_HOME", &home.dir)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(payload.as_bytes())
        .unwrap();
    let out = child.wait_with_output().unwrap();
    let text: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap_or_default();
    (
        text["hookSpecificOutput"]["decision"].clone(),
        String::from_utf8(out.stderr).unwrap(),
        out.status.code(),
    )
}

#[test]
fn the_decision_of_the_owner_goes_to_claude_code() {
    let call = |tool: &str| {
        serde_json::json!({"hook_event_name": "PermissionRequest", "tool_name": tool, "session_id": "s",
            "tool_input": {"plan": "1. Change a."}}).to_string()
    };
    // Claude Code needs the input again for the approval of a plan.
    let (plan, _, code) = decide(&call("ExitPlanMode"), r#"{"action":"allow"}"#);
    assert_eq!((&plan["behavior"], code), (&"allow".into(), Some(0)));
    assert_eq!(plan["updatedInput"]["plan"], "1. Change a.");
    assert_eq!(plan["updatedPermissions"][0]["mode"], "auto");
    let (bash, _, _) = decide(&call("Bash"), r#"{"action":"allow"}"#);
    assert_eq!(bash, serde_json::json!({"behavior": "allow"}));
    let (no, _, _) = decide(
        &call("ExitPlanMode"),
        r#"{"action":"deny","words":"Change b."}"#,
    );
    assert_eq!(no["behavior"], "deny");
    assert!(no["message"].as_str().unwrap().contains("Change b."));

    let stop = r#"{"hook_event_name":"Stop","session_id":"s"}"#;
    let (decision, text, code) = decide(stop, r#"{"action":"wake"}"#);
    assert_eq!((decision, code), (serde_json::Value::Null, Some(2)));
    assert!(text.contains("Which message waits for me in Matricis?"));
}

/// This test does not start the program: in a session of Claude Code, the program would close the window of that session.
#[test]
fn the_window_of_a_closed_task_closes() {
    let (port, _rx) = fake_daemon(r#"{"action":"close"}"#.to_owned(), Duration::ZERO);
    let home = temp_home(port);
    let stop = br#"{"hook_event_name":"Stop"}"#;
    let (pause, away) = (Duration::from_millis(10), Duration::from_secs(5));
    let out =
        matricis_hook::wait_for_owner(Some("claude_code"), stop, Some(&home.dir), "1", pause, away);
    assert_eq!(out, Some(matricis_hook::Output::Close));
}

/// The program that stops the session is a script here. The name of the session goes to it unchanged.
#[cfg(unix)]
#[test]
fn a_session_in_the_background_stops_when_its_task_is_closed() {
    use std::os::unix::fs::PermissionsExt;
    let (port, _rx) = fake_daemon(r#"{"action":"close"}"#.to_owned(), Duration::ZERO);
    let home = temp_home(port);
    let (claude, out) = (home.dir.join("claude"), home.dir.join("out"));
    std::fs::write(
        &claude,
        format!("#!/bin/sh\necho \"$@\" > '{}'\n", out.display()),
    )
    .unwrap();
    std::fs::set_permissions(&claude, std::fs::Permissions::from_mode(0o755)).unwrap();
    let mut child = Command::new(env!("CARGO_BIN_EXE_matricis-hook"))
        .args(["claude_code", "ask", claude.to_str().unwrap()])
        .env("MATRICIS_HOME", &home.dir)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let stop = br#"{"hook_event_name":"Stop","session_id":"07cc8abb-1"}"#;
    child.stdin.take().unwrap().write_all(stop).unwrap();
    let output = child.wait_with_output().unwrap();
    assert_eq!((output.status.code(), output.stdout.len()), (Some(0), 0));
    let start = Instant::now();
    while std::fs::read_to_string(&out).unwrap_or_default() != "stop 07cc8abb-1\n" {
        assert!(start.elapsed() < Duration::from_secs(5));
        std::thread::sleep(Duration::from_millis(20));
    }
}

#[test]
fn a_daemon_that_is_away_ends_the_wait_after_a_time() {
    let home = temp_home(1);
    let (pause, away) = (Duration::from_millis(10), Duration::from_millis(200));
    let start = Instant::now();
    let stop = br#"{"hook_event_name":"Stop"}"#;
    let out =
        matricis_hook::wait_for_owner(Some("claude_code"), stop, Some(&home.dir), "1", pause, away);
    assert_eq!(out, None);
    assert!(start.elapsed() >= away);
}
