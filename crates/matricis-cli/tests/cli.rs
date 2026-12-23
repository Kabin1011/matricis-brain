//! Integration tests: run the `matricis` binary with temporary folders only.
//! The tests never touch the real user files. Each run sets all override variables.

use serde_json::{json, Value};
use std::fs;
use std::io::{Read, Write};
use std::net::{Ipv4Addr, TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Output};
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{Arc, Mutex};

const TOKEN: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

struct Temp(PathBuf);

impl Temp {
    fn new() -> Self {
        static COUNT: AtomicU32 = AtomicU32::new(0);
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.subsec_nanos())
            .unwrap_or(0);
        let dir = std::env::temp_dir().join(format!(
            "matricis-cli-it-{}-{}-{nanos}",
            std::process::id(),
            COUNT.fetch_add(1, Ordering::SeqCst)
        ));
        fs::create_dir_all(&dir).unwrap();
        Temp(dir)
    }

    fn path(&self, name: &str) -> PathBuf {
        self.0.join(name)
    }
}

impl Drop for Temp {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// A sandbox: all paths that the CLI uses point into one temporary folder.
struct Sandbox {
    temp: Temp,
}

impl Sandbox {
    fn new() -> Self {
        let sandbox = Sandbox { temp: Temp::new() };
        fs::create_dir_all(sandbox.exe_dir()).unwrap();
        // Copy the real CLI to a folder with two dummy programs. The installer copies from there.
        fs::copy(
            env!("CARGO_BIN_EXE_matricis"),
            sandbox.exe_dir().join("matricis.exe"),
        )
        .unwrap();
        fs::write(sandbox.exe_dir().join("matricisd.exe"), b"dummy daemon").unwrap();
        fs::write(sandbox.exe_dir().join("matricis-hook.exe"), b"dummy hook").unwrap();
        fs::write(sandbox.exe_dir().join("matricis-tray.exe"), b"dummy tray").unwrap();
        sandbox
    }

    fn exe_dir(&self) -> PathBuf {
        self.temp.path("src")
    }
    fn claude(&self) -> PathBuf {
        self.temp.path("claude").join("settings.json")
    }
    fn codex(&self) -> PathBuf {
        self.temp.path("codex").join("hooks.json")
    }
    fn startup(&self) -> PathBuf {
        self.temp.path("startup")
    }
    fn bin(&self) -> PathBuf {
        self.temp.path("bin")
    }
    fn home(&self) -> PathBuf {
        self.temp.path("home")
    }

    fn run(&self, args: &[&str]) -> Output {
        Command::new(self.exe_dir().join("matricis.exe"))
            .args(args)
            .env("MATRICIS_CLAUDE_SETTINGS", self.claude())
            .env("MATRICIS_CODEX_HOOKS", self.codex())
            .env("MATRICIS_STARTUP_DIR", self.startup())
            .env("MATRICIS_BIN_DIR", self.bin())
            .env("MATRICIS_HOME", self.home())
            .env("MATRICIS_SKIP_PATH", "1")
            .output()
            .unwrap()
    }
}

fn out(output: &Output) -> String {
    String::from_utf8_lossy(&output.stdout).into_owned()
}

fn err(output: &Output) -> String {
    String::from_utf8_lossy(&output.stderr).into_owned()
}

fn read_json(path: &Path) -> Value {
    serde_json::from_str(&fs::read_to_string(path).unwrap()).unwrap()
}

fn backups(dir: &Path) -> Vec<String> {
    fs::read_dir(dir)
        .map(|entries| {
            entries
                .filter_map(|e| e.ok())
                .map(|e| e.file_name().to_string_lossy().into_owned())
                .filter(|name| name.contains(".matricis-bak-"))
                .collect()
        })
        .unwrap_or_default()
}

fn free_port() -> u16 {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
    listener.local_addr().unwrap().port()
}

const WEEK0_SETTINGS: &str = r#"{
  "model": "opus",
  "hooks": {
    "SessionStart": [{"hooks": [{"type": "command", "command": "\"py\" w0.py\" hook claude_code", "timeout": 5}]}]
  }
}"#;

