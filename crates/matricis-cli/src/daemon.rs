//! Connection to the daemon, and the commands `daemon start`, `daemon stop` and `daemon status`.

use crate::http::{self, HttpError};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

/// Time that `daemon start` waits for the health check.
pub const START_WAIT: Duration = Duration::from_secs(3);
/// Read timeout for short requests.
pub const SHORT_TIMEOUT: Duration = Duration::from_secs(10);
/// Read timeout for indexing.
pub const INDEX_TIMEOUT: Duration = Duration::from_secs(300);
/// Name of the file that holds the output of the daemon at start.
pub const LOG_FILE: &str = "matricisd.log";

pub fn token_fingerprint(token: &str) -> String {
    matricisd::config::token_fingerprint(token)
}

pub fn token_mismatch(local: Option<&str>, remote: Option<&str>) -> bool {
    local.is_some() && local != remote
}

/// Where the daemon listens and how to log in.
#[derive(Debug, Clone)]
pub struct Target {
    pub dir: PathBuf,
    pub port: u16,
}

impl Target {
    /// Find the folder and the port from the environment and `config.toml`.
    pub fn from_env() -> Result<Self, String> {
        let dir = matricisd::config::config_dir_from_env().ok_or(
            "Cannot find the configuration folder. Set MATRICIS_HOME or USERPROFILE.".to_owned(),
        )?;
        let port = matricisd::config::read_port(&dir);
        Ok(Self { dir, port })
    }

    /// Read the token file. A missing file means that the daemon never started.
    pub fn token(&self) -> Result<String, String> {
        let path = self.dir.join("token");
        let text = fs::read_to_string(&path).map_err(|_| {
            format!(
                "The daemon is off. No token file in {}. Run: matricis daemon start",
                self.dir.display()
            )
        })?;
        let token = text.trim();
        if matricisd::config::is_valid_token(token) {
            Ok(token.to_owned())
        } else {
            Err(format!(
                "The token file {} is not valid. Start the daemon to make a new one.",
                path.display()
            ))
        }
    }

    /// Return true if the health check answers.
    pub fn healthy(&self) -> bool {
        self.health().is_ok()
    }

    pub fn health(&self) -> Result<serde_json::Value, String> {
        let reply = http::request(
            self.port,
            "GET",
            "/v0/health",
            None,
            None,
            Duration::from_secs(2),
        )
        .map_err(|error| error.to_string())?;
        if reply.status != 200 {
            return Err(format!("health check returned HTTP {}", reply.status));
        }
        serde_json::from_slice(&reply.body)
            .map_err(|error| format!("invalid health response: {error}"))
    }

    /// Send an authorized request. Return the parsed JSON body of a 200 response.
    pub fn call(
        &self,
        method: &str,
        path: &str,
        body: Option<&str>,
        timeout: Duration,
    ) -> Result<serde_json::Value, String> {
        let token = self.token()?;
        let reply = http::request(self.port, method, path, Some(&token), body, timeout)
            .map_err(|error| match error {
                HttpError::Off => format!(
                    "The daemon is off (nothing listens on 127.0.0.1:{}). Run: matricis daemon start",
                    self.port
                ),
                other => other.to_string(),
            })?;
        let json: serde_json::Value = serde_json::from_slice(&reply.body)
            .map_err(|e| format!("The daemon sent no valid JSON (HTTP {}): {e}", reply.status))?;
        if reply.status == 200 {
            return Ok(json);
        }
        let code = json
            .get("error")
            .and_then(|v| v.as_str())
            .unwrap_or("ERROR");
        let message = json.get("message").and_then(|v| v.as_str()).unwrap_or("");
        let hint = if reply.status == 401 {
            " The token file may belong to another daemon. Restart the daemon."
        } else {
            ""
        };
        Err(format!(
            "The daemon refused the request (HTTP {}, {code}): {message}{hint}",
            reply.status
        ))
    }
}

/// Find matricisd.exe. Look next to this program first, then in the install folder.
pub fn find_daemon_exe(own_dir: Option<&Path>, bin_dir: Option<&Path>) -> Option<PathBuf> {
    [own_dir, bin_dir]
        .into_iter()
        .flatten()
        .map(|dir| dir.join("matricisd.exe"))
        .find(|path| path.is_file())
}

/// `matricis daemon start`. Return the exit code.
pub fn start(target: &Target, daemon_exe: Option<PathBuf>) -> i32 {
    start_with_key(target, daemon_exe, None)
}

