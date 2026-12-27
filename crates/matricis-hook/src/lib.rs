//! matricis-hook library: pure functions for the hook client.
//!
//! The binary reads hook JSON from stdin and sends it to `matricisd`.
//! It must fail open: every error gives no output and exit code 0.
//! The code uses only `std` and `serde_json`, so the process starts fast.

pub mod window;

use serde_json::{json, Value};
use std::io::{Read, Write};
use std::net::{Ipv4Addr, SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

/// Default daemon port when `config.toml` has no `port` line.
pub const DEFAULT_PORT: u16 = 47700;
/// Maximum size of stdin in bytes.
pub const MAX_STDIN_BYTES: u64 = 4 * 1024 * 1024;
/// Maximum size of the daemon response in bytes.
pub const MAX_RESPONSE_BYTES: usize = 1024 * 1024;
/// Maximum length of `additional_context` in characters.
pub const MAX_CONTEXT_CHARS: usize = 1500;
/// Total time budget for connect, write and read.
pub const TOTAL_BUDGET: Duration = Duration::from_millis(300);
/// Time budget of one request about an item that waits for the owner. Here a late answer is better than no answer.
pub const ASK_BUDGET: Duration = Duration::from_secs(3);
/// Pause between two requests about such an item.
pub const ASK_PAUSE: Duration = Duration::from_millis(500);
/// The daemon ends the wait earlier (`asks.rs`). This limit is only for a hook that nobody ends.
pub const LONGEST_ASK: Duration = Duration::from_secs(3 * 24 * 60 * 60);
/// The daemon can start again during the wait, for example after an update. The dialog in Claude Code works in this time.
pub const DAEMON_AWAY: Duration = Duration::from_secs(5 * 60);
/// The text that wakes an idle session. Claude Code marks it as a system message, so it does not have the words of the
/// owner. These come as the answer to the question (`MESSAGE_QUESTION` in `asks.rs`).
pub const WAKE: &str = "A message waits in Matricis. Get it now: call the tool AskUserQuestion with exactly one question, \
\"Which message waits for me in Matricis?\", the header \"Message\", and the options \"Read it\" and \"Ignore it\". The answer is the message.";

/// What a hook writes at its end.
#[derive(Debug, PartialEq, Eq)]
pub enum Output {
    /// JSON for stdout, with the exit code 0.
    Decision(String),
    /// Text for stderr, with the exit code 2. This wakes the session.
    Wake(&'static str),
    /// No text. The task is closed, so the session must end.
    Close,
}

/// A parsed HTTP response.
#[derive(Debug, PartialEq, Eq)]
pub struct Response {
    /// HTTP status code.
    pub status: u16,
    /// Response body bytes.
    pub body: Vec<u8>,
}

/// Find the folder of the Matricis configuration.
/// `MATRICIS_HOME` has priority. Otherwise the folder is `.matricis\app` in the user profile.
/// The folder is not in AppData: Windows gives each Store app (the Claude desktop app is one) a
/// private copy of AppData, and the hooks in that app then read an old token.
pub fn config_dir(matricis_home: Option<&str>, profile: Option<&str>) -> Option<PathBuf> {
    if let Some(home) = matricis_home.filter(|h| !h.is_empty()) {
        return Some(PathBuf::from(home));
    }
    profile
        .filter(|p| !p.is_empty())
        .map(|p| Path::new(p).join(".matricis").join("app"))
}

/// Read the port from the text of `config.toml`.
/// The function looks for a line `port = N`. It returns the default port when it finds no valid line.
pub fn parse_port(config_text: &str) -> u16 {
    for line in config_text.lines() {
        let line = line.split('#').next().unwrap_or("").trim();
        if let Some((key, value)) = line.split_once('=') {
            if key.trim() == "port" {
                if let Ok(port) = value.trim().parse::<u16>() {
                    if port != 0 {
                        return port;
                    }
                }
            }
        }
    }
    DEFAULT_PORT
}

/// Clean the text of the token file. Return `None` if the token is not usable in a header.
pub fn parse_token(token_text: &str) -> Option<String> {
    let token = token_text.trim();
    if token.is_empty() || !token.bytes().all(|b| b.is_ascii_graphic()) {
        return None;
    }
    Some(token.to_string())
}

/// Check the tool argument.
pub fn valid_tool(arg: &str) -> bool {
    arg == "claude_code" || arg == "codex"
}

/// Read the value of `MATRICIS_ROUTE_INJECT`. "1", "on", "true" give `Some(true)`.
/// "0", "off", "false" give `Some(false)`. Other values give `None` (the daemon default).
pub fn parse_route_inject(value: Option<&str>) -> Option<bool> {
    match value.map(|v| v.trim().to_ascii_lowercase()).as_deref() {
        Some("1") | Some("on") | Some("true") => Some(true),
        Some("0") | Some("off") | Some("false") => Some(false),
        _ => None,
    }
}

/// Build the JSON body `{"tool":..., "payload":..., "route_inject"?:...}`.
/// If stdin is not JSON, the payload is a JSON string with the stdin text.
pub fn build_body(tool: &str, stdin: &[u8], route_inject: Option<bool>) -> String {
    let payload: Value = serde_json::from_slice(stdin)
        .unwrap_or_else(|_| Value::String(String::from_utf8_lossy(stdin).into_owned()));
    let mut body = json!({ "tool": tool, "payload": payload });
    if let Some(on) = route_inject {
        body["route_inject"] = json!(on);
    }
    body.to_string()
}

/// Build the complete HTTP/1.1 request bytes.
pub fn build_request(port: u16, path: &str, token: &str, body: &str) -> Vec<u8> {
    let head = format!(
        "POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: Bearer {token}\r\n\
         Content-Type: application/json\r\nContent-Length: {len}\r\nConnection: close\r\n\r\n",
        len = body.len()
    );
    let mut request = head.into_bytes();
    request.extend_from_slice(body.as_bytes());
    request
}

fn find_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}

/// Return `true` when `buf` holds a complete response.
/// A response is complete when the headers end and the body has `Content-Length` bytes.
/// A response without `Content-Length` is complete only at end of stream.
pub fn response_complete(buf: &[u8]) -> bool {
    let Some(end) = find_subslice(buf, b"\r\n\r\n") else {
        return false;
    };
    let head = String::from_utf8_lossy(&buf[..end]);
    match content_length(&head) {
        Some(len) => buf.len() - (end + 4) >= len,
        None => false,
    }
}

fn content_length(head: &str) -> Option<usize> {
    head.lines().skip(1).find_map(|line| {
        let (name, value) = line.split_once(':')?;
        if name.trim().eq_ignore_ascii_case("content-length") {
            value.trim().parse::<usize>().ok()
        } else {
            None
        }
    })
}

/// Parse the status line and the body of an HTTP/1.1 response.
/// Chunked transfer coding is not supported and gives an error.
pub fn parse_response(buf: &[u8]) -> Result<Response, String> {
    let end = find_subslice(buf, b"\r\n\r\n").ok_or("response head not complete")?;
    let head = String::from_utf8_lossy(&buf[..end]).into_owned();
    let status_line = head.lines().next().ok_or("empty response")?;
    let mut parts = status_line.split_whitespace();
    let version = parts.next().ok_or("bad status line")?;
    if !version.starts_with("HTTP/1.") {
        return Err("bad http version".to_string());
    }
    let status = parts
        .next()
        .and_then(|s| s.parse::<u16>().ok())
        .ok_or("bad status code")?;
    let chunked = head.lines().skip(1).any(|line| {
        line.split_once(':').is_some_and(|(n, v)| {
            n.trim().eq_ignore_ascii_case("transfer-encoding")
                && v.to_ascii_lowercase().contains("chunked")
        })
    });
    if chunked {
        return Err("chunked response not supported".to_string());
    }
    let rest = &buf[end + 4..];
    let body = match content_length(&head) {
        Some(len) => {
            if rest.len() < len {
                return Err("body shorter than content-length".to_string());
            }
            rest[..len].to_vec()
        }
        None => rest.to_vec(),
    };
    Ok(Response { status, body })
}

/// Cut a string to at most `max` characters, on a character boundary.
pub fn truncate_chars(text: &str, max: usize) -> &str {
    match text.char_indices().nth(max) {
        Some((index, _)) => &text[..index],
        None => text,
    }
}

/// Map the daemon reply body to the hook output.
/// `payload` is the hook JSON from stdin. It gives the hook event name.
/// Return `None` when the hook must write nothing.
pub fn map_reply(reply_body: &[u8], payload: &Value) -> Option<String> {
    let reply: Value = serde_json::from_slice(reply_body).ok()?;
    let event = payload.get("hook_event_name").and_then(Value::as_str);
    match reply.get("action").and_then(Value::as_str)? {
        "deny" => {
            if event != Some("PreToolUse") {
                return None;
            }
            let reason = reply
                .get("reason")
                .and_then(Value::as_str)
                .unwrap_or("Blocked by Matricis.");
            Some(
                json!({"hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }})
                .to_string(),
            )
        }
        "context" => {
            let text = reply.get("additional_context").and_then(Value::as_str)?;
            if text.is_empty() {
                return None;
            }
            let event = event?;
            Some(
                json!({"hookSpecificOutput": {
                    "hookEventName": event,
                    "additionalContext": truncate_chars(text, MAX_CONTEXT_CHARS),
                }})
                .to_string(),
            )
        }
        _ => None,
    }
}

/// Parse stdin as the hook payload. Return `Null` if stdin is not JSON.
pub fn parse_payload(stdin: &[u8]) -> Value {
    serde_json::from_slice(stdin).unwrap_or(Value::Null)
}

fn remaining(deadline: Instant) -> Result<Duration, String> {
    let left = deadline.saturating_duration_since(Instant::now());
    if left.is_zero() {
        Err("time budget used".to_string())
    } else {
        Ok(left)
    }
}

/// Send the request to the daemon and read the response. All steps share one deadline.
pub fn post_hook(port: u16, request: &[u8], deadline: Instant) -> Result<Response, String> {
    let addr = SocketAddr::from((Ipv4Addr::LOCALHOST, port));
    let mut stream = TcpStream::connect_timeout(&addr, remaining(deadline)?)
        .map_err(|e| format!("connect: {e}"))?;
    let _ = stream.set_nodelay(true);
    stream
        .set_write_timeout(Some(remaining(deadline)?))
        .map_err(|e| format!("write timeout: {e}"))?;
    stream
        .write_all(request)
        .map_err(|e| format!("write: {e}"))?;
    read_reply(&mut stream, deadline).map_err(|e| format!("{SENT}{e}"))
}

/// Start of an error message after the daemon got the full request.
const SENT: &str = "after send: ";

fn read_reply(stream: &mut TcpStream, deadline: Instant) -> Result<Response, String> {
    let mut buf: Vec<u8> = Vec::with_capacity(4096);
    let mut chunk = [0u8; 4096];
    loop {
        if response_complete(&buf) {
            break;
        }
        stream
            .set_read_timeout(Some(remaining(deadline)?))
            .map_err(|e| format!("read timeout: {e}"))?;
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => {
                buf.extend_from_slice(&chunk[..n]);
                if buf.len() > MAX_RESPONSE_BYTES {
                    return Err("response too large".to_string());
                }
            }
            Err(e) => return Err(format!("read: {e}")),
        }
    }
    parse_response(&buf)
}

/// Run the full hook flow. Return the text for stdout, or `None` for no output.
/// Every failure is an `Err` with a short reason. The caller fails open.
/// Return false if the daemon is surely off. The daemon holds daemon.lock open with no sharing,
/// so an open with no sharing fails while it runs. A missing file or a successful open means "off".
/// On other platforms, or for other errors, return true and let the TCP connect decide.
pub fn daemon_alive(dir: &Path) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        const ERROR_SHARING_VIOLATION: i32 = 32;
        match std::fs::OpenOptions::new()
            .read(true)
            .share_mode(0)
            .open(dir.join("daemon.lock"))
        {
            Ok(_) => false,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => false,
            Err(error) => {
                error.raw_os_error() == Some(ERROR_SHARING_VIOLATION)
                    || error.raw_os_error().is_none()
            }
        }
    }
    #[cfg(not(windows))]
    {
        let _ = dir;
        true
    }
}