#[test]
fn install_dry_run_writes_nothing() {
    let sandbox = Sandbox::new();
    fs::create_dir_all(sandbox.claude().parent().unwrap()).unwrap();
    fs::write(sandbox.claude(), WEEK0_SETTINGS).unwrap();
    let output = sandbox.run(&["install", "--dry-run"]);
    assert!(output.status.success(), "{}", err(&output));
    let text = out(&output);
    assert!(text.contains("would copy"), "{text}");
    assert!(text.contains("add hook for PreToolUse"), "{text}");
    assert!(text.contains("the start at logon"), "{text}");
    assert!(text.contains("/hooks"), "{text}");
    assert_eq!(
        fs::read_to_string(sandbox.claude()).unwrap(),
        WEEK0_SETTINGS
    );
    assert!(!sandbox.codex().exists());
    assert!(!sandbox.bin().exists());
    assert!(!sandbox.startup().exists());
    assert!(backups(sandbox.claude().parent().unwrap()).is_empty());
}

#[test]
fn install_then_uninstall_round_trip() {
    let sandbox = Sandbox::new();
    fs::create_dir_all(sandbox.claude().parent().unwrap()).unwrap();
    fs::write(sandbox.claude(), WEEK0_SETTINGS).unwrap();

    fs::create_dir_all(sandbox.startup()).unwrap();
    fs::write(sandbox.startup().join("matricisd.vbs"), "matricis-tray.exe").unwrap();
    let output = sandbox.run(&["install"]);
    assert!(output.status.success(), "{}", err(&output));
    assert!(out(&output).contains("/hooks"));
    for name in [
        "matricisd.exe",
        "matricis-hook.exe",
        "matricis.exe",
        "matricis-tray.exe",
    ] {
        assert!(sandbox.bin().join(name).is_file(), "{name}");
    }
    // The script of an older version goes away. Only Windows has shortcuts.
    assert!(!sandbox.startup().join("matricisd.vbs").exists());
    assert_eq!(
        sandbox.startup().join("Matricis at logon.lnk").is_file(),
        cfg!(windows)
    );
    assert!(sandbox.bin().join("intake").join("intake.py").is_file());

    let claude = read_json(&sandbox.claude());
    assert_eq!(claude["model"], "opus");
    let start = claude["hooks"]["SessionStart"].as_array().unwrap();
    assert_eq!(start.len(), 2, "week 0 hook stays");
    assert!(start[0]["hooks"][0]["command"]
        .as_str()
        .unwrap()
        .contains("w0.py"));
    let command = start[1]["hooks"][0]["command"].as_str().unwrap();
    assert!(command.starts_with('"') && command.ends_with("matricis-hook.exe\" claude_code"));
    assert_eq!(claude["hooks"]["PreToolUse"][0]["matcher"], "*");
    assert_eq!(backups(sandbox.claude().parent().unwrap()).len(), 1);

    let codex = read_json(&sandbox.codex());
    let end = &codex["hooks"]["SessionEnd"][0]["hooks"][0];
    assert_eq!(end["timeout"], 3);
    assert!(end["command"]
        .as_str()
        .unwrap()
        .ends_with("matricis-hook.exe\" codex"));
    // Codex runs commandWindows in PowerShell: no leading quoted string.
    let windows = end["commandWindows"].as_str().unwrap();
    assert!(
        windows.ends_with("matricis-hook.exe codex")
            || windows.ends_with("matricis-hook.exe\" codex")
    );
    assert!(!windows.starts_with('"'), "{windows}");
    assert!(
        backups(sandbox.codex().parent().unwrap()).is_empty(),
        "new file, no backup"
    );

    // A second install changes nothing and makes no new backup.
    let after_first = fs::read_to_string(sandbox.claude()).unwrap();
    let second = sandbox.run(&["install"]);
    assert!(second.status.success(), "{}", err(&second));
    assert_eq!(fs::read_to_string(sandbox.claude()).unwrap(), after_first);
    assert_eq!(backups(sandbox.claude().parent().unwrap()).len(), 1);
    assert!(out(&second).contains("hooks are already correct"));

    // Uninstall removes only our entries.
    let dry = sandbox.run(&["uninstall", "--dry-run"]);
    assert!(dry.status.success());
    assert!(out(&dry).contains("would edit"));
    let removal = sandbox.run(&["uninstall"]);
    assert!(removal.status.success(), "{}", err(&removal));
    let claude = read_json(&sandbox.claude());
    assert_eq!(
        claude,
        serde_json::from_str::<Value>(WEEK0_SETTINGS).unwrap()
    );
    assert_eq!(read_json(&sandbox.codex()), json!({}));
    assert!(!sandbox.startup().join("Matricis at logon.lnk").exists());
    assert!(
        sandbox.bin().join("matricisd.exe").is_file(),
        "programs stay"
    );
    assert!(backups(sandbox.claude().parent().unwrap()).len() >= 2);
}