/// Start the daemon. `order_key` signs the orders of the owner (D-050). It goes through a pipe, so no other program sees it.
pub fn start_with_key(
    target: &Target,
    daemon_exe: Option<PathBuf>,
    order_key: Option<&str>,
) -> i32 {
    if target.healthy() {
        println!(
            "The daemon is already running on 127.0.0.1:{}.",
            target.port
        );
        return 0;
    }
    let Some(exe) = daemon_exe else {
        eprintln!("Cannot find matricisd.exe next to matricis.exe or in the install folder. Run: matricis install");
        return 1;
    };
    if let Err(error) = fs::create_dir_all(&target.dir) {
        eprintln!("Cannot create {}: {error}", target.dir.display());
        return 1;
    }
    let log_path = target.dir.join(LOG_FILE);
    // The old log can have the reason of a crash.
    let _ = fs::rename(&log_path, log_path.with_extension("old.log"));
    let log = fs::File::create(&log_path).ok();
    let mut command = Command::new(&exe);
    command.stdin(Stdio::null()).stdout(Stdio::null());
    if order_key.is_some() {
        command.arg("--order-key").stdin(Stdio::piped());
    }
    match log {
        Some(file) => command.stderr(Stdio::from(file)),
        None => command.stderr(Stdio::null()),
    };
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        make_std_handles_private();
        const DETACHED_PROCESS: u32 = 0x0000_0008;
        const CREATE_NEW_PROCESS_GROUP: u32 = 0x0000_0200;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        command.creation_flags(DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW);
    }
    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(error) => {
            eprintln!("Cannot start {}: {error}", exe.display());
            return 1;
        }
    };
    if let (Some(key), Some(mut input)) = (order_key, child.stdin.take()) {
        use std::io::Write;
        let _ = writeln!(input, "{key}");
    }
    let deadline = Instant::now() + START_WAIT;
    while Instant::now() < deadline {
        if target.healthy() {
            println!(
                "The daemon is running on 127.0.0.1:{} ({}).",
                target.port,
                exe.display()
            );
            return 0;
        }
        if let Ok(Some(status)) = child.try_wait() {
            eprintln!("The daemon stopped at once ({status}).");
            print_log_tail(&log_path);
            return 1;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    eprintln!(
        "The daemon did not answer within {} s. Log file: {}",
        START_WAIT.as_secs(),
        log_path.display()
    );
    print_log_tail(&log_path);
    1
}

/// Windows lets a new process inherit every inheritable handle of its parent.
/// If the daemon kept our output pipe, a caller that reads our output would wait for ever.
/// This function marks our own standard handles as not inheritable. It runs just before the spawn.
#[cfg(windows)]
fn make_std_handles_private() {
    use std::ffi::c_void;
    #[link(name = "kernel32")]
    extern "system" {
        fn GetStdHandle(which: u32) -> *mut c_void;
        fn SetHandleInformation(handle: *mut c_void, mask: u32, flags: u32) -> i32;
    }
    const HANDLE_FLAG_INHERIT: u32 = 1;
    // STD_INPUT_HANDLE, STD_OUTPUT_HANDLE and STD_ERROR_HANDLE as unsigned values.
    for which in [-10i32, -11, -12] {
        // SAFETY: GetStdHandle only reads the process table. SetHandleInformation gets a
        // handle value from GetStdHandle. A bad value makes the call fail, and we ignore the result.
        unsafe {
            let handle = GetStdHandle(which as u32);
            if !handle.is_null() && handle as isize != -1 {
                SetHandleInformation(handle, HANDLE_FLAG_INHERIT, 0);
            }
        }
    }
}

fn print_log_tail(path: &Path) {
    if let Ok(text) = fs::read_to_string(path) {
        for line in text
            .lines()
            .rev()
            .take(5)
            .collect::<Vec<_>>()
            .into_iter()
            .rev()
        {
            eprintln!("  {line}");
        }
    }
}

/// `matricis daemon status`. Return the exit code.
pub fn status(target: &Target) -> i32 {
    if let Ok(health) = target.health() {
        let local = target
            .token()
            .ok()
            .map(|token| matricisd::config::token_fingerprint(&token));
        let remote = health
            .get("token_fingerprint")
            .and_then(|value| value.as_str());
        println!(
            "The daemon is running on 127.0.0.1:{}. Folder: {}",
            target.port,
            target.dir.display()
        );
        print_health_warnings(&target.dir, local.as_deref(), remote);
        let stuck = stuck_hooks(&health);
        if !stuck.is_empty() {
            println!(
                "Warning: {} hook handlers do not end ({}). Run `matricis daemon stop` then `matricis daemon start`.",
                stuck.len(),
                watchdog_line(0, &stuck).trim_start_matches("0 restart ").trim()
            );
        }
        0
    } else {
        println!(
            "The daemon is off (no answer on 127.0.0.1:{}). Run: matricis daemon start",
            target.port
        );
        1
    }
}

/// File in the configuration folder where the watchdog writes one line for each restart.
pub const WATCHDOG_LOG: &str = "watchdog.log";
/// Minimum time between two watchdog restarts.
pub const WATCHDOG_PAUSE: Duration = Duration::from_secs(10 * 60);

/// The stuck hook handlers in a health reply (field `hooks_stuck`). Empty if none or unknown.
pub fn stuck_hooks(health: &serde_json::Value) -> Vec<serde_json::Value> {
    health
        .get("hooks_stuck")
        .and_then(|value| value.as_array())
        .cloned()
        .unwrap_or_default()
}

/// One line of the watchdog log: time, then event, step and age of each stuck handler.
/// It holds metadata only.
pub fn watchdog_line(seconds: u64, stuck: &[serde_json::Value]) -> String {
    let parts: Vec<String> = stuck
        .iter()
        .map(|item| {
            format!(
                "{}/{}/{}s",
                item.get("event").and_then(|v| v.as_str()).unwrap_or("?"),
                item.get("stage").and_then(|v| v.as_str()).unwrap_or("?"),
                item.get("age_s").and_then(|v| v.as_u64()).unwrap_or(0)
            )
        })
        .collect();
    format!(
        "{seconds} restart stuck={}
",
        parts.join(",")
    )
}

/// Restart the daemon if the health reply shows stuck hook handlers.
/// Do it at most once in `WATCHDOG_PAUSE`. Return true if a restart was done.
pub fn restart_if_stuck(
    target: &Target,
    health: &serde_json::Value,
    daemon_exe: Option<PathBuf>,
    last_restart: &mut Option<Instant>,
    order_key: Option<&str>,
) -> bool {
    let stuck = stuck_hooks(health);
    if stuck.is_empty() || last_restart.is_some_and(|at| at.elapsed() < WATCHDOG_PAUSE) {
        return false;
    }
    *last_restart = Some(Instant::now());
    let seconds = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    if let Ok(mut file) = fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(target.dir.join(WATCHDOG_LOG))
    {
        use std::io::Write;
        let _ = file.write_all(watchdog_line(seconds, &stuck).as_bytes());
    }
    stop(target);
    start_with_key(target, daemon_exe, order_key) == 0
}

pub fn print_health_warnings(dir: &Path, local: Option<&str>, remote: Option<&str>) {
    if token_mismatch(local, remote) {
        println!("Warning: the daemon uses another token or another folder. Run `matricis daemon stop` then `matricis daemon start`.");
    }
    let errors = matricisd::activity::hook_errors(dir, Duration::from_secs(24 * 60 * 60));
    println!(
        "Hook events in the last 24 hours: {} lost, {} with a late answer",
        errors.lost, errors.late
    );
}

/// Find the process id that listens on 127.0.0.1:port in the output of `netstat -ano`.
/// The match uses the address columns only, so it works in all languages.
pub fn parse_netstat_listener(text: &str, port: u16) -> Option<u32> {
    let local_suffix = format!(":{port}");
    text.lines().find_map(|line| {
        let fields: Vec<&str> = line.split_whitespace().collect();
        if fields.len() < 4 || !fields[0].eq_ignore_ascii_case("tcp") {
            return None;
        }
        let local = fields[1];
        let foreign = fields[2];
        let is_listener = foreign.ends_with(":0");
        if is_listener && local.ends_with(&local_suffix) && !local.starts_with('[') {
            fields.last()?.parse().ok()
        } else {
            None
        }
    })
}

/// Read the image name from the output of `tasklist /FO CSV /NH`.
pub fn parse_tasklist_name(text: &str) -> Option<String> {
    let line = text.lines().find(|l| l.starts_with('"'))?;
    let name = line.trim_start_matches('"').split('"').next()?;
    Some(name.to_owned())
}

fn run_text(program: &str, args: &[&str]) -> Result<String, String> {
    let output = Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .output()
        .map_err(|e| format!("Cannot run {program}: {e}"))?;
    Ok(String::from_utf8_lossy(&output.stdout).into_owned())
}

/// `matricis daemon stop`.
/// The command first asks the daemon to stop with its API.
/// It uses taskkill only if the API stop does not complete.
pub fn stop(target: &Target) -> i32 {
    if !target.healthy() {
        println!("The daemon is not running.");
        return 0;
    }
    if target
        .call("POST", "/v0/shutdown", Some("{}"), Duration::from_secs(2))
        .is_ok()
    {
        let deadline = Instant::now() + START_WAIT;
        while Instant::now() < deadline {
            if !target.healthy() {
                println!("The daemon stopped gracefully.");
                return 0;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
    }
    if !cfg!(windows) {
        eprintln!("The command daemon stop works on Windows only.");
        return 1;
    }
    let pid = match run_text("netstat", &["-ano", "-p", "TCP"])
        .map(|text| parse_netstat_listener(&text, target.port))
    {
        Ok(Some(pid)) => pid,
        Ok(None) => {
            eprintln!(
                "Cannot find the process that listens on port {}.",
                target.port
            );
            return 1;
        }
        Err(message) => {
            eprintln!("{message}");
            return 1;
        }
    };
    let filter = format!("PID eq {pid}");
    let name = run_text("tasklist", &["/FI", &filter, "/FO", "CSV", "/NH"])
        .ok()
        .and_then(|text| parse_tasklist_name(&text));
    if !name
        .as_deref()
        .is_some_and(|n| n.eq_ignore_ascii_case("matricisd.exe"))
    {
        eprintln!(
            "The process {pid} on port {} is {}, not matricisd.exe. It is not stopped.",
            target.port,
            name.as_deref().unwrap_or("unknown")
        );
        return 1;
    }
    let pid_text = pid.to_string();
    let killed = Command::new("taskkill")
        .args(["/PID", &pid_text, "/F"])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
    if !killed.is_ok_and(|s| s.success()) {
        eprintln!("taskkill could not end the process {pid}.");
        return 1;
    }
    let deadline = Instant::now() + START_WAIT;
    while Instant::now() < deadline {
        if !target.healthy() {
            println!("The daemon is stopped (process {pid}).");
            return 0;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    eprintln!("The daemon still answers after taskkill.");
    1
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn watchdog_reads_stuck_hooks_and_writes_metadata_only() {
        let health = serde_json::json!({"status": "stuck", "hooks_stuck": [
            {"event": "PreToolUse", "stage": "db", "age_s": 42}]});
        let stuck = stuck_hooks(&health);
        assert_eq!(stuck.len(), 1);
        assert_eq!(
            watchdog_line(7, &stuck),
            "7 restart stuck=PreToolUse/db/42s
"
        );
        assert!(stuck_hooks(&serde_json::json!({"status": "ok"})).is_empty());
    }

    #[test]
    fn watchdog_does_nothing_when_not_stuck_or_too_soon() {
        let target = Target {
            dir: std::env::temp_dir().join("matricis-watchdog-none"),
            port: 1,
        };
        let mut last = None;
        let ok = serde_json::json!({"status": "ok", "hooks_stuck": []});
        assert!(!restart_if_stuck(&target, &ok, None, &mut last, None));
        assert!(last.is_none());
        let stuck =
            serde_json::json!({"hooks_stuck": [{"event": "Stop", "stage": "engine", "age_s": 11}]});
        let mut recent = Some(Instant::now());
        assert!(!restart_if_stuck(&target, &stuck, None, &mut recent, None));
    }

    const NETSTAT: &str = "\
Active Connections

  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       1000
  TCP    127.0.0.1:47700        0.0.0.0:0              LISTENING       4242
  TCP    127.0.0.1:50000        127.0.0.1:47700        ESTABLISHED     555
  TCP    [::]:47701             [::]:0                 LISTENING       777
";

    #[test]
    fn netstat_finds_the_listener() {
        assert_eq!(parse_netstat_listener(NETSTAT, 47700), Some(4242));
        assert_eq!(parse_netstat_listener(NETSTAT, 47701), None);
        assert_eq!(parse_netstat_listener(NETSTAT, 9), None);
        assert_eq!(parse_netstat_listener("", 47700), None);
    }

    #[test]
    fn tasklist_name_is_read() {
        assert_eq!(
            parse_tasklist_name("\"matricisd.exe\",\"4242\",\"Console\",\"1\",\"9,000 K\"\r\n"),
            Some("matricisd.exe".to_owned())
        );
        assert_eq!(
            parse_tasklist_name("INFO: No tasks are running which match the specified criteria."),
            None
        );
    }

    #[test]
    fn daemon_exe_search_prefers_own_folder() {
        assert_eq!(find_daemon_exe(None, None), None);
        let missing = Path::new("Z:\\no\\such\\folder");
        assert_eq!(find_daemon_exe(Some(missing), Some(missing)), None);
    }

    #[test]
    fn token_mismatch_is_detected() {
        assert!(token_mismatch(Some("11111111"), Some("22222222")));
        assert!(!token_mismatch(Some("11111111"), Some("11111111")));
        assert!(!token_mismatch(None, Some("22222222")));
    }
}