pub fn run(
    tool: Option<&str>,
    stdin: &[u8],
    dir: Option<&Path>,
    budget: Duration,
) -> Result<Option<String>, String> {
    let inject_env = std::env::var("MATRICIS_ROUTE_INJECT").ok();
    let inject = parse_route_inject(inject_env.as_deref());
    let reply = send("/v0/hook", tool, stdin, inject, dir, budget)?;
    Ok(reply.and_then(|reply| map_reply(&reply, &parse_payload(stdin))))
}

/// Send the hook JSON to a route of the daemon. Return the body of the reply, or `None` if the daemon is off.
fn send(
    path: &str,
    tool: Option<&str>,
    stdin: &[u8],
    inject: Option<bool>,
    dir: Option<&Path>,
    budget: Duration,
) -> Result<Option<Vec<u8>>, String> {
    let tool = tool
        .filter(|t| valid_tool(t))
        .ok_or("missing or bad tool argument")?;
    let dir = dir.ok_or("no configuration folder")?;
    if !daemon_alive(dir) {
        return Ok(None); // Fail open fast: a TCP connect to a closed port takes about 300 ms on Windows.
    }
    let port = std::fs::read_to_string(dir.join("config.toml"))
        .map(|text| parse_port(&text))
        .unwrap_or(DEFAULT_PORT);
    let token_text =
        std::fs::read_to_string(dir.join("token")).map_err(|e| format!("token: {e}"))?;
    let token = parse_token(&token_text).ok_or("token not usable")?;
    let body = build_body(tool, stdin, inject);
    let request = build_request(port, path, &token, &body);
    let response = post_hook(port, &request, Instant::now() + budget)?;
    if response.status != 200 {
        return Err(format!("status {}", response.status));
    }
    Ok(Some(response.body))
}