#[test]
fn malformed_settings_stop_the_install_before_any_write() {
    let sandbox = Sandbox::new();
    fs::create_dir_all(sandbox.claude().parent().unwrap()).unwrap();
    fs::write(sandbox.claude(), "{ \"hooks\": ").unwrap();
    let output = sandbox.run(&["install"]);
    assert_eq!(output.status.code(), Some(1));
    assert!(err(&output).contains("not valid JSON"), "{}", err(&output));
    assert_eq!(
        fs::read_to_string(sandbox.claude()).unwrap(),
        "{ \"hooks\": "
    );
    assert!(!sandbox.bin().exists(), "no program is copied");
    assert!(!sandbox.codex().exists());
    assert!(!sandbox.startup().exists());
    assert!(backups(sandbox.claude().parent().unwrap()).is_empty());
}

#[test]
fn install_reports_missing_programs() {
    let sandbox = Sandbox::new();
    fs::remove_file(sandbox.exe_dir().join("matricisd.exe")).unwrap();
    let output = sandbox.run(&["install"]);
    assert_eq!(output.status.code(), Some(1));
    assert!(err(&output).contains("matricisd.exe"));
    assert!(!sandbox.claude().exists());
}

#[test]
fn wrong_arguments_give_exit_code_2() {
    let sandbox = Sandbox::new();
    assert_eq!(sandbox.run(&["bogus"]).status.code(), Some(2));
    assert_eq!(sandbox.run(&["route"]).status.code(), Some(2));
    assert_eq!(sandbox.run(&["--help"]).status.code(), Some(0));
}

#[test]
fn status_and_daemon_status_say_off_with_exit_1() {
    let sandbox = Sandbox::new();
    fs::create_dir_all(sandbox.home()).unwrap();
    fs::write(
        sandbox.home().join("config.toml"),
        format!("port = {}\n", free_port()),
    )
    .unwrap();
    let status = sandbox.run(&["status"]);
    assert_eq!(status.status.code(), Some(1));
    assert!(err(&status).contains("off"), "{}", err(&status));
    let daemon = sandbox.run(&["daemon", "status"]);
    assert_eq!(daemon.status.code(), Some(1));
    assert!(out(&daemon).contains("off"));
    fs::write(sandbox.home().join("token"), format!("{TOKEN}\n")).unwrap();
    let status = sandbox.run(&["status"]);
    assert_eq!(status.status.code(), Some(1));
    assert!(err(&status).contains("off"));
    let stop = sandbox.run(&["daemon", "stop"]);
    assert_eq!(stop.status.code(), Some(0));
}

type Seen = Arc<Mutex<Vec<(String, String, String)>>>;

/// A fake daemon. It checks the bearer token and records each request.
fn fake_daemon(port: u16) -> Seen {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, port)).unwrap();
    let seen: Seen = Arc::new(Mutex::new(Vec::new()));
    let log = seen.clone();
    std::thread::spawn(move || {
        for stream in listener.incoming().flatten() {
            let _ = handle(stream, &log);
        }
    });
    seen
}

