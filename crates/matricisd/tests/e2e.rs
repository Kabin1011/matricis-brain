//! End-to-end test: the real `matricisd` binary and the real `matricis-hook` binary.
//!
//! `CARGO_BIN_EXE_matricis-hook` is not set for this package, because the hook binary belongs to
//! another package. The test asks cargo for the path of the hook binary. If cargo cannot build it,
//! the test prints a note and ends without failure.
mod common;

use common::{make_repo, TempDir};
use serde_json::{json, Value};
use std::io::{Read, Write};
use std::net::{Ipv4Addr, SocketAddr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

struct Daemon {
    child: Child,
}

impl Drop for Daemon {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn free_port() -> u16 {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
    listener.local_addr().unwrap().port()
}

fn http_get(port: u16, path: &str) -> Option<String> {
    let addr = SocketAddr::from((Ipv4Addr::LOCALHOST, port));
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(300)).ok()?;
    stream.set_read_timeout(Some(Duration::from_secs(2))).ok()?;
    let request =
        format!("GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n");
    stream.write_all(request.as_bytes()).ok()?;
    let mut text = String::new();
    stream.read_to_string(&mut text).ok()?;
    Some(text)
}

fn start_daemon(home: &Path) -> Daemon {
    let child = Command::new(env!("CARGO_BIN_EXE_matricisd"))
        .env("MATRICIS_HOME", home)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .expect("daemon must start");
    Daemon { child }
}

/// Build the hook binary with cargo and return its path.
fn hook_binary() -> Option<PathBuf> {
    let cargo = std::env::var("CARGO").unwrap_or_else(|_| "cargo".to_owned());
    let output = Command::new(cargo)
        .current_dir(env!("CARGO_MANIFEST_DIR"))
        .args([
            "build",
            "-q",
            "-p",
            "matricis-hook",
            "--message-format=json",
        ])
        .stdin(Stdio::null())
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    String::from_utf8_lossy(&output.stdout)
        .lines()
        .find_map(|line| {
            let value: Value = serde_json::from_str(line).ok()?;
            if value["reason"] == "compiler-artifact" && value["target"]["name"] == "matricis-hook"
            {
                value["executable"].as_str().map(PathBuf::from)
            } else {
                None
            }
        })
}

/// Run the hook binary with a payload on stdin. Return stdout and the exit code.
fn run_hook(binary: &Path, home: &Path, payload: &Value) -> (String, Option<i32>) {
    let mut child = Command::new(binary)
        .arg("claude_code")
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
        .write_all(payload.to_string().as_bytes())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    (
        String::from_utf8_lossy(&output.stdout).into_owned(),
        output.status.code(),
    )
}

fn pre(session: &str, cwd: &str, file: &str) -> Value {
    json!({"session_id": session, "cwd": cwd, "hook_event_name": "PreToolUse",
           "tool_name": "Edit", "tool_input": {"file_path": file}})
}

#[test]
fn real_hook_binary_against_real_daemon() {
    let Some(hook) = hook_binary() else {
        eprintln!("NOTE: cannot build matricis-hook with cargo. The end-to-end test is skipped.");
        return;
    };
    let home = TempDir::new("e2e-home");
    let port = free_port();
    std::fs::write(home.path.join("config.toml"), format!("port = {port}\n")).unwrap();
    let _daemon = start_daemon(&home.path);

    // Wait until the health endpoint answers.
    let deadline = Instant::now() + Duration::from_secs(15);
    loop {
        if http_get(port, "/v0/health").is_some_and(|text| text.starts_with("HTTP/1.1 200")) {
            break;
        }
        assert!(Instant::now() < deadline, "daemon did not start");
        std::thread::sleep(Duration::from_millis(100));
    }
    // The token file exists and has 64 hex characters.
    let token = std::fs::read_to_string(home.path.join("token")).unwrap();
    assert_eq!(token.trim().len(), 64);
    // A request without a token gets 401.
    assert!(http_get(port, "/v0/status")
        .unwrap()
        .starts_with("HTTP/1.1 401"));

    let repo = TempDir::new("e2e-repo");
    make_repo(&repo.path);
    let cwd = repo.text();

    let (out_a, code_a) = run_hook(&hook, &home.path, &pre("A", &cwd, "src/a.rs"));
    assert_eq!(code_a, Some(0));
    assert_eq!(out_a.trim(), "", "A must get no output");

    let (out_b, code_b) = run_hook(&hook, &home.path, &pre("B", &cwd, "src/a.rs"));
    assert_eq!(code_b, Some(0));
    let reply: Value = serde_json::from_str(out_b.trim()).expect("B must get the deny JSON");
    assert_eq!(reply["hookSpecificOutput"]["permissionDecision"], "deny");
    assert!(reply["hookSpecificOutput"]["permissionDecisionReason"]
        .as_str()
        .unwrap()
        .contains("claude_code:A"));

    // A second daemon on the same port stops with a clear message.
    let second = Command::new(env!("CARGO_BIN_EXE_matricisd"))
        .env("MATRICIS_HOME", &home.path)
        .stdin(Stdio::null())
        .output()
        .unwrap();
    assert!(!second.status.success());
    assert!(String::from_utf8_lossy(&second.stderr).contains("already in use"));
}