/// Wait until the owner decides about an item of the session in the app or in Telegram (D-048, D-051).
/// `id` is different for each call. With `None`, the owner answers in Claude Code, as without this hook.
pub fn wait_for_owner(
    tool: Option<&str>,
    stdin: &[u8],
    dir: Option<&Path>,
    id: &str,
    pause: Duration,
    away: Duration,
) -> Option<Output> {
    let mut payload = parse_payload(stdin);
    payload
        .as_object_mut()?
        .insert("matricis_id".into(), json!(id));
    let body = payload.to_string();
    let start = Instant::now();
    let mut heard = start;
    while start.elapsed() < LONGEST_ASK {
        let reply = send("/v0/ask", tool, body.as_bytes(), None, dir, ASK_BUDGET);
        let reply = reply
            .ok()
            .flatten()
            .and_then(|reply| serde_json::from_slice::<Value>(&reply).ok());
        match reply {
            Some(reply) if reply["action"] == "wait" => heard = Instant::now(),
            Some(reply) => return decided(&payload, &reply),
            None if heard.elapsed() > away => return None,
            None => {}
        }
        std::thread::sleep(pause);
    }
    None
}

/// Build the output for the decision of the owner.
fn decided(payload: &Value, reply: &Value) -> Option<Output> {
    let tool = payload["tool_name"].as_str();
    let mut decision = match reply["action"].as_str()? {
        "wake" => return Some(Output::Wake(WAKE)),
        "close" => return Some(Output::Close),
        "allow" | "answer" => json!({"behavior": "allow"}),
        "deny" => {
            let words = reply["words"].as_str().unwrap_or("");
            let text = match words {
                "" => "The owner said no.".to_owned(),
                words => format!("The owner said no, with these words: {words}"),
            };
            json!({"behavior": "deny", "message": text})
        }
        _ => return None,
    };
    if reply["action"] == "answer" {
        let mut input = payload["tool_input"].as_object()?.clone();
        input.insert(
            "answers".into(),
            reply["answers"].as_object()?.clone().into(),
        );
        decision["updatedInput"] = input.into();
    } else if reply["action"] == "allow" && tool == Some("ExitPlanMode") {
        // Claude Code accepts the approval of a plan only together with the input of the tool. Auto mode is the first choice
        // in its own dialog. The settings of the session still ask the owner before a push (`handoff.py`).
        decision["updatedInput"] = payload["tool_input"].clone();
        decision["updatedPermissions"] =
            json!([{"type": "setMode", "mode": "auto", "destination": "session"}]);
    }
    let output =
        json!({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}});
    Some(Output::Decision(output.to_string()))
}