fn handle(mut stream: TcpStream, log: &Seen) -> std::io::Result<()> {
    let mut data = Vec::new();
    let mut chunk = [0u8; 1024];
    let (head, mut body) = loop {
        let n = stream.read(&mut chunk)?;
        if n == 0 {
            return Ok(());
        }
        data.extend_from_slice(&chunk[..n]);
        if let Some(pos) = data.windows(4).position(|w| w == b"\r\n\r\n") {
            let head = String::from_utf8_lossy(&data[..pos]).into_owned();
            break (head, data[pos + 4..].to_vec());
        }
    };
    let length: usize = head
        .lines()
        .find_map(|l| {
            l.to_ascii_lowercase()
                .strip_prefix("content-length:")
                .map(|v| v.trim().parse().unwrap_or(0))
        })
        .unwrap_or(0);
    while body.len() < length {
        let n = stream.read(&mut chunk)?;
        if n == 0 {
            break;
        }
        body.extend_from_slice(&chunk[..n]);
    }
    let first = head.lines().next().unwrap_or("").to_owned();
    let mut parts = first.split_whitespace();
    let method = parts.next().unwrap_or("").to_owned();
    let path = parts.next().unwrap_or("").to_owned();
    let authorized = head.contains(&format!("Bearer {TOKEN}"));
    log.lock().unwrap().push((
        method,
        path.clone(),
        String::from_utf8_lossy(&body).into_owned(),
    ));
    let (code, reply) = if path == "/v0/health" {
        (200, json!({"protocol_version": 0, "status": "ok"}))
    } else if !authorized {
        (
            401,
            json!({"protocol_version": 0, "error": "UNAUTHORIZED", "message": "A valid bearer token is required."}),
        )
    } else if path == "/v0/status" {
        (
            200,
            json!({
                "protocol_version": 0,
                "sessions": [{"session_id": "claude_code:s1", "tool": "claude_code", "repo_id": "r1",
                              "worktree": "C:/r", "branch": "main", "state": "ACTIVE",
                              "started_at": "t0", "last_seen_at": "t1"}],
                "claims": [{"session_id": "claude_code:s1", "repo_id": "r1", "rel_path": "src/a.py", "expires_at": "t2"}],
                "overlaps": []
            }),
        )
    } else if path == "/v0/route" {
        (
            200,
            json!({"protocol_version": 0, "results": [
            {"unit_id": "r1:src", "rel_path": "src", "score": 2.5, "summary": "Source folder",
             "commit_sha": "abc1234", "stale": false}]}),
        )
    } else if path == "/v0/index" {
        (
            200,
            json!({"protocol_version": 0, "repo_id": "r1", "units": 7}),
        )
    } else {
        (404, json!({"error": "NOT_FOUND", "message": "x"}))
    };
    let text = reply.to_string();
    write!(
        stream,
        "HTTP/1.1 {code} X\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}",
        text.len()
    )
}

fn sandbox_with_fake_daemon(token_ok: bool) -> (Sandbox, Seen) {
    let sandbox = Sandbox::new();
    let port = free_port();
    fs::create_dir_all(sandbox.home()).unwrap();
    fs::write(
        sandbox.home().join("config.toml"),
        format!("port = {port}\n"),
    )
    .unwrap();
    let token = if token_ok {
        TOKEN.to_owned()
    } else {
        "f".repeat(64)
    };
    fs::write(sandbox.home().join("token"), format!("{token}\n")).unwrap();
    (sandbox, fake_daemon(port))
}

#[test]
fn status_route_and_index_talk_to_the_daemon() {
    let (sandbox, seen) = sandbox_with_fake_daemon(true);

    let status = sandbox.run(&["status"]);
    assert!(status.status.success(), "{}", err(&status));
    let text = out(&status);
    assert!(text.contains("claude_code:s1"), "{text}");
    assert!(text.contains("src/a.py"), "{text}");

    let daemon = sandbox.run(&["daemon", "status"]);
    assert!(daemon.status.success());
    assert!(out(&daemon).contains("running"));

    let route = sandbox.run(&["route", "login", "form", "--k", "3"]);
    assert!(route.status.success(), "{}", err(&route));
    let text = out(&route);
    assert!(text.contains("src  score 2.50  commit abc1234"), "{text}");
    assert!(text.contains("Source folder"), "{text}");

    let repo = sandbox.temp.path("repo");
    fs::create_dir_all(repo.join(".git")).unwrap();
    let route = sandbox.run(&["route", "x", "--repo", repo.to_str().unwrap()]);
    assert!(route.status.success(), "{}", err(&route));

    let index = sandbox.run(&["index", repo.to_str().unwrap()]);
    assert!(index.status.success(), "{}", err(&index));
    assert!(out(&index).contains("7 units"));

    let seen = seen.lock().unwrap();
    let route_bodies: Vec<Value> = seen
        .iter()
        .filter(|(_, path, _)| path == "/v0/route")
        .map(|(_, _, body)| serde_json::from_str(body).unwrap())
        .collect();
    assert_eq!(route_bodies[0], json!({"query": "login form", "k": 3}));
    let repo_id = route_bodies[1]["repo_id"].as_str().unwrap();
    assert_eq!(repo_id.len(), 16);
    assert!(repo_id.bytes().all(|b| b.is_ascii_hexdigit()));
    let index_body: Value = serde_json::from_str(
        &seen
            .iter()
            .find(|(_, path, _)| path == "/v0/index")
            .unwrap()
            .2,
    )
    .unwrap();
    assert!(Path::new(index_body["repo_root"].as_str().unwrap()).is_absolute());
}