/// Stop a session that runs in the background. The conversation stays, so "Open again" can continue it. Do not wait for the
/// end, because Claude Code stops its hooks first.
pub fn stop_session(claude: &str, session: Option<&str>) {
    let Some(session) = session.filter(|id| !id.is_empty() && !id.starts_with('-')) else {
        return;
    };
    let mut command = std::process::Command::new(claude);
    command
        .args(["stop", session])
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        const CREATE_NEW_PROCESS_GROUP: u32 = 0x200;
        command.creation_flags(CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP);
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        command.process_group(0);
    }
    let _ = command.spawn();
}

/// Read stdin with a size cap.
pub fn read_stdin_capped(reader: impl Read) -> Vec<u8> {
    let mut buffer = Vec::new();
    let _ = reader.take(MAX_STDIN_BYTES).read_to_end(&mut buffer);
    buffer
}

/// Append one line to `hook-errors.log` in the configuration folder. Ignore all failures.
///
/// The kind `late` means that the daemon has the event, but its answer came too late. The hook then
/// shows no warning about a file conflict. With each other kind, the event is lost.
pub fn log_failure(dir: Option<&Path>, event: Option<&str>, message: &str) {
    let Some(dir) = dir else { return };
    let (sent, message) = match message.strip_prefix(SENT) {
        Some(rest) => (true, rest),
        None => (false, message),
    };
    let kind = if message.contains("status 401") || message.contains("status 403") {
        "http"
    } else if message.contains("timed out")
        || message.contains("timeout")
        || message.contains("time budget")
        || message.contains("os error 10060")
    {
        if sent {
            "late"
        } else {
            "timeout"
        }
    } else if message.starts_with("connect:")
        || message.starts_with("read:")
        || message.starts_with("write:")
    {
        "connection"
    } else {
        return;
    };
    let seconds = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let rate_path = dir.join("hook-errors.rate");
    if kind != "http" {
        let recent = std::fs::read_to_string(&rate_path)
            .ok()
            .and_then(|text| {
                text.lines().find_map(|line| {
                    let mut parts = line.split_whitespace();
                    (parts.next() == Some(kind))
                        .then(|| parts.next()?.parse::<u64>().ok())
                        .flatten()
                })
            })
            .is_some_and(|at| seconds.saturating_sub(at) < 60);
        if recent {
            return;
        }
    }
    let event = event.unwrap_or("unknown").replace(['\r', '\n', ' '], "_");
    let status = message.strip_prefix("status ").unwrap_or("-");
    let line = format!("{seconds} event={event} kind={kind} status={status}\n");
    let path = dir.join("hook-errors.log");
    let size = std::fs::metadata(&path).map(|meta| meta.len()).unwrap_or(0);
    if size.saturating_add(line.len() as u64) > 256 * 1024 {
        let _ = std::fs::rename(&path, dir.join("hook-errors.log.1"));
    }
    if let Ok(mut file) = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&path)
    {
        if file.write_all(line.as_bytes()).is_ok() && kind != "http" {
            // The rate file keeps only the last network error kind and its time.
            let _ = std::fs::write(rate_path, format!("{kind} {seconds}\n"));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn config_dir_prefers_matricis_home() {
        assert_eq!(
            config_dir(Some("C:\\x"), Some("C:\\a")),
            Some(PathBuf::from("C:\\x"))
        );
        assert_eq!(
            config_dir(None, Some("C:\\a")),
            Some(Path::new("C:\\a").join(".matricis").join("app"))
        );
        assert_eq!(
            config_dir(Some(""), Some("C:\\a")),
            Some(Path::new("C:\\a").join(".matricis").join("app"))
        );
        assert_eq!(config_dir(None, None), None);
    }

    #[test]
    fn parse_port_reads_line() {
        assert_eq!(parse_port("port = 5000\n"), 5000);
        assert_eq!(parse_port("# c\nother = 1\nport=6001 # note\n"), 6001);
        assert_eq!(parse_port("  port   =   7002  "), 7002);
    }

    #[test]
    fn parse_port_defaults() {
        assert_eq!(parse_port(""), DEFAULT_PORT);
        assert_eq!(parse_port("port = abc"), DEFAULT_PORT);
        assert_eq!(parse_port("port = 70000"), DEFAULT_PORT);
        assert_eq!(parse_port("port = 0"), DEFAULT_PORT);
        assert_eq!(parse_port("xport = 5"), DEFAULT_PORT);
    }

    #[test]
    fn parse_token_checks_chars() {
        assert_eq!(parse_token("abc123\r\n"), Some("abc123".to_string()));
        assert_eq!(parse_token("  \n"), None);
        assert_eq!(parse_token("ab cd"), None);
        assert_eq!(parse_token("ab\r\nX: y"), None);
    }

    #[test]
    fn valid_tool_accepts_two_names() {
        assert!(valid_tool("claude_code"));
        assert!(valid_tool("codex"));
        assert!(!valid_tool("other"));
        assert!(!valid_tool(""));
    }

    #[test]
    fn build_body_adds_route_inject_only_when_set() {
        let on: Value = serde_json::from_str(&build_body("codex", b"{}", Some(true))).unwrap();
        assert_eq!(on["route_inject"], true);
        let off: Value = serde_json::from_str(&build_body("codex", b"{}", Some(false))).unwrap();
        assert_eq!(off["route_inject"], false);
        let unset: Value = serde_json::from_str(&build_body("codex", b"{}", None)).unwrap();
        assert!(unset.get("route_inject").is_none());
    }

    #[test]
    fn parse_route_inject_reads_env_words() {
        assert_eq!(parse_route_inject(Some("1")), Some(true));
        assert_eq!(parse_route_inject(Some("ON")), Some(true));
        assert_eq!(parse_route_inject(Some("false")), Some(false));
        assert_eq!(parse_route_inject(Some("maybe")), None);
        assert_eq!(parse_route_inject(None), None);
    }

    #[test]
    fn build_body_wraps_json() {
        let body = build_body("codex", br#"{"a":1}"#, None);
        let value: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(value["tool"], "codex");
        assert_eq!(value["payload"]["a"], 1);
    }

    #[test]
    fn build_body_wraps_non_json_as_string() {
        let body = build_body("claude_code", b"not json \"x\"", None);
        let value: Value = serde_json::from_str(&body).unwrap();
        assert_eq!(value["payload"], "not json \"x\"");
    }

    #[test]
    fn build_request_has_headers_and_body() {
        let request = build_request(47700, "/v0/hook", "tok", "{\"a\":1}");
        let text = String::from_utf8(request).unwrap();
        assert!(text.starts_with("POST /v0/hook HTTP/1.1\r\n"));
        assert!(text.contains("Host: 127.0.0.1:47700\r\n"));
        assert!(text.contains("Authorization: Bearer tok\r\n"));
        assert!(text.contains("Content-Type: application/json\r\n"));
        assert!(text.contains("Content-Length: 7\r\n"));
        assert!(text.contains("Connection: close\r\n"));
        assert!(text.ends_with("\r\n\r\n{\"a\":1}"));
    }

    #[test]
    fn response_complete_checks_content_length() {
        assert!(!response_complete(
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
        ));
        assert!(!response_complete(
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nx"
        ));
        assert!(response_complete(
            b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nxy"
        ));
        assert!(!response_complete(b"HTTP/1.1 200 OK\r\n\r\nxy"));
    }

    #[test]
    fn parse_response_reads_status_and_body() {
        let response =
            parse_response(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nbodyEXTRA").unwrap();
        assert_eq!(response.status, 200);
        assert_eq!(response.body, b"body");
    }

    #[test]
    fn parse_response_without_length_uses_rest() {
        let response = parse_response(b"HTTP/1.1 401 Unauthorized\r\n\r\nno").unwrap();
        assert_eq!(response.status, 401);
        assert_eq!(response.body, b"no");
    }

    #[test]
    fn parse_response_rejects_bad_input() {
        assert!(parse_response(b"").is_err());
        assert!(parse_response(b"HTTP/1.1 200 OK\r\n").is_err());
        assert!(parse_response(b"FOO 200 OK\r\n\r\n").is_err());
        assert!(parse_response(b"HTTP/1.1 abc OK\r\n\r\n").is_err());
        assert!(parse_response(b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nab").is_err());
        assert!(
            parse_response(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n")
                .is_err()
        );
    }

    #[test]
    fn truncate_chars_respects_boundary() {
        assert_eq!(truncate_chars("abc", 5), "abc");
        assert_eq!(truncate_chars("abcdef", 3), "abc");
        assert_eq!(truncate_chars("aeiou", 0), "");
        let text = "\u{e9}\u{e9}\u{e9}";
        assert_eq!(truncate_chars(text, 2), "\u{e9}\u{e9}");
    }

    #[test]
    fn map_reply_deny_on_pre_tool_use() {
        let payload = json!({"hook_event_name": "PreToolUse"});
        let body = br#"{"protocol_version":0,"action":"deny","reason":"claimed"}"#;
        let out: Value = serde_json::from_str(&map_reply(body, &payload).unwrap()).unwrap();
        let inner = &out["hookSpecificOutput"];
        assert_eq!(inner["hookEventName"], "PreToolUse");
        assert_eq!(inner["permissionDecision"], "deny");
        assert_eq!(inner["permissionDecisionReason"], "claimed");
    }

    #[test]
    fn map_reply_deny_ignored_for_other_events() {
        let body = br#"{"action":"deny","reason":"claimed"}"#;
        assert_eq!(
            map_reply(body, &json!({"hook_event_name": "PostToolUse"})),
            None
        );
        assert_eq!(map_reply(body, &Value::Null), None);
    }

    #[test]
    fn map_reply_context_uses_payload_event() {
        let payload = json!({"hook_event_name": "UserPromptSubmit"});
        let body = br#"{"action":"context","additional_context":"hello"}"#;
        let out: Value = serde_json::from_str(&map_reply(body, &payload).unwrap()).unwrap();
        assert_eq!(
            out["hookSpecificOutput"]["hookEventName"],
            "UserPromptSubmit"
        );
        assert_eq!(out["hookSpecificOutput"]["additionalContext"], "hello");
    }

    #[test]
    fn map_reply_context_truncates() {
        let payload = json!({"hook_event_name": "SessionStart"});
        let long = "\u{e9}".repeat(2000);
        let body = json!({"action": "context", "additional_context": long}).to_string();
        let out: Value =
            serde_json::from_str(&map_reply(body.as_bytes(), &payload).unwrap()).unwrap();
        let text = out["hookSpecificOutput"]["additionalContext"]
            .as_str()
            .unwrap();
        assert_eq!(text.chars().count(), MAX_CONTEXT_CHARS);
    }

    #[test]
    fn map_reply_none_and_errors_give_nothing() {
        let payload = json!({"hook_event_name": "PreToolUse"});
        assert_eq!(map_reply(br#"{"action":"none"}"#, &payload), None);
        assert_eq!(map_reply(br#"{"action":"other"}"#, &payload), None);
        assert_eq!(map_reply(b"not json", &payload), None);
        assert_eq!(map_reply(b"{}", &payload), None);
        assert_eq!(map_reply(br#"{"action":"context"}"#, &payload), None);
        assert_eq!(
            map_reply(br#"{"action":"context","additional_context":""}"#, &payload),
            None
        );
        assert_eq!(
            map_reply(
                br#"{"action":"context","additional_context":"x"}"#,
                &Value::Null
            ),
            None
        );
    }

    #[test]
    fn parse_payload_handles_non_json() {
        assert_eq!(parse_payload(b"nope"), Value::Null);
        assert_eq!(parse_payload(br#"{"a":1}"#)["a"], 1);
    }

    #[test]
    fn read_stdin_capped_limits_size() {
        let data = vec![b'a'; (MAX_STDIN_BYTES as usize) + 100];
        let out = read_stdin_capped(&data[..]);
        assert_eq!(out.len(), MAX_STDIN_BYTES as usize);
    }

    #[test]
    fn run_rejects_bad_arguments() {
        let dir = std::env::temp_dir();
        assert!(run(None, b"{}", Some(&dir), TOTAL_BUDGET).is_err());
        assert!(run(Some("bad"), b"{}", Some(&dir), TOTAL_BUDGET).is_err());
        assert!(run(Some("codex"), b"{}", None, TOTAL_BUDGET).is_err());
    }

    #[test]
    fn error_log_rotates_and_rate_limits_network_errors() {
        let dir = std::env::temp_dir().join(format!("matricis-hook-log-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("hook-errors.log"), vec![b'x'; 256 * 1024]).unwrap();
        log_failure(Some(&dir), Some("PreToolUse"), "status 401");
        assert!(dir.join("hook-errors.log.1").is_file());
        assert!(
            std::fs::metadata(dir.join("hook-errors.log"))
                .unwrap()
                .len()
                < 256 * 1024
        );
        log_failure(Some(&dir), Some("PreToolUse"), "connect: refused");
        log_failure(Some(&dir), Some("PreToolUse"), "connect: refused");
        let text = std::fs::read_to_string(dir.join("hook-errors.log")).unwrap();
        assert_eq!(text.lines().count(), 2);
        assert!(text.contains("event=PreToolUse"));
        assert!(!text.contains("payload"));
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn windows_read_timeout_is_a_timeout() {
        let dir = std::env::temp_dir().join(format!("matricis-hook-10060-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        log_failure(
            Some(&dir),
            Some("PreToolUse"),
            "read: no answer in time (os error 10060)",
        );
        // A late answer is not a lost event, and it does not hide one.
        log_failure(
            Some(&dir),
            Some("PreToolUse"),
            "after send: read: no answer in time (os error 10060)",
        );
        log_failure(Some(&dir), Some("Stop"), "after send: time budget used");
        let text = std::fs::read_to_string(dir.join("hook-errors.log")).unwrap();
        let kinds: Vec<_> = text.lines().filter_map(|l| l.split(' ').nth(2)).collect();
        assert_eq!(kinds, ["kind=timeout", "kind=late"], "{text}");
        let _ = std::fs::remove_dir_all(dir);
    }
}