#[test]
fn wrong_token_gives_a_clear_error() {
    let (sandbox, _seen) = sandbox_with_fake_daemon(false);
    let status = sandbox.run(&["status"]);
    assert_eq!(status.status.code(), Some(1));
    assert!(err(&status).contains("401"), "{}", err(&status));
}

#[test]
fn route_with_a_folder_that_is_not_a_repo_fails() {
    let (sandbox, _seen) = sandbox_with_fake_daemon(true);
    // A temporary folder may sit inside a git repo on some machines. Use a path that cannot exist.
    let output = sandbox.run(&["route", "x", "--repo", "Z:\\no\\such\\repo"]);
    assert_eq!(output.status.code(), Some(1));
    assert!(err(&output).contains("No git repo"));
}

/// Optional test with the real daemon. It runs only if `matricisd.exe` is next to the CLI build.
#[test]
fn real_daemon_start_status_stop() {
    let built = Path::new(env!("CARGO_BIN_EXE_matricis")).with_file_name("matricisd.exe");
    if !built.is_file() {
        eprintln!("skip: {} is not built", built.display());
        return;
    }
    let sandbox = Sandbox::new();
    // Use the real daemon copy in the sandbox folder. The build folder stays unlocked.
    fs::copy(&built, sandbox.exe_dir().join("matricisd.exe")).unwrap();
    fs::create_dir_all(sandbox.home()).unwrap();
    fs::write(
        sandbox.home().join("config.toml"),
        format!("port = {}\n", free_port()),
    )
    .unwrap();

    let start = sandbox.run(&["daemon", "start"]);
    let stop_guard = |sandbox: &Sandbox| {
        let _ = sandbox.run(&["daemon", "stop"]);
    };
    if !start.status.success() {
        stop_guard(&sandbox);
        panic!("start failed: {} {}", out(&start), err(&start));
    }
    let again = sandbox.run(&["daemon", "start"]);
    let status = sandbox.run(&["daemon", "status"]);
    let listing = sandbox.run(&["status"]);
    let stop = sandbox.run(&["daemon", "stop"]);
    let after = sandbox.run(&["daemon", "status"]);
    stop_guard(&sandbox);
    assert!(out(&again).contains("already running"), "{}", out(&again));
    assert!(status.status.success());
    assert!(listing.status.success(), "{}", err(&listing));
    assert!(out(&listing).contains("Sessions: 0"));
    assert!(stop.status.success(), "{} {}", out(&stop), err(&stop));
    assert_eq!(after.status.code(), Some(1));
}

#[test]
fn mcp_server_answers_on_stdio_without_daemon() {
    let home = Temp::new();
    // A closed port and no token: the tool call must fail as a tool error, never reach a daemon.
    let port = free_port();
    fs::write(home.path("config.toml"), format!("port = {port}\n")).unwrap();
    let mut child = Command::new(env!("CARGO_BIN_EXE_matricis"))
        .arg("mcp")
        .env("MATRICIS_HOME", &home.0)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null())
        .spawn()
        .unwrap();
    let input = [
        r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}"#,
        r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#,
        r#"{"jsonrpc":"2.0","id":2,"method":"tools/list"}"#,
        r#"{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"matricis_route","arguments":{"query":"fix the cost ledger"}}}"#,
    ]
    .join("\n");
    child
        .stdin
        .take()
        .unwrap()
        .write_all(format!("{input}\n").as_bytes())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    assert!(output.status.success());
    let replies: Vec<Value> = String::from_utf8(output.stdout)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    assert_eq!(replies.len(), 3, "{replies:?}");
    assert_eq!(replies[0]["id"], 1);
    assert_eq!(replies[0]["result"]["protocolVersion"], "2025-06-18");
    assert_eq!(replies[1]["result"]["tools"][0]["name"], "matricis_route");
    assert_eq!(replies[2]["id"], 3);
    assert_eq!(replies[2]["result"]["isError"], true);
}
